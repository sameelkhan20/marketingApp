"""Copy every table from one database to another (SQLite <-> PostgreSQL), through the same models, so types
are converted properly. Used to move to PostgreSQL and to write the downloadable backup file."""

from __future__ import annotations

from sqlalchemy import func, insert, select, text
from sqlalchemy.engine import Engine

from .db import Base

CHUNK = 500


def copy_database(source: Engine, target: Engine) -> dict[str, int]:
    """{table: rows copied}. The target tables must be empty. All or nothing: one transaction on each side."""
    Base.metadata.create_all(target)
    reader = source.connect()
    if source.dialect.name == "postgresql":  # one consistent picture while the app keeps writing
        reader = reader.execution_options(isolation_level="REPEATABLE READ")
    counts: dict[str, int] = {}
    with reader, target.begin() as out:
        for table in Base.metadata.sorted_tables:
            if out.execute(select(func.count()).select_from(table)).scalar():
                raise RuntimeError(f"The target table '{table.name}' already has rows: nothing was copied.")
            rows = [dict(r) for r in reader.execute(select(table)).mappings()]
            for i in range(0, len(rows), CHUNK):
                out.execute(insert(table), rows[i:i + CHUNK])
            counts[table.name] = len(rows)
        if target.dialect.name == "postgresql":
            _move_sequences(out)
    return counts


def _move_sequences(conn) -> None:
    """Rows came with their ids: the next new row must continue after the highest one."""
    for table in Base.metadata.sorted_tables:
        pk = list(table.primary_key.columns)
        if len(pk) != 1:
            continue
        seq = conn.execute(text("SELECT pg_get_serial_sequence(:t, :c)"), {"t": table.name, "c": pk[0].name}).scalar() \
            if pk[0].type.python_type is int else None
        if not seq:
            continue
        top = conn.execute(select(func.max(pk[0]))).scalar()
        if top:
            conn.execute(text("SELECT setval(:s, :v)"), {"s": seq, "v": int(top)})


def differences(source: Engine, target: Engine) -> list[str]:
    """Every table compared row by row; empty when both hold the same data."""
    out = []
    with source.connect() as a, target.connect() as b:
        for table in Base.metadata.sorted_tables:
            key = [c.name for c in table.primary_key.columns]

            def rows(conn):
                return sorted((dict(r) for r in conn.execute(select(table)).mappings()),
                              key=lambda r: tuple(str(r[k]) for k in key))
            left, right = rows(a), rows(b)
            if left != right:
                bad = sum(1 for x, y in zip(left, right) if x != y) + abs(len(left) - len(right))
                out.append(f"{table.name}: {len(left)} rows against {len(right)}, {bad} differ")
    return out
