"""partial-message compression boundary

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-03

"""

from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column(
            "summary_from_offset",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "compressions",
        sa.Column(
            "char_offset",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    # v1 语义把边界消息整条计入摘要；回填为完整长度，历史数据可无缝续接
    op.execute(
        "UPDATE conversations c SET summary_from_offset = length(m.content) "
        "FROM messages m WHERE c.summary_until_id = m.id"
    )
    op.execute(
        "UPDATE compressions cp SET char_offset = length(m.content) "
        "FROM messages m WHERE cp.until_message_id = m.id"
    )


def downgrade() -> None:
    op.drop_column("compressions", "char_offset")
    op.drop_column("conversations", "summary_from_offset")
