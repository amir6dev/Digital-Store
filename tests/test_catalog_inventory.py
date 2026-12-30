import base64
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import inspect, text

from store.access import Denied, change
from store.config import Settings
from store.infra.db import SchemaError, check_schema, database, migrate
from store.modules import catalog as cat
from store.modules import inventory as inv


@pytest.fixture
def shop(url):
    cfg = Settings(env="test", url=url)
    e = database(cfg)
    try:
        migrate(e, cfg)
        change(e, 10, "bootstrap", 10)
        cat.create(e, 10, "category", "Tools")
        cat.create(e, 10, "product", 1, "App", "Details")
        cat.create(e, 10, "plan", 1, "P1", "Personal", 30, 90, 2)
        cat.create(e, 10, "supplier", "Supplier")
        yield e
    finally:
        e.dispose()


@pytest.fixture
def vault():
    return inv.Vault(b"X" * 32, b"Y" * 32, 1)


def stage(e, v, lines, **kwargs):
    return inv.stage(e, 10, v, 1, 1, "INV-1", "12.123456", "USD", lines, **kwargs)


def test_upgrade_preserves_owner(url):
    s = Settings(env="test", url=url)
    e = database(s)
    cfg = Config()
    cfg.set_main_option("script_location", "migrations_core")
    with e.begin() as c:
        cfg.attributes.update(connection=c, environment="test")
        command.upgrade(cfg, "core001")
    change(e, 10, "bootstrap", 10)
    with e.connect() as c, pytest.raises(SchemaError):
        check_schema(c, s)
    migrate(e, s)
    assert not change(e, 10, "bootstrap", 10)
    with e.connect() as c:
        assert not cat.plans(c)
        assert not c.scalar(text("select count(*) from inventory_items"))
    e.dispose()


def test_prices_visibility(shop):
    with shop.connect() as c:
        assert not cat.plans(c)
        assert cat.plans(c, manager=10)[0].version == 1
    cat.edit(shop, 10, "plan", 1, "published", 1)
    assert cat.reprice(shop, 10, 1, 101, 1) == 2
    with pytest.raises(cat.Invalid):
        cat.reprice(shop, 10, 1, 102, 1)
    with shop.connect() as c:
        assert cat.plans(c)[0].stars == 101
        assert list(
            c.scalars(text("select stars from variant_prices order by version"))
        ) == [90, 101]
    cat.edit(shop, 10, "category", 1, "active", 0)
    with shop.connect() as c:
        assert not cat.plans(c, key=1)


def test_acceptance_100_twice(shop, vault, caplog):
    lines = [f"FAKE-LICENSE-{i}" for i in range(98)]
    lines.extend([lines[0], lines[1]])
    batch = stage(shop, vault, lines)
    with shop.connect() as c:
        info, errors = inv.summary(c, 10, batch)
        assert info.pending == 98 and info.unit_cost_micros == 12123456
        assert errors == [(99, "duplicate"), (100, "duplicate")]
        assert cat.plans(c, manager=10)[0].qty == 0
    for _ in range(2):
        assert inv.decide(shop, 10, batch, True) == "confirmed"
    replay = stage(shop, vault, lines)
    assert inv.decide(shop, 10, replay, True) == "cancelled"
    with shop.connect() as c:
        info, errors = inv.summary(c, 10, replay)
        assert len(errors) == 100 and errors[0] == (1, "exists")
        assert cat.plans(c, manager=10)[0].qty == 98
        assert c.scalar(text("select count(*) from inventory_movements")) == 98
        for table in inspect(c).get_table_names():
            assert "FAKE-LICENSE-" not in repr(
                c.execute(text(f"SELECT * FROM {table}")).all()
            )
        row = c.execute(text("select * from inventory_items where row_no=1")).one()
        data = base64.b64decode(row.ciphertext)
        assert (
            AESGCM(b"X" * 32)
            .decrypt(
                data[:12], data[12:], f"stock:{batch}:1:{row.fingerprint}".encode()
            )
            .decode()
            == lines[0]
        )
    assert "FAKE-LICENSE-" not in caplog.text


def test_concurrent_confirmation(shop, vault):
    ids = [stage(shop, vault, ["shared"]) for _ in range(2)]
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda b: inv.decide(shop, 10, b, True), ids)) == [
            "cancelled",
            "confirmed",
        ]
    with shop.connect() as c:
        assert cat.plans(c, manager=10)[0].qty == 1


def test_expiry_quarantine_threshold(shop, vault):
    tomorrow = cat.today() + timedelta(days=1)
    b = stage(
        shop,
        vault,
        ["one", "two", "three," + str(tomorrow), "old,2020-01-01", "bad,a,b", ""],
        fmt="csv",
    )
    inv.decide(shop, 10, b, True)
    with shop.connect() as c:
        assert inv.summary(c, 10, b)[1] == [
            (4, "expiry"),
            (5, "format"),
            (6, "invalid"),
        ]
        assert not cat.plans(c, manager=10, low=True)
    assert inv.quarantine(shop, 10, 1, True, "quality")
    with shop.connect() as c:
        assert cat.plans(c, manager=10, low=True)[0].qty == 2
    assert inv.quarantine(shop, 10, 1, False, "reviewed")
    with shop.begin() as c:
        c.execute(text("UPDATE inventory_items SET expires_on='2020-01-01' WHERE id=1"))
        assert cat.plans(c, manager=10)[0].qty == 2
    inv.quarantine(shop, 10, 1, True, "quality")
    with pytest.raises(cat.Invalid):
        inv.quarantine(shop, 10, 1, False, "reviewed")


def test_cancel_and_wrong_keys(shop, vault):
    b = stage(shop, vault, ["one"])
    assert inv.decide(shop, 10, b, False) == "cancelled"
    with shop.connect() as c:
        assert c.scalar(text("select count(*) from staged_items")) == 0
    for wrong in [
        inv.Vault(b"M" * 32, b"Y" * 32, 1),
        inv.Vault(b"X" * 32, b"Z" * 32, 1),
    ]:
        with pytest.raises(cat.Invalid):
            stage(shop, wrong, ["another"])
    rotated = inv.Vault(os.urandom(32), b"Y" * 32, 2)
    assert inv.decide(shop, 10, stage(shop, rotated, ["one"]), True) == "confirmed"
    assert inv.decide(shop, 10, stage(shop, vault, ["one"]), True) == "cancelled"


def test_permissions(shop, vault):
    b = stage(shop, vault, ["only"])
    for fn in (
        lambda: inv.decide(shop, 20, b, True),
        lambda: cat.create(shop, 20, "supplier", "X"),
        lambda: cat.edit(shop, 20, "plan", 1, "published", 1),
    ):
        with pytest.raises(Denied):
            fn()
    change(shop, 10, "grant_admin", 20)
    inv.decide(shop, 20, b, True)
    change(shop, 10, "revoke_admin", 20)
    with pytest.raises(Denied):
        inv.quarantine(shop, 20, 1, True, "supplier")


def test_storefront_and_access(shop, vault):
    from store.catalog_ui import render, screen

    assert not render(shop, 11)[1]
    assert "دسترسی ندارید" in render(shop, 11, "publish:1")[0]
    assert "دسترسی ندارید" in render(shop, 11, "admin")[0]
    assert "مخفی" in render(shop, 10, "plan:1")[0]
    assert "قابل مشاهده" in render(shop, 10, "publish:1")[0]
    assert render(shop, 11)[1][0] == ("Tools", "category:1")
    assert render(shop, 11, "category:1")[1][0] == ("App", "product:1")
    assert render(shop, 11, "product:1")[1][0][1] == "show:1"
    assert "ناموجود" in render(shop, 11, "show:1")[0]
    b = stage(shop, vault, ["never-share", "never-share"])
    assert "ردیف 2" in render(shop, 10, f"batch:{b}")[0]
    assert "دسترسی ندارید" in render(shop, 11, f"approve:{b}")[0]
    assert "ثبت شده 1" in render(shop, 10, f"approve:{b}")[0]
    assert "1 عدد" in render(shop, 11, "show:1")[0]
    for route in [
        "admin",
        "plan:1",
        "unit:1",
        "units:1",
        "batch:1",
        "plans",
        "help",
        "prices:1",
        "batches",
        "low",
        "categories",
        "suppliers",
        "products",
        "toggle:1:categories",
    ]:
        title, markup = screen(shop, 10, route)
        assert "never-share" not in repr((title, markup))
        assert "دسترسی ندارید" in render(shop, 11, route)[0]
    render(shop, 10, "hold:1")
    assert "ناموجود" in render(shop, 11, "show:1")[0]
    render(shop, 10, "release:1")
    render(shop, 10, "disable:1:product")
    assert "دسترس نیست" in render(shop, 11, "show:1")[0]
    render(shop, 10, "activate:1:product")
    render(shop, 10, "hide:1")
    assert not render(shop, 11)[1]


def test_admin_commands(shop):
    from store.catalog_ui import render

    def send(msg):
        return render(shop, 10, message=msg)

    send("/category نرم افزار")
    send("/product 2 | ابزار | توضیح")
    send("/supplier توزیع")
    title, _ = send("/plan 2 | CODE2 | آزمایشی | 10 | 99 | 2")
    assert "99 ⭐" in title
    assert "110 ⭐" in send("/price 2 | 110 | 1")[0]
    assert "قدیمی" in send("/price 2 | 130 | 1")[0]
    send("/edit product | 2 | title | محصول")
    send("/edit plan | 2 | low_stock | 10")
    assert "محصول" in render(shop, 10, "plan:2")[0]
    assert "آستانه 10" in render(shop, 10, "plan:2")[0]
    assert "تکراری" in send("/category نرم افزار")[0]
    assert "غیرمجاز" in send("/edit plan | 1 | bogus | 42")[0]
    assert "دسترسی ندارید" in render(shop, 12, message="/category TEST")[0]


def test_local_pipe(shop, url):
    import subprocess
    import sys

    cmd = [
        sys.executable,
        "-m",
        "store.intake",
        "--format",
        "csv",
        "--plan",
        "1",
        "--supplier",
        "1",
        "--reference",
        "invoice",
        "--cost",
        "0.1",
        "--currency",
        "EUR",
    ]
    env = {
        **os.environ,
        "OWNER_ID": "10",
        "APP_ENV": "test",
        "DATABASE_URL": url,
        "STOCK_KEY": "ab" * 32,
        "STOCK_INDEX_KEY": "cd" * 32,
        "STOCK_KEY_VERSION": "1",
        "DEMO_ENABLED": "false",
        "ADMIN_IDS": "",
    }
    res = subprocess.run(
        cmd,
        input=b"hidden-demo-key,2099-01-01\nhidden-demo-key\n",
        env=env,
        capture_output=True,
        timeout=30,
    )
    assert res.returncode == 0
    assert b"pending 1 | rejected 1" in res.stdout
    assert b"hidden-demo-key" not in res.stdout + res.stderr
    res = subprocess.run(
        cmd,
        input=b"hidden-demo-key\n",
        env={**env, "STOCK_KEY": ""},
        capture_output=True,
        timeout=30,
    )
    assert res.returncode != 0 and b"hidden-demo-key" not in res.stdout + res.stderr


def test_invalid_price_is_atomic(shop):
    with pytest.raises(cat.Invalid):
        cat.create(shop, 10, "plan", 1, "other", "Other", 1, 0, 1)
    with shop.connect() as c:
        assert len(cat.plans(c, manager=10)) == 1


def test_same_code_cannot_supply_another_plan(shop, vault):
    first = stage(shop, vault, ["same"])
    inv.decide(shop, 10, first, True)
    p = cat.create(shop, 10, "plan", 1, "other", "Other", 1, 30, 1)
    second = inv.stage(shop, 10, vault, p, 1, "INV-2", "9", "EUR", ["same"])
    with shop.connect() as c:
        assert inv.summary(c, 10, second)[1] == [(1, "exists")]


def test_redacted_error_pages_and_duplicate_approval(shop, vault):
    from store.catalog_ui import render

    b = stage(shop, vault, ["sensitive"] * 22)
    title, rows = render(shop, 10, f"batch:{b}")
    assert "ردیف 2 " in title and "ردیف 22 " not in title
    assert "sensitive" not in title and any(cb == "batch:1:1" for _, cb in rows)
    assert "ردیف 22 " in render(shop, 10, "batch:1:1")[0]
    with ThreadPoolExecutor(2) as pool:
        assert (
            list(pool.map(lambda _: inv.decide(shop, 10, b, True), range(2)))
            == ["confirmed"] * 2
        )
    with shop.connect() as c:
        assert c.scalar(text("select count(*) from inventory_movements")) == 1


def test_stock_approval_rollback(shop, vault):
    from sqlalchemy import event

    b = stage(shop, vault, ["a", "b"])

    def fail(conn, cursor, stmt, parameters, context, many):
        if "INSERT INTO inventory_movements" in stmt:
            raise RuntimeError("interrupted")

    event.listen(shop, "before_cursor_execute", fail)
    with pytest.raises(RuntimeError):
        inv.decide(shop, 10, b, True)
    event.remove(shop, "before_cursor_execute", fail)
    with shop.connect() as c:
        row, _ = inv.summary(c, 10, b)
        assert row.pending == 2 and row.received == 0 and row.status == "pending"
    assert inv.decide(shop, 10, b, True) == "confirmed"
