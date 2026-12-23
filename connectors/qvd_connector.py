"""Conector QVD: ficheros de datos de Qlik Sense / QlikView, en solo lectura y sin depender de Qlik.

Formato QVD: cabecera XML (<QvdTableHeader>) terminada en "\\r\\n\\0", seguida de una zona binaria con
  1) la tabla de símbolos de cada campo (valores distintos), en Field.Offset/Length, y
  2) la tabla de índices: NoOfRecords registros de RecordByteSize bytes. Cada registro es un entero
     little-endian; el índice del campo es ((registro >> BitOffset) & máscara(BitWidth)) + Bias.
     Un índice negativo significa NULL.
Tipos de símbolo: 1 = int32, 2 = double, 4 = texto UTF-8 terminado en \\0, 5 = int32 + texto (dual),
6 = double + texto (dual). Las fechas son números de serie (días desde 1899-12-30), como en Excel.

Los símbolos convertidos se cachean por fichero (fecha de modificación y tamaño); los registros se leen
con mmap en cada consulta, recorriendo el fichero hasta reunir offset + limit filas que cumplan los filtros.
"""
from __future__ import annotations

import datetime as dt
import mmap
import struct
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from config import SecurityConfig, SourceConfig
from protocol import ColumnInfo, Filter

from .base import ConnectorError, DataConnector, scan

_END_TAG = b"</QvdTableHeader>"
_MAX_HEADER = 64 * 1024 * 1024  # una cabecera mayor no es un QVD razonable
_EPOCH = dt.datetime(1899, 12, 30)
_TEMPORAL = {"DATE", "TIMESTAMP"}
_NUMERIC_FORMATS = {"INTEGER", "REAL", "FIX", "MONEY"}


class QvdFormatError(ConnectorError):
    pass


@dataclass
class _Field:
    name: str
    bit_offset: int
    bit_width: int
    bias: int
    fmt: str
    values: list[Any]  # símbolos ya convertidos a tipos de Python
    type: str


@dataclass
class _Table:
    key: tuple[int, int]
    fields: list[_Field]
    records: int
    record_size: int
    index_start: int  # posición absoluta en el fichero


def _int(node: ET.Element, tag: str, default: int = 0) -> int:
    text = node.findtext(tag)
    return int(text) if text not in (None, "") else default


def _parse_symbols(buf: bytes, count: int, field: str) -> list[tuple[Any, str | None]]:
    """Devuelve [(valor numérico o None, texto o None)] para cada símbolo."""
    out: list[tuple[Any, str | None]] = []
    pos, size = 0, len(buf)

    def text() -> str:
        nonlocal pos
        end = buf.find(b"\0", pos)
        if end < 0:
            raise QvdFormatError(f"[{field}] texto sin terminar en la tabla de símbolos")
        value = buf[pos:end].decode("utf-8", errors="replace")
        pos = end + 1
        return value

    for _ in range(count):
        if pos >= size:
            raise QvdFormatError(f"[{field}] tabla de símbolos truncada")
        kind = buf[pos]
        pos += 1
        if kind == 1:
            out.append((struct.unpack_from("<i", buf, pos)[0], None))
            pos += 4
        elif kind == 2:
            out.append((struct.unpack_from("<d", buf, pos)[0], None))
            pos += 8
        elif kind == 4:
            out.append((None, text()))
        elif kind == 5:
            num = struct.unpack_from("<i", buf, pos)[0]
            pos += 4
            out.append((num, text()))
        elif kind == 6:
            num = struct.unpack_from("<d", buf, pos)[0]
            pos += 8
            out.append((num, text()))
        else:
            raise QvdFormatError(f"[{field}] tipo de símbolo desconocido: {kind}")
    return out


def _serial_to_datetime(serial: float) -> dt.datetime:
    # Redondeo a milisegundos: Qlik guarda las marcas de tiempo como fracciones de día
    return _EPOCH + dt.timedelta(milliseconds=round(serial * 86_400_000))


def _convert(symbols: list[tuple[Any, str | None]], fmt: str) -> tuple[list[Any], str]:
    """Convierte los símbolos a valores de Python y deduce el tipo de la columna."""
    values: list[Any] = []
    for num, txt in symbols:
        if num is not None and fmt == "DATE":
            values.append(_serial_to_datetime(num).date())
        elif num is not None and fmt == "TIMESTAMP":
            values.append(_serial_to_datetime(num))
        elif num is not None and (txt is None or fmt in _NUMERIC_FORMATS):
            values.append(num)
        else:
            values.append(txt)  # texto, o dual sin formato numérico: se respeta lo que muestra Qlik (p. ej. "001")
    kinds = {type(v) for v in values if v is not None}
    if not kinds:
        return values, "str"
    if kinds == {int}:
        return values, "int"
    if kinds <= {int, float}:
        return [float(v) if isinstance(v, int) else v for v in values], "float"
    if kinds == {dt.date}:
        return values, "date"
    if kinds == {dt.datetime}:
        return values, "datetime"
    # Mezcla de números y texto: se sirve todo como texto para que el tipo anunciado sea fiable
    return [None if v is None else (v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else str(v))
            for v in values], "str"


def read_qvd_table(path: Path) -> _Table:
    stat = path.stat()
    with open(path, "rb") as fh:
        head = b""
        while _END_TAG not in head:
            chunk = fh.read(1024 * 1024)
            if not chunk or len(head) > _MAX_HEADER:
                raise QvdFormatError("no es un fichero QVD (falta </QvdTableHeader>)")
            head += chunk
        end = head.index(_END_TAG) + len(_END_TAG)
        binary_start = end
        while binary_start < len(head) and head[binary_start] in (0x0D, 0x0A, 0x00):  # "\r\n\0"
            binary_start += 1
        try:
            root = ET.fromstring(head[:end])
        except ET.ParseError as exc:
            raise QvdFormatError(f"cabecera XML inválida: {exc}") from None

        fields: list[_Field] = []
        for node in root.iterfind("./Fields/QvdFieldHeader"):
            name = node.findtext("FieldName") or ""
            count = _int(node, "NoOfSymbols")
            fh.seek(binary_start + _int(node, "Offset"))
            raw = fh.read(_int(node, "Length"))
            fmt = (node.findtext("NumberFormat/Type") or "UNKNOWN").upper()
            values, ctype = _convert(_parse_symbols(raw, count, name), fmt)
            fields.append(_Field(name, _int(node, "BitOffset"), _int(node, "BitWidth"), _int(node, "Bias"), fmt,
                                 values, ctype))
    if not fields:
        raise QvdFormatError("el QVD no tiene campos")
    records, record_size = _int(root, "NoOfRecords"), _int(root, "RecordByteSize")
    index_start = binary_start + _int(root, "Offset")
    if index_start + records * record_size > stat.st_size:
        raise QvdFormatError("la tabla de registros está truncada")
    return _Table((stat.st_mtime_ns, stat.st_size), fields, records, record_size, index_start)


def iter_rows(path: Path, table: _Table) -> Iterator[dict[str, Any]]:
    plan = [(f.name, f.bit_offset, (1 << f.bit_width) - 1, f.bias, f.values) for f in table.fields]
    size = table.record_size
    with open(path, "rb") as fh:
        if table.records == 0:
            return
        with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            pos = table.index_start
            for _ in range(table.records):
                rec = int.from_bytes(mm[pos:pos + size], "little")
                pos += size
                row: dict[str, Any] = {}
                for name, offset, mask, bias, values in plan:
                    idx = ((rec >> offset) & mask) + bias
                    row[name] = values[idx] if 0 <= idx < len(values) else None
                yield row


class QVDConnector(DataConnector):
    def __init__(self, name: str, source: SourceConfig, security: SecurityConfig) -> None:
        super().__init__(name, source, security)
        self.base = Path(source.path).resolve()
        self._tables: dict[str, _Table] = {}
        self._load_lock = threading.Lock()

    def _path(self, table: str) -> Path:
        path = (self.base / self._table_cfg(table).file).resolve()
        if not path.is_relative_to(self.base):
            raise ConnectorError(f"[{table}] el fichero está fuera de la carpeta base")
        if not path.is_file():
            raise ConnectorError(f"[{table}] no se encuentra el fichero QVD")
        return path

    def _load(self, table: str) -> tuple[Path, _Table]:
        path = self._path(table)
        stat = path.stat()
        key = (stat.st_mtime_ns, stat.st_size)
        with self._load_lock:
            cached = self._tables.get(table)
            if cached is None or cached.key != key:
                if cached is not None:  # Qlik ha recargado el QVD: las columnas pueden haber cambiado
                    self.invalidate(table)
                try:
                    cached = read_qvd_table(path)
                except QvdFormatError as exc:
                    raise ConnectorError(f"[{table}] {exc}") from None
                self._tables[table] = cached
        return path, cached

    def allowed_columns(self, table: str) -> list[ColumnInfo]:
        self._load(table)  # si el QVD ha cambiado, invalida antes las columnas cacheadas
        return super().allowed_columns(table)

    def _discover_columns(self, table: str) -> list[ColumnInfo]:
        _, t = self._load(table)
        return [ColumnInfo(name=f.name, type=f.type) for f in t.fields]

    def _fetch(
        self, table: str, columns: list[str], filters: list[Filter], limit: int, offset: int
    ) -> list[dict[str, Any]]:
        path, t = self._load(table)
        return scan(iter_rows(path, t), columns, filters, limit, offset)
