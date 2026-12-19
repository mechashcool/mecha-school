"""Add general notes to school exams

Revision ID: sn1e2x3a4m5n
Revises: ms1a9c24f365
Create Date: 2026-12-19
"""

from alembic import op
import sqlalchemy as sa


revision = 'sn1e2x3a4m5n'
down_revision = 'ms1a9c24f365'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('exams', sa.Column('notes', sa.Text(), nullable=True))


def downgrade():
    op.drop_column('exams', 'notes')
