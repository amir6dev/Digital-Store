import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from store.config import Settings
from store.demo.service import Store
from store.infra.db import database, migrate


@pytest.fixture
def url(tmp_path):
    value = os.getenv("TEST_DATABASE_URL")
    if not value:
        yield f"sqlite:///{tmp_path}/store.db"
        return
    u = make_url(value)
    if (
        u.database != "store_ci"
        or u.host not in ("localhost", "127.0.0.1")
        or u.query
        or u.drivername != "postgresql+psycopg"
    ):
        pytest.fail("Only a dedicated local store_ci PostgreSQL instance is accepted")
    schema = "test_" + uuid4().hex
    root = create_engine(u)
    with root.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
    try:
        yield u.update_query_dict(
            {"options": f"-csearch_path={schema}"}
        ).render_as_string(hide_password=False)
    finally:
        with root.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
        root.dispose()


@pytest.fixture
def s(url):
    cfg = Settings(env="test", demo=True, url=url, admin_ids=(99,))
    engine = database(cfg)
    try:
        migrate(engine, cfg)
        yield Store(engine, cfg)
    finally:
        engine.dispose()


@pytest.fixture
def core(url):
    cfg = Settings(env="test", url=url)
    engine = database(cfg)
    try:
        migrate(engine, cfg)
        yield engine, cfg
    finally:
        engine.dispose()
