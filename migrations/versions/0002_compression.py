"""compression fields and audit table

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-03

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("conversations", sa.Column("summary", sa.Text(), nullable=True))
    op.add_column(
        "conversations", sa.Column("summary_until_id", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "conversations",
        sa.Column(
            "context_tokens",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "conversations",
        sa.Column(
            "last_context_chars",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "conversations",
        sa.Column(
            "auto_compress",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )
    op.add_column(
        "conversations", sa.Column("context_limit", sa.Integer(), nullable=True)
    )
    op.create_table(
        "compressions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "conversation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("until_message_id", sa.BigInteger(), nullable=False),
        sa.Column("keep_tokens", sa.Integer(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_compressions_conversation", "compressions", ["conversation_id"]
    )


def downgrade() -> None:
    op.drop_table("compressions")
    op.drop_column("conversations", "context_limit")
    op.drop_column("conversations", "auto_compress")
    op.drop_column("conversations", "last_context_chars")
    op.drop_column("conversations", "context_tokens")
    op.drop_column("conversations", "summary_until_id")
    op.drop_column("conversations", "summary")
