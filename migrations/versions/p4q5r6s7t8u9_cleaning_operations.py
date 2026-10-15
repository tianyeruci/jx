"""Add durable cleaning operation journal and legacy model guards."""

from __future__ import annotations

import hashlib
import json
import uuid

import sqlalchemy as sa
from alembic import op

revision = "p4q5r6s7t8u9"
down_revision = "o2p3q4r5s6t7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    duplicate = bind.execute(
        sa.text(
            "SELECT file_id, sequence FROM cleaning_document "
            "GROUP BY file_id, sequence HAVING COUNT(*) > 1 LIMIT 1"
        )
    ).first()
    if duplicate is not None:
        raise RuntimeError("cleaning_document 存在重复 file_id/sequence，拒绝迁移")

    if bind.dialect.name == "sqlite":
        op.create_index(
            "uq_cleaning_document_file_sequence",
            "cleaning_document",
            ["file_id", "sequence"],
            unique=True,
        )
    else:
        op.create_unique_constraint(
            "uq_cleaning_document_file_sequence",
            "cleaning_document",
            ["file_id", "sequence"],
        )
    op.create_table(
        "cleaning_operation",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("operation_key", sa.String(length=64), nullable=False),
        sa.Column("operation_token", sa.String(length=128), nullable=False),
        sa.Column("kind", sa.String(length=50), nullable=False),
        sa.Column("provider", sa.String(length=50), nullable=False, server_default=""),
        sa.Column("owner_type", sa.String(length=40), nullable=False),
        sa.Column("owner_id", sa.String(length=100), nullable=False),
        sa.Column("batch_id", sa.String(length=36), nullable=True),
        sa.Column("generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ordinal", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("provider_marker", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("provider_resource_id", sa.String(length=128), nullable=True),
        sa.Column("state", sa.String(length=24), nullable=False, server_default="prepared"),
        sa.Column("resolution", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("business_applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("reserved_cost_high", sa.Numeric(18, 6), nullable=False, server_default="0"),
        sa.Column("actual_cost", sa.Numeric(18, 6), nullable=True),
        sa.Column("cost_state", sa.String(length=16), nullable=False, server_default="none"),
        sa.Column("admission_day", sa.Date(), nullable=True),
        sa.Column("price_model", sa.String(length=100), nullable=False, server_default=""),
        sa.Column("price_mode", sa.String(length=16), nullable=False, server_default=""),
        sa.Column("price_currency", sa.String(length=16), nullable=False, server_default="CNY"),
        sa.Column("input_price_per_million", sa.Numeric(18, 8), nullable=True),
        sa.Column("output_price_per_million", sa.Numeric(18, 8), nullable=True),
        sa.Column("price_version", sa.String(length=100), nullable=False, server_default=""),
        sa.Column("price_effective_date", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("price_valid_until", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("input_token_ceiling", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_token_ceiling", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("acceptance_run_id", sa.String(length=100), nullable=True),
        sa.Column("acceptance_run_fingerprint", sa.String(length=128), nullable=True),
        sa.Column("acceptance_run_limit", sa.Numeric(18, 6), nullable=True),
        sa.Column("reconciliation_evidence_sha256", sa.String(length=64), nullable=True),
    )
    if bind.dialect.name == "sqlite":
        op.create_index(
            "uq_cleaning_operation_key", "cleaning_operation", ["operation_key"], unique=True
        )
        op.create_index(
            "uq_cleaning_operation_token", "cleaning_operation", ["operation_token"], unique=True
        )
    else:
        op.create_unique_constraint(
            "uq_cleaning_operation_key", "cleaning_operation", ["operation_key"]
        )
        op.create_unique_constraint(
            "uq_cleaning_operation_token", "cleaning_operation", ["operation_token"]
        )
    op.create_index("ix_cleaning_operation_owner", "cleaning_operation", ["owner_type", "owner_id"])
    op.create_index("ix_cleaning_operation_batch", "cleaning_operation", ["batch_id"])
    op.create_index("ix_cleaning_operation_state", "cleaning_operation", ["state"])
    op.create_index("ix_cleaning_operation_admission_day", "cleaning_operation", ["admission_day"])
    op.create_index(
        "ix_cleaning_operation_acceptance_run", "cleaning_operation", ["acceptance_run_id"]
    )

    guards: list[tuple[str, str, str, str | None, str]] = []
    guards.extend(
        ("model_task", str(row[0]), "", str(row[1]), str(row[2] or ""))
        for row in bind.execute(
            sa.text("SELECT id, batch_id, candidate_fingerprint FROM model_cleaning_task")
        )
    )
    guards.extend(
        ("cleaning_document", str(row[0]), str(row[1] or ""), str(row[2]), str(row[3] or ""))
        for row in bind.execute(
            sa.text(
                "SELECT d.id, d.dify_document_id, f.batch_id, d.content_sha256 "
                "FROM cleaning_document d JOIN cleaning_file f ON f.id = d.file_id"
            )
        )
    )
    for row in bind.execute(
        sa.text(
            "SELECT s.id, s.dify_document_id, s.metadata_json, f.batch_id, s.content_sha256 "
            "FROM dify_publication_shard s JOIN cleaning_file f ON f.id = s.file_id"
        )
    ):
        metadata = row[2] if isinstance(row[2], dict) else json.loads(row[2] or "{}")
        guards.append(
            (
                "publication_shard",
                str(row[0]),
                str(row[1] or metadata.get("_pending_dify_document_id") or ""),
                str(row[3]),
                str(row[4] or ""),
            )
        )
    for owner_type, owner_id, provider_id, batch_id, request_fingerprint in guards:
        key = hashlib.sha256(f"legacy-owner:{owner_type}:{owner_id}".encode()).hexdigest()
        resolution = "legacy_known_id" if provider_id else "legacy_unreconciled"
        bind.execute(
            sa.text(
                "INSERT INTO cleaning_operation "
                "(id, created_at, updated_at, operation_key, operation_token, kind, provider, "
                "owner_type, owner_id, request_fingerprint, provider_marker, provider_resource_id, "
                "batch_id, "
                "state, resolution, cost_state, "
                "reserved_cost_high, price_model, price_mode, price_currency, "
                "input_token_ceiling, output_token_ceiling) "
                "VALUES (:id, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, :key, :token, "
                "'legacy_owner_guard', '', :owner_type, :owner, :request_fingerprint, '', :provider_id, "
                ":batch_id, "
                "'legacy_guarded', :resolution, 'none', 0, '', '', 'CNY', 0, 0)"
            ),
            {
                "id": str(uuid.UUID(hex=key[:32])),
                "key": key,
                "token": f"legacy:{key}",
                "owner_type": owner_type,
                "owner": owner_id,
                "provider_id": provider_id or None,
                "batch_id": batch_id,
                "request_fingerprint": request_fingerprint,
                "resolution": resolution,
            },
        )


def downgrade() -> None:
    bind = op.get_bind()
    for name in (
        "ix_cleaning_operation_acceptance_run",
        "ix_cleaning_operation_admission_day",
        "ix_cleaning_operation_state",
        "ix_cleaning_operation_batch",
        "ix_cleaning_operation_owner",
    ):
        op.drop_index(name, table_name="cleaning_operation")
    if bind.dialect.name == "sqlite":
        op.drop_index("uq_cleaning_operation_token", table_name="cleaning_operation")
        op.drop_index("uq_cleaning_operation_key", table_name="cleaning_operation")
    else:
        op.drop_constraint("uq_cleaning_operation_token", "cleaning_operation", type_="unique")
        op.drop_constraint("uq_cleaning_operation_key", "cleaning_operation", type_="unique")
    op.drop_table("cleaning_operation")
    if bind.dialect.name == "sqlite":
        op.drop_index("uq_cleaning_document_file_sequence", table_name="cleaning_document")
    else:
        op.drop_constraint(
            "uq_cleaning_document_file_sequence", "cleaning_document", type_="unique"
        )
