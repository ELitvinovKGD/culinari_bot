"""changes batch and address note

Миграция e8b3d1f5a2c7, создана 2026-11-29 03:00.
Предыдущая миграция: d7a2c9e4f1b3

1. Заказы сразу шефу, изменения — одной сводкой через 10 минут:
   orders.changes_since, notified_lines, notified_total.
2. «Как найти» (подъезд, этаж, ориентир) отдельным полем:
   customers / recipients / orders .address_note.

upgrade()   — применить изменение (alembic upgrade head)
downgrade() — откатить его (alembic downgrade -1)
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = 'e8b3d1f5a2c7'
down_revision = 'd7a2c9e4f1b3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('orders', sa.Column('changes_since', sa.DateTime(timezone=True), nullable=True))
    op.create_index(op.f('ix_orders_changes_since'), 'orders', ['changes_since'], unique=False)
    # JSONB, а не JSON: у JSON в PostgreSQL нет «равно», и SELECT DISTINCT по заказам падал бы.
    op.add_column('orders', sa.Column('notified_lines', sa.JSON().with_variant(postgresql.JSONB(), 'postgresql'), nullable=True))
    op.add_column('orders', sa.Column('notified_total', sa.Integer(), nullable=True))
    for table in ('customers', 'recipients', 'orders'):
        op.add_column(table, sa.Column('address_note', sa.Text(), nullable=True))
    # Заказы, которые ещё «дозревали» по старым правилам, считаем отправленными:
    # новая фоновая задача их больше не ищет.
    op.execute("UPDATE orders SET confirmed_at = created_at WHERE confirmed_at IS NULL")


def downgrade() -> None:
    for table in ('customers', 'recipients', 'orders'):
        op.drop_column(table, 'address_note')
    op.drop_column('orders', 'notified_total')
    op.drop_column('orders', 'notified_lines')
    op.drop_index(op.f('ix_orders_changes_since'), table_name='orders')
    op.drop_column('orders', 'changes_since')
