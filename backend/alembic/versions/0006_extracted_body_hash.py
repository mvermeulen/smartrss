"""Add items.extracted_body_hash + partial index and backfill existing hashes (Y-05).

Revision ID: 0006_extracted_body_hash
Revises: 0005_milestone_1e_clustering
Create Date: 2026-11-29 18:40:00+00:00
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006_extracted_body_hash"
down_revision: str | Sequence[str] | None = "0005_milestone_1e_clustering"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BATCH_SIZE = 500
_WHITESPACE_RE = re.compile(r"\s+")


def _body_hash(text: str | None) -> str | None:
    if not text:
        return None
    norm = _WHITESPACE_RE.sub(" ", text).strip()
    if not norm:
        return None
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def upgrade() -> None:
    op.add_column("items", sa.Column("extracted_body_hash", sa.Text(), nullable=True))
    op.create_index(
        "ix_items_extracted_body_hash",
        "items",
        ["extracted_body_hash", sa.text("fetched_at DESC")],
        postgresql_where=sa.text("extracted_body_hash IS NOT NULL"),
    )

    # Backfill extracted_body_hash on existing rows with extracted_text (server-only, non-synced)
    bind = op.get_bind()
    last_id = None
    while True:
        if last_id is None:
            rows = bind.execute(
                sa.text(
                    """
                    SELECT id, extracted_text
                    FROM items
                    WHERE extracted_text IS NOT NULL
                    ORDER BY id ASC
                    LIMIT :batch_size
                    """
                ),
                {"batch_size": _BATCH_SIZE},
            ).fetchall()
        else:
            rows = bind.execute(
                sa.text(
                    """
                    SELECT id, extracted_text
                    FROM items
                    WHERE extracted_text IS NOT NULL
                      AND id > :last_id
                    ORDER BY id ASC
                    LIMIT :batch_size
                    """
                ),
                {"last_id": last_id, "batch_size": _BATCH_SIZE},
            ).fetchall()

        if not rows:
            break

        last_id = rows[-1].id
        updates = []
        for row in rows:
            digest = _body_hash(row.extracted_text)
            if digest is not None:
                updates.append({"item_id": row.id, "body_hash": digest})
        if updates:
            bind.execute(
                sa.text(
                    """
                    UPDATE items
                    SET extracted_body_hash = :body_hash
                    WHERE id = :item_id
                    """
                ),
                updates,
            )


def downgrade() -> None:
    op.drop_index("ix_items_extracted_body_hash", table_name="items")
    op.drop_column("items", "extracted_body_hash")
