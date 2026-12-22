"""Registers the cloud integration fixtures defined in ``ytc_cloud_testkit``."""

from ytc_cloud_testkit import (  # noqa: F401 - re-exported pytest fixtures
    app_factory,
    client,
    db,
    pg_dsn,
    storage_recorder,
    world,
)
