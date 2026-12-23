import datetime as dt
import sqlite3
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import AgentConfig  # noqa: E402


def write_dbf(path: Path, fields: list[tuple[str, str, int, int]], records: list[list], encoding="cp850", deleted=()):
    """Escribe un DBF dBase III mínimo. fields = [(nombre, tipo, longitud, decimales)]."""
    today = dt.date.today()
    header_len = 32 + 32 * len(fields) + 1
    record_len = 1 + sum(f[2] for f in fields)
    out = bytearray(struct.pack("<BBBBIHH20x", 0x03, today.year - 1900, today.month, today.day,
                                len(records), header_len, record_len))
    for name, ftype, length, dec in fields:
        out += struct.pack("<11sc4xBB14x", name.encode("ascii"), ftype.encode("ascii"), length, dec)
    out += b"\r"
    for i, rec in enumerate(records):
        out += b"*" if i in deleted else b" "
        for (name, ftype, length, dec), value in zip(fields, rec):
            if ftype == "C":
                raw = str(value).encode(encoding).ljust(length)
            elif ftype == "N":
                raw = (f"{value:.{dec}f}" if dec else str(value)).encode().rjust(length)
            elif ftype == "D":
                raw = value.strftime("%Y%m%d").encode()
            elif ftype == "L":
                raw = b"T" if value else b"F"
            out += raw[:length]
    out += b"\x1a"
    path.write_bytes(bytes(out))


def write_qvd(path: Path, fields: list[tuple[str, str, list[tuple]]], rows: list[list[int | None]]) -> None:
    """Escribe un QVD mínimo como lo hace Qlik. fields = [(nombre, formato, símbolos)], símbolo = (tipo, número, texto);
    rows = índice del símbolo por campo (None = NULL). Un campo con un único símbolo y sin nulos usa 0 bits."""
    def sym(kind, num, txt):
        if kind == 1:
            return b"\x01" + struct.pack("<i", num)
        if kind == 2:
            return b"\x02" + struct.pack("<d", num)
        if kind == 4:
            return b"\x04" + txt.encode() + b"\0"
        if kind == 5:
            return b"\x05" + struct.pack("<i", num) + txt.encode() + b"\0"
        return b"\x06" + struct.pack("<d", num) + txt.encode() + b"\0"

    symbols, meta, bit = b"", [], 0
    for i, (name, fmt, syms) in enumerate(fields):
        has_null = any(r[i] is None for r in rows)
        bias = -2 if has_null else 0
        top = len(syms) - 1 - bias
        width = 0 if top == 0 else top.bit_length()
        raw = b"".join(sym(*s) for s in syms)
        meta.append((name, fmt, bit, width, bias, len(syms), len(symbols), len(raw)))
        symbols += raw
        bit += width
    size = max(1, (bit + 7) // 8)
    index = b""
    for r in rows:
        value = 0
        for (name, fmt, off, width, bias, *_), idx in zip(meta, r):
            stored = (-2 if idx is None else idx) - bias
            value |= stored << off
        index += value.to_bytes(size, "little")
    xml = "<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>\r\n<QvdTableHeader><TableName>T</TableName><Fields>"
    for name, fmt, off, width, bias, n, so, sl in meta:
        xml += (f"<QvdFieldHeader><FieldName>{name}</FieldName><BitOffset>{off}</BitOffset><BitWidth>{width}</BitWidth>"
                f"<Bias>{bias}</Bias><NumberFormat><Type>{fmt}</Type></NumberFormat><NoOfSymbols>{n}</NoOfSymbols>"
                f"<Offset>{so}</Offset><Length>{sl}</Length></QvdFieldHeader>")
    xml += (f"</Fields><NoOfRecords>{len(rows)}</NoOfRecords><RecordByteSize>{size}</RecordByteSize>"
            f"<Offset>{len(symbols)}</Offset><Length>{len(index)}</Length></QvdTableHeader>")
    path.write_bytes(xml.encode("utf-8") + b"\r\n\0" + symbols + index)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    # SQLite
    con = sqlite3.connect(tmp_path / "erp.db")
    con.executescript(
        """
        CREATE TABLE CLIENTES (CODIGO INTEGER PRIMARY KEY, NOMBRE TEXT, CIUDAD TEXT, SALDO NUMERIC(10,2),
                               FECHA_ALTA DATE, PASSWORD TEXT);
        INSERT INTO CLIENTES VALUES (1,'Ferretería López','Madrid',120.50,'2020-01-15','x'),
                                    (2,'Bodegas Ruiz','Sevilla',0,'2021-06-01','y'),
                                    (3,'Talleres Martín','Madrid',999.99,'2019-03-20','z');
        """
    )
    con.commit()
    con.close()

    # DBF
    write_dbf(
        tmp_path / "ARTICULO.DBF",
        [("CODIGO", "C", 6, 0), ("DESCRIP", "C", 30, 0), ("PVP", "N", 8, 2), ("STOCK", "N", 5, 0),
         ("ALTA", "D", 8, 0), ("ACTIVO", "L", 1, 0)],
        [
            ["A001", "Tornillo cabeza plana", 0.15, 1000, dt.date(2020, 1, 1), True],
            ["A002", "Martillo carpintería", 12.5, 3, dt.date(2021, 5, 5), True],
            ["A003", "Llave inglesa", 18.0, 0, dt.date(2022, 2, 2), False],
            ["A004", "Registro borrado", 1.0, 1, dt.date(2022, 2, 2), True],
        ],
        deleted={3},
    )

    # Excel + CSV
    import pandas as pd

    pd.DataFrame(
        {"Referencia": ["R1", "R2", "R3"], "Descripción": ["Caja", "Palé", None],
         "Unidades": [10, 0, 7], "Fecha": pd.to_datetime(["2024-01-01", "2024-02-01", "2024-03-01"])}
    ).to_excel(tmp_path / "stock.xlsx", sheet_name="Hoja1", index=False)
    (tmp_path / "tarifas.csv").write_text("codigo;precio\nT1;10,5\nT2;20\n", encoding="utf-8")

    # QVD (Qlik): duales, formato moneda, fechas como número de serie, NULL y campo constante con 0 bits
    write_qvd(
        tmp_path / "PEDIDOS.qvd",
        [("PEDIDO", "INTEGER", [(1, 101, None), (1, 102, None), (1, 103, None)]),
         ("CODIGO", "UNKNOWN", [(5, 1, "001"), (5, 2, "002")]),
         ("IMPORTE", "MONEY", [(6, 1234.5, "1.234,50 €"), (6, -20.0, "-20,00 €")]),
         ("FECHA", "DATE", [(5, 46342, "16/11/2026"), (5, 46343, "17/11/2026")]),
         ("EMPRESA", "UNKNOWN", [(4, None, "Muebles Pérez")]),
         ("NOTA", "UNKNOWN", [(4, None, "urgente")])],
        [[0, 0, 0, 0, 0, 0], [1, 1, 1, 1, 0, None], [2, 0, 0, None, 0, None]],
    )
    import shutil

    shutil.copy(Path(__file__).parent / "fixtures" / "ventas_pyqvd.qvd", tmp_path / "ventas.qvd")
    return tmp_path


@pytest.fixture
def config(data_dir: Path) -> AgentConfig:
    return AgentConfig.model_validate(
        {
            "cloud": {"url": "ws://localhost:8000/agent/ws", "allow_insecure": True},
            "security": {"max_limit": 50},
            "sources": {
                "erp": {
                    "type": "sql",
                    "url": f"sqlite:///{(data_dir / 'erp.db').as_posix()}",
                    "tables": {
                        "clientes": {"table": "CLIENTES", "columns": ["CODIGO", "NOMBRE", "CIUDAD", "SALDO", "FECHA_ALTA"],
                                     "order_by": "CODIGO"},
                        "madrid": {"query": "SELECT CODIGO, NOMBRE FROM CLIENTES WHERE CIUDAD = 'Madrid'",
                                   "columns": ["CODIGO", "NOMBRE"]},
                    },
                },
                "gestion": {
                    "type": "dbf",
                    "path": str(data_dir),
                    "encoding": "cp850",
                    "tables": {"articulos": {"file": "ARTICULO.DBF", "columns": "*"}},
                },
                "hojas": {
                    "type": "excel",
                    "path": str(data_dir),
                    "tables": {
                        "stock": {"file": "stock.xlsx", "sheet": "Hoja1", "columns": "*"},
                        "tarifas": {"file": "tarifas.csv", "columns": "*"},
                    },
                    "csv_sep": ";",
                },
                "qlik": {
                    "type": "qvd",
                    "path": str(data_dir),
                    "tables": {
                        "pedidos": {"file": "PEDIDOS.qvd", "columns": "*"},
                        "ventas_qlik": {"file": "ventas.qvd", "columns": ["ID", "CLIENTE", "IMPORTE", "FECHA"]},
                    },
                },
            },
        }
    )
