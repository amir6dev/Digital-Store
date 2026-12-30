import os
import subprocess
import sys

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, inspect, text

from store.access import Denied, change, report
from store.config import Settings
from store.demo.service import Store
from store.infra.db import SchemaError, check_schema, database, migrate
from store.main import build_view


@pytest.fixture
def core(url):
    cfg = Settings(env="test", url=url)
    engine = database(cfg)
    try:
        migrate(engine, cfg)
        yield engine, cfg
    finally:
        engine.dispose()


def test_clean_repeat(core):
    e, s = core
    migrate(e, s)
    assert not set(inspect(e).get_table_names()) & {"plans", "units", "orders"}
    with e.connect() as c:
        check_schema(c, s)
        assert not c.scalar(text("select count(*) from users"))


@pytest.mark.parametrize("env", ["prod", "staging", "typo"])
def test_fail_closed(env):
    with pytest.raises(ValueError):
        Settings(env=env, url="postgresql+psycopg://localhost/main", demo=True)


def test_token_hidden():
    secret = "secret-example-xyz"
    proc = subprocess.run(
        [sys.executable, "-m", "store.main", "run"],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "APP_ENV": "prod",
            "BOT_TOKEN": secret,
            "DATABASE_URL": "invalid:" + secret,
        },
    )
    assert proc.returncode and secret not in proc.stdout + proc.stderr
    assert "Configuration rejected" in proc.stderr


def test_missing_environment(monkeypatch):
    monkeypatch.delenv("APP_ENV", raising=False)
    with pytest.raises(KeyError):
        Settings.load("check")


def test_old_button():
    cfg = Settings(env="prod", url="postgresql+psycopg://localhost/unused")
    render = build_view(cfg, None)
    assert render(1)[1] is None
    assert render(1, "issue:42") == ("این گزینه دیگر فعال نیست.", None)
    with pytest.raises(PermissionError):
        Store(None, cfg).run(1, "issue", 42)


def test_wrong_db(core):
    e, s = core
    demo = Settings(env="test", url=s.url, demo=True)
    with pytest.raises(SchemaError):
        migrate(e, demo)
    with pytest.raises(SchemaError):
        Store(e, demo).run(2, "issue", 1)
    with pytest.raises(SchemaError):
        migrate(e, Settings(env="dev", url=s.url))


def test_demo_as_core(s):
    with pytest.raises(SchemaError):
        migrate(s.engine, Settings(env="test", url=s.settings.url))
    assert len(s.run(1)) == 2


def test_unknown_schema(url):
    cfg = Settings(env="test", url=url)
    e = database(cfg)
    with e.begin() as c:
        c.execute(text("create table foreign_data(id int)"))
    with pytest.raises(SchemaError):
        migrate(e, cfg)
    assert inspect(e).get_table_names() == ["foreign_data"]
    e.dispose()


def test_upgrade_preserves_demo(url):
    s = Settings(env="test", demo=True, url=url)
    e = database(s)
    cfg = Config("alembic.ini")
    with e.begin() as c:
        cfg.attributes["connection"] = c
        command.upgrade(cfg, "001")
        c.execute(
            text("""INSERT INTO orders(buyer,unit,price,request_id,state)
          VALUES(7,1,50,'old','issued')""")
        )
        old = c.execute(
            text("SELECT buyer,code FROM orders JOIN units ON unit=units.id")
        ).all()
    migrate(e, s)
    with e.connect() as c:
        assert (
            c.execute(
                text("SELECT buyer,code FROM orders JOIN units ON unit=units.id")
            ).all()
            == old
        )
    e.dispose()


def test_permission_lifecycle(core):
    e, _ = core
    assert change(e, 1, "bootstrap", 1)
    assert not change(e, 1, "bootstrap", 1)
    with pytest.raises(Denied):
        change(e, 2, "bootstrap", 2)
    assert change(e, 1, "grant_admin", 2)
    assert report(e, 2)[0].result == "ok"
    with pytest.raises(Denied):
        change(e, 2, "grant_admin", 3)
    assert change(e, 1, "revoke_admin", 2)
    with pytest.raises(Denied):
        report(e, 2)
    with pytest.raises(Denied):
        change(e, 1, "remove_owner", 1)
    assert report(e, 1)[0].result == "denied"


def test_log_failure_rolls_back(core):
    e, _ = core
    change(e, 1, "bootstrap", 1)

    def fail(conn, cursor, stmt, params, ctx, many):
        if "INSERT INTO audit_logs" in stmt:
            raise RuntimeError("Injected audit error")

    event.listen(e, "before_cursor_execute", fail)
    with pytest.raises(RuntimeError, match="Injected"):
        change(e, 1, "grant_admin", 9)
    event.remove(e, "before_cursor_execute", fail)
    with pytest.raises(Denied):
        report(e, 9)


def test_inactive(core):
    e, _ = core
    change(e, 1, "bootstrap", 1)
    change(e, 1, "grant_admin", 2)
    with e.begin() as c:
        c.execute(text("UPDATE memberships SET active=false"))
    with pytest.raises(Denied):
        report(e, 2)
    with pytest.raises(Denied):
        change(e, 1, "grant_admin", 3)
