"""Store the user-selected video website cookie file path."""

from alembic import op
import sqlalchemy as sa


revision = "0015_ytdlp_cookies_file"
down_revision = "0014_pipeline_lanes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("app_settings", sa.Column("ytdlp_cookies_file", sa.Text(), nullable=True))
    op.add_column("app_settings", sa.Column("ytdlp_auto_login", sa.Boolean(),
                                          nullable=False, server_default=sa.true()))


def downgrade() -> None:
    with op.batch_alter_table("app_settings") as batch:
        batch.drop_column("ytdlp_auto_login")
        batch.drop_column("ytdlp_cookies_file")
