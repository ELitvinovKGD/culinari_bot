"""special lavka

Миграция b5c8e2f7a9d4, создана 2026-12-06 01:00.
Предыдущая миграция: a2d7e4b8c1f6

Несколько лавок на приёме одновременно (решение от 05.12):
- issues.is_special — особая лавка (например новогодняя), их может быть
  открыто сколько угодно параллельно с одной обычной;
- customers.current_issue_id — какую лавку клиент сейчас смотрит.

upgrade()   — применить изменение (alembic upgrade head)
downgrade() — откатить его (alembic downgrade -1)
"""

from alembic import op
import sqlalchemy as sa


revision = 'b5c8e2f7a9d4'
down_revision = 'a2d7e4b8c1f6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # server_default=false — у уже существующих лавок значение «обычная».
    op.add_column('issues', sa.Column('is_special', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('customers', sa.Column('current_issue_id', sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column('customers', 'current_issue_id')
    op.drop_column('issues', 'is_special')
