"""cart reminded at

Миграция f1c6a3e9b5d2, создана 2026-11-30 19:00.
Предыдущая миграция: e8b3d1f5a2c7

Напоминание о незавершённом заказе (брошенной корзине): когда напоминали.

upgrade()   — применить изменение (alembic upgrade head)
downgrade() — откатить его (alembic downgrade -1)
"""

from alembic import op
import sqlalchemy as sa


revision = 'f1c6a3e9b5d2'
down_revision = 'e8b3d1f5a2c7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('customers', sa.Column('cart_reminded_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('customers', 'cart_reminded_at')
