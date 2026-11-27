"""PostgreSQL access for the runner: one schema, two roles, append-only audit."""
from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from psycopg import Connection
    from psycopg.rows import DictRow

PACKAGE = Path(__file__).resolve().parents[2]
SCHEMA = "metacognitive_autonomy"
FIXTURE = re.compile(r"metacognitive_autonomy_test_[0-9a-f]{12}")
ROLE = re.compile(r"[a-z_][a-z0-9_]{0,62}")
TABLES = ("runs", "events", "jobs", "records", "edges")


class Unavailable(RuntimeError):
    """A required facility is absent; the caller reports it as a blocker."""


def validate_schema(name: str) -> str:
    if name != SCHEMA and not FIXTURE.fullmatch(name):
        raise ValueError("Only the package schema or a unique fixture schema is allowed")
    return name


def dsn(*, admin: bool = False) -> str:
    key = "METACOGNITIVE_ADMIN_DSN" if admin else "METACOGNITIVE_DSN"
    value = os.environ.get(key, "")
    if not value:
        raise Unavailable(f"{key} is not set")
    return value


def jsonb(value):
    from psycopg.types.json import Jsonb

    return Jsonb(value)


def identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", value):
        raise ValueError("Expected a plain lowercase identifier")
    return value


class Store:
    def __init__(self, dsn: str | None = None, schema: str = SCHEMA):
        self.dsn = dsn
        self.schema = validate_schema(schema)

    @contextmanager
    def transaction(
        self,
        *,
        read_only: bool = False,
        admin: bool = False,
        scoped: bool = True,
        commit: bool = True,
    ) -> Iterator["Connection[DictRow]"]:
        import psycopg
        from psycopg import sql
        from psycopg.rows import dict_row

        try:
            conn = psycopg.connect(
                self.dsn or dsn(admin=admin), connect_timeout=4, row_factory=dict_row
            )
        except psycopg.OperationalError as exc:
            raise Unavailable("PostgreSQL connection failed") from exc
        try:
            conn.read_only = read_only
            conn.execute("SET LOCAL statement_timeout = '15s'")
            conn.execute("SET LOCAL lock_timeout = '5s'")
            if scoped:
                conn.execute(
                    sql.SQL("SET LOCAL search_path TO {}, pg_catalog, pg_temp").format(
                        sql.Identifier(self.schema)
                    )
                )
            yield conn
            if commit:
                conn.commit()
            else:
                conn.rollback()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def present(self) -> bool:
        with self.transaction(read_only=True, scoped=False) as conn:
            row = conn.execute(
                "SELECT to_regnamespace(%s) IS NOT NULL AS present", (self.schema,)
            ).fetchone()
            return bool(row and row["present"])

    def migrate(self, *, dry_run: bool = False) -> dict:
        """Apply packaged migrations in order, each in its own transaction.

        ``dry_run`` executes every statement and then rolls the whole run back, which
        proves the DDL and the privilege block apply without leaving anything behind.
        """
        from psycopg import sql

        runtime_role = identifier(
            os.environ.get("METACOGNITIVE_RUNTIME_ROLE", "metacognitive_runtime")
        )
        applied, skipped = [], []
        with self.transaction(admin=True, scoped=False, commit=not dry_run) as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)", (self.schema,)
            )
            conn.execute(
                sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(
                    sql.Identifier(self.schema)
                )
            )
            conn.execute(
                sql.SQL("SET LOCAL search_path TO {}, pg_catalog, pg_temp").format(
                    sql.Identifier(self.schema)
                )
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS migrations ("
                "version text PRIMARY KEY, digest text NOT NULL,"
                " applied_at timestamptz NOT NULL DEFAULT clock_timestamp())"
            )
            for path in sorted((PACKAGE / "migrations").glob("[0-9][0-9][0-9]_*.sql")):
                if path.stem.startswith("000_"):
                    continue
                payload = path.read_bytes()
                digest = sha256(payload).hexdigest()
                old = conn.execute(
                    "SELECT digest FROM migrations WHERE version = %s", (path.stem,)
                ).fetchone()
                if old:
                    if old["digest"] != digest:
                        raise ValueError(
                            f"Previously applied migration changed: {path.stem}"
                        )
                    skipped.append(path.stem)
                    continue
                text = (payload.decode("utf-8").replace("__RUNTIME_ROLE__", runtime_role)
                        .replace("__SCHEMA__", self.schema))
                with conn.transaction():
                    conn.execute(sql.SQL(text), prepare=False)
                    conn.execute(
                        "INSERT INTO migrations(version, digest) VALUES (%s, %s)",
                        (path.stem, digest),
                    )
                applied.append(path.stem)
            tables = [
                row["table_name"]
                for row in conn.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = %s ORDER BY table_name",
                    (self.schema,),
                ).fetchall()
            ]
            privileges = {}
            for table in TABLES:
                privileges[table] = conn.execute(
                    "SELECT privilege_type FROM information_schema.role_table_grants "
                    "WHERE table_schema = %s AND table_name = %s AND grantee = %s "
                    "ORDER BY privilege_type",
                    (self.schema, table, runtime_role),
                ).fetchall()
            privileges = {
                table: [row["privilege_type"] for row in rows]
                for table, rows in privileges.items()
            }
            columns = conn.execute(
                "SELECT table_name, column_name FROM information_schema.role_column_grants "
                "WHERE table_schema = %s AND grantee = %s AND privilege_type = 'UPDATE' "
                "ORDER BY table_name, column_name",
                (self.schema, runtime_role),
            ).fetchall()
        return {
            "schema": self.schema,
            "dry_run": dry_run,
            "applied": applied,
            "already_applied": skipped,
            "tables": tables,
            "runtime_role": runtime_role,
            "runtime_table_privileges": privileges,
            "runtime_update_columns": sorted(
                f"{row['table_name']}.{row['column_name']}" for row in columns
            ),
        }

    def drop_fixture(self) -> None:
        from psycopg import sql

        if not FIXTURE.fullmatch(self.schema):
            raise ValueError("Only a unique fixture schema may be dropped")
        with self.transaction(admin=True, scoped=False) as conn:
            conn.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema))
            )
