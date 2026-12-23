"""Forward-only, checksum-verified SQL migration runner.

Usage:  python -m cloud_api.migrate            (reads DATABASE_URL)
        python -m cloud_api.migrate --dsn postgresql://...

Each ``cloud_api/migrations/NNN_*.sql`` file is applied once, inside its own
transaction, under a cluster-wide advisory lock. Editing an already-applied
migration is detected via its SHA-256 and aborts the run.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
import sys
from pathlib import Path

import asyncpg

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_NAME_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")
_LOCK_KEY = 0x59544321  # "YTC!"


class MigrationError(RuntimeError):
    pass


def discover(directory: Path = MIGRATIONS_DIR) -> list[Path]:
    files = sorted(p for p in directory.glob("*.sql") if _NAME_RE.match(p.name))
    versions = [p.name[:3] for p in files]
    if len(versions) != len(set(versions)):
        raise MigrationError("duplicate migration version numbers")
    return files


async def apply_migrations(dsn: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    conn = await asyncpg.connect(dsn, statement_cache_size=0)
    applied_now: list[str] = []
    try:
        await conn.execute("SELECT pg_advisory_lock($1)", _LOCK_KEY)
        try:
            await conn.execute(
                """
                CREATE SCHEMA IF NOT EXISTS private;
                CREATE TABLE IF NOT EXISTS private.schema_migrations (
                    version     text PRIMARY KEY,
                    filename    text NOT NULL,
                    checksum    text NOT NULL,
                    applied_at  timestamptz NOT NULL DEFAULT now()
                );
                """
            )
            applied = {r["version"]: r for r in await conn.fetch("SELECT * FROM private.schema_migrations")}
            for path in discover(directory):
                version = path.name[:3]
                sql = path.read_text(encoding="utf-8")
                checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
                if version in applied:
                    if applied[version]["checksum"] != checksum:
                        raise MigrationError(f"migration {path.name} was modified after being applied")
                    continue
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute(
                        "INSERT INTO private.schema_migrations (version, filename, checksum) VALUES ($1, $2, $3)",
                        version, path.name, checksum,
                    )
                applied_now.append(path.name)
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", _LOCK_KEY)
    finally:
        await conn.close()
    return applied_now


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dsn", default=os.environ.get("DATABASE_URL"))
    args = parser.parse_args(argv)
    if not args.dsn:
        print("DATABASE_URL (or --dsn) is required", file=sys.stderr)
        return 2
    applied = asyncio.run(apply_migrations(args.dsn))
    print("applied: " + (", ".join(applied) if applied else "nothing (up to date)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
