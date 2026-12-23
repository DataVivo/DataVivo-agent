import asyncio
import json

import pytest

from agent import Agent
from connectors import ConnectorError, InvalidRequestError, build_resources
from protocol import Filter


@pytest.fixture
def resources(config):
    return build_resources(config)


def q(resources, name, **kw):
    connector, table = resources[name]
    return connector.query_data(table, **kw)


# ---- SQL --------------------------------------------------------------------------
def test_sql_whitelist_hides_columns(resources):
    rows = q(resources, "clientes")
    assert len(rows) == 3
    assert "PASSWORD" not in rows[0]
    assert rows[0]["FECHA_ALTA"] == "2020-01-15"


def test_sql_filters_are_bound(resources):
    rows = q(resources, "clientes", filters=[Filter(field="ciudad", op="eq", value="Madrid")])
    assert [r["CODIGO"] for r in rows] == [1, 3]
    rows = q(resources, "clientes", filters=[Filter(field="SALDO", op="gt", value="100")])
    assert {r["CODIGO"] for r in rows} == {1, 3}
    # Intento de inyección: se trata como un valor literal
    rows = q(resources, "clientes", filters=[Filter(field="CIUDAD", value="Madrid' OR '1'='1")])
    assert rows == []


def test_sql_rejects_non_whitelisted(resources):
    with pytest.raises(InvalidRequestError):
        q(resources, "clientes", filters=[Filter(field="PASSWORD", value="x")])
    with pytest.raises(InvalidRequestError):
        q(resources, "clientes", fields=["PASSWORD"])
    with pytest.raises(InvalidRequestError):
        q(resources, "clientes", filters=[Filter(field="NOMBRE); DROP TABLE CLIENTES;--", value="x")])


def test_sql_like_in_paging_and_limit(resources):
    rows = q(resources, "clientes", filters=[Filter(field="NOMBRE", op="like", value="%lópez%")])
    assert [r["CODIGO"] for r in rows] == [1]
    rows = q(resources, "clientes", filters=[Filter(field="CODIGO", op="in", value=["2", "3"])])
    assert [r["CODIGO"] for r in rows] == [2, 3]
    rows = q(resources, "clientes", limit=1, offset=1)
    assert [r["CODIGO"] for r in rows] == [2]
    assert len(q(resources, "clientes", limit=10_000)) == 3  # recortado a max_limit


def test_sql_pagination_is_stable_without_order_by(config):
    """Sin order_by configurado, recorrer por páginas debe devolver exactamente todas las filas, sin duplicados."""
    raw = config.model_dump(by_alias=True)
    raw["sources"]["erp"]["tables"]["clientes"].pop("order_by")
    raw["sources"]["erp"]["tables"]["madrid"]["columns"] = ["CODIGO", "NOMBRE"]
    from config import AgentConfig

    res = build_resources(AgentConfig.model_validate(raw))
    connector, table = res["clientes"]
    full = connector.query_data(table, limit=50)
    pages, offset = [], 0
    while True:
        page = connector.query_data(table, limit=2, offset=offset)
        if not page:
            break
        pages += page
        offset += len(page)
    assert [r["CODIGO"] for r in pages] == [r["CODIGO"] for r in full] == [1, 2, 3]
    # Consulta personalizada (sin clave primaria): orden por todas las columnas, también estable
    q_conn, q_table = res["madrid"]
    assert [r["CODIGO"] for r in q_conn.query_data(q_table, limit=1)] == [1]
    assert [r["CODIGO"] for r in q_conn.query_data(q_table, limit=1, offset=1)] == [3]


def test_sql_custom_query(resources):
    rows = q(resources, "madrid", filters=[Filter(field="CODIGO", op="gte", value=2)])
    assert rows == [{"CODIGO": 3, "NOMBRE": "Talleres Martín"}]


def test_sql_session_is_read_only(resources):
    connector, _ = resources["clientes"]
    from sqlalchemy import text

    from sql_guard import ReadOnlyViolation

    with pytest.raises(ReadOnlyViolation):
        with connector.engine.connect() as conn:
            conn.execute(text("DELETE FROM CLIENTES"))


# ---- DBF --------------------------------------------------------------------------
def test_dbf(resources):
    schema = resources["articulos"][0].get_schema()["articulos"]
    assert [c.name for c in schema] == ["CODIGO", "DESCRIP", "PVP", "STOCK", "ALTA", "ACTIVO"]

    rows = q(resources, "articulos")
    assert len(rows) == 3  # el registro borrado no aparece
    assert rows[1]["DESCRIP"] == "Martillo carpintería"
    assert rows[0]["ALTA"] == "2020-01-01"

    rows = q(resources, "articulos", filters=[Filter(field="stock", op="gt", value="0"),
                                              Filter(field="ACTIVO", value="true")])
    assert [r["CODIGO"] for r in rows] == ["A001", "A002"]
    rows = q(resources, "articulos", filters=[Filter(field="ALTA", op="gte", value="2021-01-01")], fields=["codigo"])
    assert rows == [{"CODIGO": "A002"}, {"CODIGO": "A003"}]


# ---- Excel / CSV ------------------------------------------------------------------
def test_excel(resources):
    rows = q(resources, "stock")
    assert rows[2]["Descripción"] is None
    assert rows[0]["Fecha"] == "2024-01-01T00:00:00"
    rows = q(resources, "stock", filters=[Filter(field="unidades", op="gte", value="7")])
    assert [r["Referencia"] for r in rows] == ["R1", "R3"]


def test_csv(resources):
    rows = q(resources, "tarifas", filters=[Filter(field="codigo", value="T2")])
    assert rows == [{"codigo": "T2", "precio": "20"}]


# ---- QVD (Qlik) -------------------------------------------------------------------
def test_qvd_types_duals_nulls(resources):
    schema = {c.name: c.type for c in resources["pedidos"][0].get_schema()["pedidos"]}
    assert schema == {"PEDIDO": "int", "CODIGO": "str", "IMPORTE": "float", "FECHA": "date", "EMPRESA": "str",
                      "NOTA": "str"}
    rows = q(resources, "pedidos")
    assert rows[0] == {"PEDIDO": 101, "CODIGO": "001", "IMPORTE": 1234.5, "FECHA": "2026-11-16",
                       "EMPRESA": "Muebles Pérez", "NOTA": "urgente"}
    assert rows[1]["NOTA"] is None and rows[2]["FECHA"] is None
    assert rows[2]["EMPRESA"] == "Muebles Pérez"  # campo constante (0 bits por registro)
    rows = q(resources, "pedidos", filters=[Filter(field="importe", op="gt", value="0"),
                                            Filter(field="CODIGO", value="001")], fields=["pedido"])
    assert rows == [{"PEDIDO": 101}, {"PEDIDO": 103}]
    assert [r["PEDIDO"] for r in q(resources, "pedidos", limit=1, offset=2)] == [103]


def test_qvd_written_by_independent_library(resources):
    # Fichero generado con pyqvd (otra implementación del formato), con columnas fuera de la lista blanca
    schema = [c.name for c in resources["ventas_qlik"][0].get_schema()["ventas_qlik"]]
    assert schema == ["ID", "CLIENTE", "IMPORTE", "FECHA"]
    rows = q(resources, "ventas_qlik")
    assert rows[0] == {"ID": 1, "CLIENTE": "Carpintería Hermanos Gil", "IMPORTE": 2890.75, "FECHA": "2026-11-16"}
    assert rows[2]["CLIENTE"] is None and rows[3]["FECHA"] is None and rows[4]["CLIENTE"] == "Ñandú & Cía"
    assert q(resources, "ventas_qlik", filters=[Filter(field="CLIENTE", op="like", value="%ebro%")])[0]["ID"] == 2
    with pytest.raises(InvalidRequestError):
        q(resources, "ventas_qlik", fields=["ALTA"])  # existe en el QVD pero no está publicada


def test_qvd_reloaded_when_qlik_rewrites_file(resources, data_dir):
    from conftest import write_qvd
    import os

    assert len(q(resources, "pedidos")) == 3
    write_qvd(data_dir / "PEDIDOS.qvd", [("PEDIDO", "INTEGER", [(1, 7, None)]), ("TOTAL", "REAL", [(2, 9.5, None)])],
              [[0, 0]])
    st = os.stat(data_dir / "PEDIDOS.qvd")
    os.utime(data_dir / "PEDIDOS.qvd", ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    assert q(resources, "pedidos") == [{"PEDIDO": 7, "TOTAL": 9.5}]


def test_qvd_rejects_bad_files(resources, data_dir):
    (data_dir / "PEDIDOS.qvd").write_bytes(b"esto no es un qvd")
    with pytest.raises(ConnectorError):
        q(resources, "pedidos")


# ---- Agente ------------------------------------------------------------------------
def test_agent_handle(config):
    agent = Agent(config)
    assert {r.name for r in agent.catalog()} == {"clientes", "madrid", "articulos", "stock", "tarifas", "pedidos", "ventas_qlik"}

    async def run(msg):
        return await agent.handle(json.dumps(msg))

    ok = asyncio.run(run({"type": "query", "id": "1", "resource": "clientes", "limit": 2}))
    assert ok.ok and len(ok.rows) == 2

    bad = asyncio.run(run({"type": "query", "id": "2", "resource": "clientes",
                           "filters": [{"field": "PASSWORD", "op": "eq", "value": "x"}]}))
    assert not bad.ok and bad.error_code == "invalid_request"

    unknown = asyncio.run(run({"type": "query", "id": "3", "resource": "CLIENTES_REAL"}))
    assert unknown.error_code == "unknown_resource"

    assert asyncio.run(run({"type": "exec", "sql": "DROP TABLE x"})) is None
