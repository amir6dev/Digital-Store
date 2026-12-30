from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, inspect, text

from store.access import Denied, change, report
from store.config import Settings
from store.infra.db import SchemaError, database, migrate


@pytest.mark.parametrize(
    "env,extra",
    [
        ("prod", {"url": "sqlite:///local.db"}),
        ("staging", {"admin_ids": (42,)}),
        ("test", {"demo": True, "admin_ids": (2**63,)}),
        ("dev", {"url": "sqlite:///:memory:"}),
    ],
)
def test_invalid_config(env, extra):
    with pytest.raises(ValueError):
        Settings(env=env, **{"url": "postgresql+psycopg://localhost/store", **extra})


def test_separate_credentials(monkeypatch):
    for name in ("ADMIN_IDS", "MIGRATION_DATABASE_URL", "DEMO_ENABLED", "OWNER_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///service.db")
    monkeypatch.setenv("BOT_TOKEN", "fake-token")
    with pytest.raises(KeyError):
        Settings.load("migrate")
    with pytest.raises(ValueError):
        Settings.load("bootstrap")
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "sqlite:///different.db")
    assert Settings.load("migrate").token is None
    assert Settings.load("check").url != Settings.load("migrate").url
    monkeypatch.setenv("APP_ENV", "test")
    with pytest.raises(ValueError):
        Settings.load("run")


def test_transactional_upgrade_failure(url):
    cfg = Settings(env="test", url=url)
    engine = database(cfg)

    def fail(conn, cursor, stmt, params, ctx, many):
        if "CREATE TABLE memberships" in stmt:
            raise RuntimeError("interrupted setup")

    event.listen(engine, "before_cursor_execute", fail)
    with pytest.raises(RuntimeError, match="interrupted setup"):
        migrate(engine, cfg)
    event.remove(engine, "before_cursor_execute", fail)
    assert inspect(engine).get_table_names() == []
    migrate(engine, cfg)
    assert "stores" in inspect(engine).get_table_names()
    engine.dispose()


@pytest.mark.parametrize(
    "alter",
    [
        "ALTER TABLE units ADD COLUMN foreign_id INTEGER",
        "DROP INDEX one_sale",
        "INSERT INTO alembic_version(version_num) VALUES('unknown')",
    ],
)
def test_unknown_legacy_layout_not_adopted(url, alter):
    cfg = Settings(env="test", demo=True, url=url)
    engine = database(cfg)
    migration = Config("alembic.ini")
    with engine.begin() as conn:
        migration.attributes["connection"] = conn
        command.upgrade(migration, "001")
        conn.execute(text(alter))
    with pytest.raises(SchemaError):
        migrate(engine, cfg)
    assert "environment_identity" not in inspect(engine).get_table_names()
    engine.dispose()


def test_concurrent_bootstrap_and_audit(url):
    cfg = Settings(env="test", url=url)
    e = database(cfg)
    migrate(e, cfg)
    gate = Barrier(2)

    def register(user):
        gate.wait(timeout=10)
        try:
            change(e, user, "bootstrap", user)
        except Denied:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(register, [41, 42])) == 1
    with e.connect() as c:
        assert (
            c.scalar(text("SELECT count(*) FROM membership_roles WHERE role='owner'"))
            == 1
        )
        assert sorted(c.scalars(text("SELECT result FROM audit_logs"))) == [
            "denied",
            "ok",
        ]
    e.dispose()


def test_strict_actor_identity(url):
    cfg = Settings(env="test", url=url)
    e = database(cfg)
    migrate(e, cfg)
    change(e, 1, "bootstrap", 1)
    for invalid in [True, "1", None, 0, -1, 2**63]:
        with pytest.raises(ValueError):
            report(e, invalid)
    e.dispose()
