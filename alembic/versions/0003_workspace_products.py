from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "products__new",
        sa.Column("workspace_id", sa.Text(), nullable=False),
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("brand", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("price_clp", sa.Integer(), nullable=False),
        sa.Column("unit_margin_clp", sa.Integer(), nullable=False),
        sa.Column("shelf_capacity", sa.Integer(), nullable=False),
        sa.Column("initial_stock", sa.Integer(), nullable=False),
        sa.Column("bay_id", sa.Text(), nullable=False),
        sa.Column("aisle", sa.Text(), nullable=False),
        sa.Column("aisle_distance_m", sa.Float(), nullable=False),
        sa.Column("restock_seconds", sa.Integer(), nullable=False),
        sa.Column("hourly_velocity", sa.Float(), nullable=False),
        sa.Column("substitute_sku_ids_json", sa.Text(), nullable=False),
        sa.Column("image_slug", sa.Text(), nullable=False),
        sa.Column("image_url", sa.Text(), nullable=False),
        sa.Column("updated_at_ms", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "sku_id"),
    )
    op.execute(
        "INSERT INTO products__new ("
        "workspace_id, sku_id, name, brand, category, price_clp, unit_margin_clp, "
        "shelf_capacity, initial_stock, bay_id, aisle, aisle_distance_m, "
        "restock_seconds, hourly_velocity, substitute_sku_ids_json, "
        "image_slug, image_url, updated_at_ms"
        ") SELECT 'default', sku_id, name, brand, category, price_clp, unit_margin_clp, "
        "shelf_capacity, initial_stock, bay_id, aisle, aisle_distance_m, "
        "restock_seconds, hourly_velocity, substitute_sku_ids_json, "
        "image_slug, image_url, updated_at_ms FROM products"
    )
    op.execute(
        "INSERT INTO products__new ("
        "workspace_id, sku_id, name, brand, category, price_clp, unit_margin_clp, "
        "shelf_capacity, initial_stock, bay_id, aisle, aisle_distance_m, "
        "restock_seconds, hourly_velocity, substitute_sku_ids_json, "
        "image_slug, image_url, updated_at_ms"
        ") SELECT 'shared', sku_id, name, brand, category, price_clp, unit_margin_clp, "
        "shelf_capacity, initial_stock, bay_id, aisle, aisle_distance_m, "
        "restock_seconds, hourly_velocity, substitute_sku_ids_json, "
        "image_slug, image_url, updated_at_ms FROM products"
    )
    op.drop_table("products")
    op.rename_table("products__new", "products")
    op.create_index(
        "idx_products_workspace_updated",
        "products",
        ["workspace_id", "updated_at_ms"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_products_workspace_updated", table_name="products")
    op.create_table(
        "products__old",
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("brand", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("price_clp", sa.Integer(), nullable=False),
        sa.Column("unit_margin_clp", sa.Integer(), nullable=False),
        sa.Column("shelf_capacity", sa.Integer(), nullable=False),
        sa.Column("initial_stock", sa.Integer(), nullable=False),
        sa.Column("bay_id", sa.Text(), nullable=False),
        sa.Column("aisle", sa.Text(), nullable=False),
        sa.Column("aisle_distance_m", sa.Float(), nullable=False),
        sa.Column("restock_seconds", sa.Integer(), nullable=False),
        sa.Column("hourly_velocity", sa.Float(), nullable=False),
        sa.Column("substitute_sku_ids_json", sa.Text(), nullable=False),
        sa.Column("image_slug", sa.Text(), nullable=False),
        sa.Column("image_url", sa.Text(), nullable=False),
        sa.Column("updated_at_ms", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("sku_id"),
    )
    op.execute(
        "INSERT OR IGNORE INTO products__old ("
        "sku_id, name, brand, category, price_clp, unit_margin_clp, "
        "shelf_capacity, initial_stock, bay_id, aisle, aisle_distance_m, "
        "restock_seconds, hourly_velocity, substitute_sku_ids_json, "
        "image_slug, image_url, updated_at_ms"
        ") SELECT sku_id, name, brand, category, price_clp, unit_margin_clp, "
        "shelf_capacity, initial_stock, bay_id, aisle, aisle_distance_m, "
        "restock_seconds, hourly_velocity, substitute_sku_ids_json, "
        "image_slug, image_url, updated_at_ms FROM products WHERE workspace_id = 'default'"
    )
    op.drop_table("products")
    op.rename_table("products__old", "products")
