"""Record input format and the research context for edited answers."""

from alembic import op


revision = "a3b4c5d6e7f8"
down_revision = "z2a3b4c5d6e7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE analysis_job_inputs
            ADD COLUMN input_format ENUM('text', 'structured') DEFAULT NULL,
            ADD COLUMN research_edit_context JSON DEFAULT NULL
    """)


def downgrade() -> None:
    if op.get_bind().exec_driver_sql(
        "SELECT EXISTS (SELECT 1 FROM analysis_job_inputs WHERE research_edit_context IS NOT NULL)"
    ).scalar():
        raise RuntimeError("该数据库已有按澄清答复重新开始的 Job，禁止直接降级")
    op.execute("ALTER TABLE analysis_job_inputs DROP COLUMN input_format, DROP COLUMN research_edit_context")
