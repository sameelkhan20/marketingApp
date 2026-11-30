"""The database layer: PostgreSQL gets SQLite's loose rules, and data copies between databases unchanged."""

from datetime import datetime

from sqlalchemy import create_engine, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable

from backend.db import Base, Plan, PlanVersion, Setting, User, engine
from backend.dbcopy import copy_database, differences


def test_postgres_schema_has_no_text_limits_or_foreign_keys():
    sql = " ".join(str(CreateTable(t).compile(dialect=postgresql.dialect())) for t in Base.metadata.sorted_tables)
    assert "VARCHAR" not in sql and "FOREIGN KEY" not in sql and "REFERENCES" not in sql
    assert "is_superuser BOOLEAN" in sql and "SERIAL" in sql


def test_copy_keeps_every_value_and_refuses_a_filled_target(tmp_path):
    source = create_engine(f"sqlite:///{tmp_path / 'a.db'}")
    Base.metadata.create_all(source)
    with Session(source) as s:
        p = Plan(id=41, budget_pkr=1000.5, country="US", product="Apron \u2013 \u0627\u0631\u062f\u0648", niche="other",
                 price_usd=78, duration_days=14, estimate={"a": [1, 2.5, None, "x"]}, brief={"offer": "10%"},
                 created_at=datetime(2026, 1, 2, 3, 4, 5, 123456))
        p.versions.append(PlanVersion(version=1, source="ai", content={"k": {"n": True}}))
        s.add_all([p, Setting(key="k", value="v" * 5000),
                   User(email="a@b.com", hashed_password="h", is_superuser=True, is_active=False)])
        s.commit()
    target = create_engine(f"sqlite:///{tmp_path / 'b.db'}")
    counts = copy_database(source, target)
    assert counts["plans"] == 1 and counts["users"] == 1 and differences(source, target) == []
    with Session(target) as s:
        u = s.scalar(select(User))
        assert u.is_superuser is True and u.is_active is False and s.get(Plan, 41).estimate["a"][3] == "x"
    try:
        copy_database(source, target)
        raise AssertionError("a filled target must be refused")
    except RuntimeError as ex:
        assert "already has rows" in str(ex)


def test_a_new_row_after_the_copy_gets_the_next_id(tmp_path):
    """On PostgreSQL this proves the sequences were moved; the app's own database must keep adding rows."""
    source = create_engine(f"sqlite:///{tmp_path / 'a.db'}")
    Base.metadata.create_all(source)
    with Session(source) as s:
        s.add(User(id=900, email="seq@b.com", hashed_password="h"))
        s.commit()
    if engine.dialect.name != "postgresql":
        return
    from sqlalchemy import delete, text
    schema = create_engine(engine.url, connect_args={"options": "-c search_path=copytest"})
    with engine.begin() as c:
        c.execute(text("DROP SCHEMA IF EXISTS copytest CASCADE"))
        c.execute(text("CREATE SCHEMA copytest"))
    try:
        copy_database(source, schema)
        with Session(schema) as s:
            u = User(email="next@b.com", hashed_password="h")
            s.add(u)
            s.commit()
            assert u.id == 901
            s.execute(delete(User))
            s.commit()
    finally:
        schema.dispose()
        with engine.begin() as c:
            c.execute(text("DROP SCHEMA copytest CASCADE"))
