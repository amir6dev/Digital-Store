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
