"""Shared SQLite access for IRObot.

One database file, many features. Each feature registers its own ordered list of
migrations under a scope name, so features can adopt the database independently
without stepping on each other's schema versions.

Blocking sqlite3 calls are pushed off the event loop with ``Database.run``.
"""
import asyncio
import os
import sqlite3
from typing import Callable, Dict, Iterable, TypeVar

T = TypeVar("T")

DEFAULT_DB_PATH = "irobot.db"


class Database:
    def __init__(self, path: str = None):
        self.path = path or os.getenv("IROBOT_DB_PATH") or DEFAULT_DB_PATH
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def run_sync(self, fn: Callable[..., T], *args, **kwargs) -> T:
        """Run fn(conn, *args) in one transaction: commit on success, roll back on error."""
        conn = self.connect()
        try:
            result = fn(conn, *args, **kwargs)
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    async def run(self, fn: Callable[..., T], *args, **kwargs) -> T:
        return await asyncio.to_thread(self.run_sync, fn, *args, **kwargs)

    def migrate(self, scope: str, migrations: Iterable[str]) -> int:
        """Apply any not-yet-applied migrations for ``scope``. Returns the new version."""
        migrations = list(migrations)
        conn = self.connect()
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "scope TEXT PRIMARY KEY, version INTEGER NOT NULL)"
            )
            row = conn.execute(
                "SELECT version FROM schema_migrations WHERE scope = ?", (scope,)
            ).fetchone()
            current = row["version"] if row else 0
            for version, script in enumerate(migrations[current:], start=current + 1):
                try:
                    conn.executescript("BEGIN;\n" + script.rstrip().rstrip(";") + ";\nCOMMIT;")
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
                conn.execute(
                    "INSERT INTO schema_migrations (scope, version) VALUES (?, ?) "
                    "ON CONFLICT(scope) DO UPDATE SET version = excluded.version",
                    (scope, version),
                )
                conn.commit()
            return max(current, len(migrations))
        finally:
            conn.close()
