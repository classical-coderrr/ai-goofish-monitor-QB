"""便携版 003 去重历史升级；只在 Launcher 停写并验证备份后调用。"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Callable

from sqlalchemy import text
from sqlalchemy.engine import Engine

from src.portable.dedup_ddl import (
    BACKFILL_STATEMENT, CREATE_STATEMENTS, MIGRATION_CHECKSUM, MIGRATION_ID, ddl_checksum,
)
from src.portable.schema import DatabaseRoles, _acquire_schema_lock
from src.portable.schema_catalog import V2_FINGERPRINT, V3_FINGERPRINT
from src.portable.schema_fingerprint import public_schema_fingerprint
from src.portable.upstream_migration import (
    MigrationResult, UpstreamMigrationError, _assert_instance, _assert_migration_record, _assert_no_unknown_schema,
    _assert_v2_grants,
)

logger = logging.getLogger(__name__)


def _assert_v3_grants(connection, roles: DatabaseRoles) -> None:
    _assert_v2_grants(connection, roles)
    for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
        if not connection.execute(text(
            "SELECT has_table_privilege(:role, 'public.processed_items', :privilege)"
        ), {"role": roles.app, "privilege": privilege}).scalar_one():
            raise UpstreamMigrationError("app role is missing dedup history grant")
        if connection.execute(text(
            "SELECT has_table_privilege(:role, 'public.processed_items', :privilege)"
        ), {"role": roles.probe, "privilege": privilege}).scalar_one():
            raise UpstreamMigrationError("probe role has dedup history grant")


def migrate_dedup_schema(
    engine: Engine, roles: DatabaseRoles, *, pgdata: Path, instance_id: str,
    verify_maintenance: Callable[[], None], verify_backup: Callable[[], None],
) -> MigrationResult:
    roles.validated()
    try:
        instance_id = str(uuid.UUID(instance_id))
    except (TypeError, ValueError, AttributeError):
        raise UpstreamMigrationError("migration instance identity is invalid") from None
    if not pgdata.is_absolute() or not callable(verify_maintenance) or not callable(verify_backup):
        raise UpstreamMigrationError("migration requires explicit owned target and safety checks")
    if ddl_checksum() != MIGRATION_CHECKSUM:
        raise UpstreamMigrationError("migration DDL checksum differs")
    try:
        verify_maintenance()
        verify_backup()
        with engine.begin() as connection:
            connection.execute(text('SET LOCAL search_path = pg_catalog, "public"'))
            _acquire_schema_lock(connection)
            verify_maintenance()
            _assert_instance(connection, pgdata=pgdata, instance_id=instance_id, roles=roles)
            _assert_no_unknown_schema(connection)
            version_rows = connection.execute(text("SELECT version FROM public.app_schema_version LIMIT 2")).fetchall()
            if len(version_rows) != 1 or version_rows[0][0] not in (2, 3):
                raise UpstreamMigrationError("schema version is missing or unsupported")
            version = version_rows[0][0]
            fingerprint = public_schema_fingerprint(connection)
            if version == 3:
                if fingerprint != V3_FINGERPRINT:
                    raise UpstreamMigrationError("schema v3 fingerprint differs")
                rows = connection.execute(text(
                    "SELECT migration_id, checksum FROM public.app_schema_migrations ORDER BY migration_id LIMIT 3"
                )).fetchall()
                from src.portable.upstream_ddl import MIGRATION_ID as V2_ID, MIGRATION_CHECKSUM as V2_CHECKSUM
                if rows != [(V2_ID, V2_CHECKSUM), (MIGRATION_ID, MIGRATION_CHECKSUM)]:
                    raise UpstreamMigrationError("migration record differs")
                _assert_v3_grants(connection, roles)
                status = "already_applied"
            else:
                if fingerprint != V2_FINGERPRINT:
                    raise UpstreamMigrationError("schema v2 fingerprint differs")
                _assert_migration_record(connection)
                _assert_v2_grants(connection, roles)
                for statement in CREATE_STATEMENTS:
                    connection.execute(text(statement))
                connection.execute(text(BACKFILL_STATEMENT))
                connection.execute(text(
                    "ALTER TABLE public.app_schema_version DROP CONSTRAINT app_schema_version_version_check"
                ))
                connection.execute(text(
                    "ALTER TABLE public.app_schema_version ADD CONSTRAINT app_schema_version_version_check "
                    "CHECK (version IN (1, 2, 3))"
                ))
                connection.execute(text("UPDATE public.app_schema_version SET version = 3"))
                connection.execute(text(
                    "INSERT INTO public.app_schema_migrations (migration_id, checksum) VALUES (:id, :checksum)"
                ), {"id": MIGRATION_ID, "checksum": MIGRATION_CHECKSUM})
                app = '"' + roles.app + '"'
                probe = '"' + roles.probe + '"'
                connection.execute(text(
                    'REVOKE ALL PRIVILEGES ON TABLE public.processed_items FROM PUBLIC, ' + app + ', ' + probe
                ))
                connection.execute(text(
                    'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.processed_items TO ' + app
                ))
                if public_schema_fingerprint(connection) != V3_FINGERPRINT:
                    raise UpstreamMigrationError("schema v3 post-migration fingerprint differs")
                _assert_v3_grants(connection, roles)
                status = "applied"
            verify_backup()
            verify_maintenance()
            return MigrationResult(3, status)
    except UpstreamMigrationError:
        raise
    except Exception:
        logger.error("Portable dedup migration failed", extra={"event": "dedup_migration_failed"})
        raise UpstreamMigrationError("portable dedup migration failed safely") from None
