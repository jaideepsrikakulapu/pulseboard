"""Enforce one normalized task title per workspace.

Revision ID: 0002_unique_project_task_titles
Revises: 0001_initial
"""
from __future__ import annotations

import hashlib
import unicodedata

from alembic import op
import sqlalchemy as sa

revision = "0002_unique_project_task_titles"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def _normalized_title(value: str | None) -> str:
    normalized = unicodedata.normalize("NFKC", value or "")
    return " ".join(normalized.split()).casefold()


def _title_key(value: str | None, row_id: int) -> str:
    normalized = _normalized_title(value)
    # Invalid legacy blank titles are kept as individual rows; new API writes
    # reject blank titles before they reach the database.
    if not normalized:
        normalized = f"__legacy_empty_title__:{row_id}"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _timestamp(value):
    if value is None:
        return 0.0
    if getattr(value, "tzinfo", None) is None:
        from datetime import timezone
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


def upgrade():
    op.add_column("task", sa.Column("title_key", sa.String(length=64), nullable=True))
    bind = op.get_bind()
    task = sa.table(
        "task",
        sa.column("id", sa.Integer()),
        sa.column("project_id", sa.Integer()),
        sa.column("title", sa.String(length=140)),
        sa.column("title_key", sa.String(length=64)),
        sa.column("description", sa.String(length=1200)),
        sa.column("status", sa.String(length=24)),
        sa.column("priority", sa.String(length=12)),
        sa.column("assignee_id", sa.Integer()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )

    rows = bind.execute(
        sa.select(
            task.c.id, task.c.project_id, task.c.title, task.c.description,
            task.c.status, task.c.priority, task.c.assignee_id,
            task.c.created_at, task.c.updated_at,
        ).order_by(task.c.project_id.asc(), task.c.created_at.asc(), task.c.id.asc())
    ).mappings().all()

    groups: dict[tuple[int, str], list[dict]] = {}
    for row in rows:
        key = _title_key(row["title"], row["id"])
        groups.setdefault((row["project_id"], key), []).append(dict(row))

    status_rank = {"backlog": 0, "in_progress": 1, "review": 2, "done": 3}
    priority_rank = {"low": 0, "medium": 1, "high": 2}
    duplicate_ids: list[int] = []

    for (_project_id, key), group in groups.items():
        # Keep the earliest-created row (lowest ID) as the canonical task.
        canonical = group[0]
        latest = max(group, key=lambda row: (_timestamp(row["updated_at"]), row["id"]))
        best_description = max(
            group,
            key=lambda row: (
                len((row["description"] or "").strip()),
                _timestamp(row["updated_at"]),
                row["id"],
            ),
        )
        merged_status = max(
            (row["status"] for row in group),
            key=lambda value: status_rank.get(value, -1),
        )
        merged_priority = max(
            (row["priority"] for row in group),
            key=lambda value: priority_rank.get(value, -1),
        )
        latest_updated = max(group, key=lambda row: (_timestamp(row["updated_at"]), row["id"]))["updated_at"]

        bind.execute(
            task.update().where(task.c.id == canonical["id"]).values(
                title_key=key,
                description=best_description["description"] or "",
                status=merged_status,
                priority=merged_priority,
                assignee_id=latest["assignee_id"],
                updated_at=latest_updated or canonical["updated_at"],
            )
        )
        duplicate_ids.extend(row["id"] for row in group[1:])

    if duplicate_ids:
        bind.execute(task.delete().where(task.c.id.in_(duplicate_ids)))

    # Batch mode supports the SQLite development database as well as PostgreSQL.
    with op.batch_alter_table("task") as batch_op:
        batch_op.alter_column(
            "title_key", existing_type=sa.String(length=64), nullable=False
        )

    op.create_index(
        "uq_task_project_title_key", "task", ["project_id", "title_key"], unique=True
    )


def downgrade():
    op.drop_index("uq_task_project_title_key", table_name="task")
    op.drop_column("task", "title_key")
