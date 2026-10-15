from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import create_engine, inspect, text

ROOT = Path(__file__).parents[1]
MIGRATION = ROOT / "migrations/versions/p4q5r6s7t8u9_cleaning_operations.py"


def test_operation_migration_declares_single_head_and_legacy_guard_contract():
    source = MIGRATION.read_text(encoding="utf-8")
    assert 'revision = "p4q5r6s7t8u9"' in source
    assert 'down_revision = "o2p3q4r5s6t7"' in source
    assert "legacy_owner_guard" in source
    assert "model_task" in source
    assert "cleaning_document" in source
    assert "publication_shard" in source
    assert "candidate_fingerprint" in source
    assert "content_sha256" in source
    assert "_pending_dify_document_id" in source
    assert "HAVING COUNT(*) > 1" in source


def test_legacy_guard_key_is_stable_and_operation_schema_is_readable(tmp_path: Path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'schema.db').as_posix()}")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE TABLE cleaning_operation ("
                    "id VARCHAR(36) PRIMARY KEY, operation_key VARCHAR(64) UNIQUE NOT NULL, "
                    "operation_token VARCHAR(128) UNIQUE NOT NULL, kind VARCHAR(50) NOT NULL, "
                    "owner_type VARCHAR(40) NOT NULL, owner_id VARCHAR(100) NOT NULL, "
                    "batch_id VARCHAR(36), request_fingerprint VARCHAR(64) NOT NULL, "
                    "provider_resource_id VARCHAR(128), state VARCHAR(24) NOT NULL, "
                    "resolution VARCHAR(64) NOT NULL, cost_state VARCHAR(16) NOT NULL)"
                )
            )
            key = hashlib.sha256(b"legacy-owner:model_task:task-1").hexdigest()
            connection.execute(
                text(
                    "INSERT INTO cleaning_operation "
                    "(id, operation_key, operation_token, kind, owner_type, owner_id, "
                    "batch_id, request_fingerprint, state, resolution, cost_state) "
                    "VALUES (:id, :key, :token, 'legacy_owner_guard', 'model_task', "
                    "'task-1', 'batch-1', 'candidate', 'legacy_guarded', "
                    "'legacy_unreconciled', 'none')"
                ),
                {"id": key[:36], "key": key, "token": f"legacy:{key}"},
            )
            row = connection.execute(
                text(
                    "SELECT kind, owner_type, batch_id, request_fingerprint, resolution "
                    "FROM cleaning_operation WHERE operation_key = :key"
                ),
                {"key": key},
            ).one()
            assert tuple(row) == (
                "legacy_owner_guard",
                "model_task",
                "batch-1",
                "candidate",
                "legacy_unreconciled",
            )
        columns = {column["name"] for column in inspect(engine).get_columns("cleaning_operation")}
        assert {"batch_id", "request_fingerprint", "provider_resource_id"} <= columns
    finally:
        engine.dispose()


def test_alembic_upgrade_reaches_operation_head(tmp_path: Path):
    database_url = f"sqlite:///{(tmp_path / 'alembic.db').as_posix()}"
    env = os.environ.copy()
    env.update({"APP_ENV": "test", "DATABASE_URL": database_url})
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    engine = create_engine(database_url)
    try:
        inspector = inspect(engine)
        assert "cleaning_operation" in inspector.get_table_names()
        assert "uq_cleaning_document_file_sequence" in {
            index["name"] for index in inspector.get_indexes("cleaning_document")
        }
    finally:
        engine.dispose()
