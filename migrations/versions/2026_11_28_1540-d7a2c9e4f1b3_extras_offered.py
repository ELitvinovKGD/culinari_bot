"""extras offered

Миграция d7a2c9e4f1b3, создана 2026-11-28 15:40.
Предыдущая миграция: c4e1a7d2b9f0

Лавка помнит, сколько порций уже предложено как «➕ Дополнительные блюда».

upgrade()   — применить изменение (alembic upgrade head)
downgrade() — откатить его (alembic downgrade -1)
"""

from alembic import op
import sqlalchemy as sa


revision = 'd7a2c9e4f1b3'
down_revision = 'c4e1a7d2b9f0'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('issues', sa.Column('extras_offered', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('issues', 'extras_offered')
