"""guide seen at

Миграция a2d7e4b8c1f6, создана 2026-12-01 03:00.
Предыдущая миграция: f1c6a3e9b5d2

Инструкция «Как заказать»: когда клиент её увидел (показываем один раз).

upgrade()   — применить изменение (alembic upgrade head)
downgrade() — откатить его (alembic downgrade -1)
"""

from alembic import op
import sqlalchemy as sa


revision = 'a2d7e4b8c1f6'
down_revision = 'f1c6a3e9b5d2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('customers', sa.Column('guide_seen_at', sa.DateTime(timezone=True), nullable=True))
    # Те, кто уже заказывал, и так разобрались — им инструкцию не показываем.
    op.execute(
        "UPDATE customers SET guide_seen_at = now() "
        "WHERE id IN (SELECT DISTINCT customer_id FROM orders)"
    )


def downgrade() -> None:
    op.drop_column('customers', 'guide_seen_at')
