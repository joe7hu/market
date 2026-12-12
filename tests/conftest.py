"""Isolated PostgreSQL tests; expensive integration cases opt in with --run-slow.

Behavior tests clone a session-migrated template. The plugin's original
postgresql/postgres_dsn fixtures stay blank for migration and role-DDL tests.
"""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

import pytest
from pytest_postgresql import factories
from sqlalchemy.engine import URL, make_url

# CI provisions the same explicit app-login contract that production uses.
# These are test credentials only; the migration still requires deployment
# configuration rather than falling back to its migration owner.
os.environ.setdefault("MARKET_APP_LOGIN_ROLE", "market_app")
os.environ.setdefault("MARKET_APP_DATABASE_PASSWORD", "phase1-test-market-app-password")
os.environ.setdefault("MARKET_PHASE4_ALLOCATION_SIGNING_KEY", "phase4-test-allocation-signing-key")

from investment_panel.settings import AppConfig, load_config
from investment_panel.infrastructure.postgres.configuration import DatabaseConfig
from dataclasses import replace
from investment_panel.infrastructure.postgres.authority import close_cached_runtimes
from investment_panel.infrastructure.postgres.migrations import upgrade_database


def _postgres_url(*, host, port, user, dbname, password=None) -> str:
    return URL.create(
        "postgresql", username=user, password=password, host=host, port=port, database=dbname,
    ).render_as_string(hide_password=False)


def _load_migrated_database(*, autocommit: bool = False, **connection: object) -> None:
    upgrade_database(_postgres_url(**connection))


# A separate process keeps migration/role-DDL tests away from this template.
migrated_postgresql_proc = factories.postgresql_proc(load=[_load_migrated_database])
migrated_postgresql = factories.postgresql("migrated_postgresql_proc")


def typed_config(
    dsn: str = "postgresql:///market",
    *,
    raw: dict[str, object] | None = None,
    status_dir: Path | None = None,
) -> AppConfig:
    """Build the typed application config used by direct owner tests."""

    values = deepcopy(raw or {})
    database = values.setdefault("database", {})
    if isinstance(database, dict):
        database["url"] = dsn
    with tempfile.TemporaryDirectory(prefix="market-test-config-") as directory:
        path = Path(directory) / "config.yaml"
        import yaml

        path.write_text(yaml.safe_dump(values), encoding="utf-8")
        # typed_config deliberately uses synthetic DSNs; persisted settings
        # have direct PostgreSQL coverage and must not open those DSNs here.
        with patch("investment_panel.settings.persisted_setting_sections", return_value={}):
            config = load_config(path)
    config = replace(config, database=DatabaseConfig(url=dsn))
    if status_dir is not None:
        config = replace(config, nas=replace(config.nas, status_dir=status_dir))
    return config


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-slow",
        action="store_true",
        default=False,
        help="run tests marked @pytest.mark.slow (heavy end-to-end integration)",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "slow: heavy end-to-end integration test; skipped unless --run-slow is passed",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-slow"):
        return
    skip_slow = pytest.mark.skip(reason="slow integration test; pass --run-slow to run")
    for item in items:
        if "slow" in item.keywords:
            item.add_marker(skip_slow)


@pytest.fixture(autouse=True)
def _close_postgresql_runtime_pools() -> None:
    yield
    close_cached_runtimes()


@pytest.fixture
def postgres_dsn(postgresql) -> str:
    info = postgresql.info
    credentials = info.user if not info.password else f"{info.user}:{info.password}"
    return f"postgresql://{credentials}@{info.host}:{info.port}/{info.dbname}"


@pytest.fixture
def migrated_postgres_dsn(migrated_postgresql) -> Iterator[str]:
    info = migrated_postgresql.info
    try:
        yield _postgres_url(host=info.host, port=info.port, user=info.user, password=info.password, dbname=info.dbname)
    finally:
        close_cached_runtimes()  # Close API pools before the plugin drops the clone.


@pytest.fixture
def application_postgres_dsn(migrated_postgres_dsn: str) -> str:
    """Use the configured application login, never the migration owner."""
    return make_url(migrated_postgres_dsn).set(
        username=os.environ["MARKET_APP_LOGIN_ROLE"],
        password=os.environ["MARKET_APP_DATABASE_PASSWORD"],
    ).render_as_string(hide_password=False)
