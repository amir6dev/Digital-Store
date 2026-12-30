from concurrent.futures import ThreadPoolExecutor
import os
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from store.service import Store
from store.bot import view, markup


@pytest.fixture
def s(tmp_path, monkeypatch):
    url = os.getenv("TEST_DATABASE_URL", f"sqlite:///{tmp_path}/store.db")
    if os.getenv("TEST_DATABASE_URL"):
        assert url.endswith("/store_ci") and os.getenv("CI")=="true"
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    yield Store(engine, [99])
    engine.dispose()
    command.downgrade(cfg, "base")


def test_race(s):
    s.run(1, "reserve", 1, "first")
    with ThreadPoolExecutor(4) as pool:
        ids = list(pool.map(lambda n: s.run(n, "reserve", 1, str(n)), range(2, 6)))
    assert sum(bool(i) for i in ids) == 1
    assert s.run(1)[0].available == 0


def test_idempotent(s):
    k = s.run(1, "reserve", 1, "abc")
    assert s.run(1, "reserve", 1, "abc") == s.run(1, "reserve", 2, "def") == k
    assert not s.run(1, "detail", k)[0].code
    code = s.run(1, "issue", k)[0].code
    assert code.startswith("DEMO-") and s.run(1, "issue", k)[0].code == code
    assert s.run(1, "cancel", k)[0].state == "issued"
    assert s.run(1)[0].available == 1


def test_private(s):
    k = s.run(1, "reserve", 1, "abc")
    assert not s.run(2, "issue", k)
    assert not s.run(2, "history")
    assert s.run(1, "history")[0].state == "held"


def test_expired(s):
    k = s.run(1, "reserve", 1, "abc")
    with s.engine.begin() as c:
        c.execute(text("UPDATE orders SET expires='2000-01-01'"))
    assert s.run(1, "issue", k)[0].state == "expired"
    assert s.run(1)[0].available == 2


def test_cancel(s):
    k = s.run(1, "reserve", 1, "abc")
    s.run(1, "cancel", k)
    assert not s.run(1, "issue", k)[0].code
    assert s.run(1)[0].available == 2


def test_admin(s):
    with pytest.raises(PermissionError):
        s.run(1, "add", 1)
    view(s, 99, "add:1")
    assert s.run(1)[0].available == 3


def test_journey(s):
    _, rows = view(s, 1, "home")
    assert len(markup(rows).inline_keyboard) == 2
    _, plans = view(s, 1, rows[0][1])
    _, choices = view(s, 1, plans[0][1], "abc")
    title, _ = view(s, 1, choices[0][1])
    assert "DEMO-" in title
    _, history = view(s, 1, "history")
    assert view(s, 1, history[0][1])[0] == title
