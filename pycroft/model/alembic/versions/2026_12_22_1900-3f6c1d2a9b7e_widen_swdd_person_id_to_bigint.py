"""widen_swdd_person_id_to_bigint

Revision ID: 3f6c1d2a9b7e
Revises: a0fd5bf93d1d
Create Date: 2026-12-22 19:00:00.000000+00:00

"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "3f6c1d2a9b7e"
down_revision = "a0fd5bf93d1d"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column(
        "user",
        "swdd_person_id",
        existing_type=sa.Integer(),
        type_=sa.BigInteger(),
        existing_nullable=True,
    )
    op.alter_column(
        "pre_member",
        "swdd_person_id",
        existing_type=sa.Integer(),
        type_=sa.BigInteger(),
        existing_nullable=True,
    )


def downgrade():
    op.alter_column(
        "pre_member",
        "swdd_person_id",
        existing_type=sa.BigInteger(),
        type_=sa.Integer(),
        existing_nullable=True,
    )
    op.alter_column(
        "user",
        "swdd_person_id",
        existing_type=sa.BigInteger(),
        type_=sa.Integer(),
        existing_nullable=True,
    )
