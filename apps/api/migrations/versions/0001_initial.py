"""Initial app schema.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-21
"""

from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        create schema if not exists app;

        create table app.users (
          id uuid primary key default gen_random_uuid(),
          email text unique not null,
          password_hash text,
          is_eval boolean not null default false,
          created_at timestamptz not null default now()
        );

        create table app.profiles (
          user_id uuid primary key references app.users on delete cascade,
          diet text not null check (diet in ('veg','jain','eggetarian','nonveg')),
          allergens text[] not null default '{}',
          city text not null,
          address text,
          lat double precision not null,
          lng double precision not null,
          default_budget int check (default_budget > 0)
        );

        create table app.tokens (
          token_hash bytea primary key,
          user_id uuid not null references app.users on delete cascade,
          kind text not null check (kind in ('session','mcp','agent','eval')),
          expires_at timestamptz not null,
          revoked_at timestamptz
        );

        create table app.restaurants (
          id text primary key,
          name text not null, city text not null, cuisine text not null,
          description text not null,
          lat double precision not null, lng double precision not null,
          rating numeric(2,1), open_hours text not null,
          is_open boolean not null, price_band int
        );

        create table app.dishes (
          id text primary key,
          restaurant_id text not null references app.restaurants,
          name text not null,
          veg_type text not null check (veg_type in ('veg','egg','nonveg')),
          jain_friendly boolean not null,
          spice_level int not null check (spice_level between 0 and 5),
          allergens text[] not null default '{}',
          price int not null check (price > 0),
          prep_minutes int not null, rating numeric(2,1)
        );

        create table app.carts (
          id uuid primary key default gen_random_uuid(),
          user_id uuid not null references app.users on delete cascade,
          restaurant_id text references app.restaurants,
          extra_allergens text[] not null default '{}',
          version int not null default 1,
          status text not null default 'active' check (status in ('active','ordered','abandoned'))
        );
        create unique index one_active_cart on app.carts(user_id) where status = 'active';

        create table app.cart_items (
          cart_id uuid references app.carts on delete cascade,
          dish_id text references app.dishes,
          quantity int not null check (quantity between 1 and 50),
          primary key (cart_id, dish_id)
        );

        create table app.confirmations (
          id uuid primary key default gen_random_uuid(),
          user_id uuid not null references app.users,
          cart_id uuid not null references app.carts,
          cart_version int not null,
          total int not null,
          max_total int,
          address_snapshot jsonb not null,
          needs_high_value_ack boolean not null,
          needs_budget_ack boolean not null,
          expires_at timestamptz not null,
          consumed_at timestamptz
        );

        create table app.orders (
          id uuid primary key default gen_random_uuid(),
          user_id uuid not null references app.users,
          restaurant_id text not null references app.restaurants,
          confirmation_id uuid not null unique references app.confirmations,
          total int not null, eta_minutes int not null,
          address_snapshot jsonb not null,
          placed_at timestamptz not null default now(),
          cancelled_at timestamptz
        );

        create table app.order_items (
          order_id uuid references app.orders on delete cascade,
          dish_id text references app.dishes,
          name text not null, unit_price int not null, quantity int not null,
          primary key (order_id, dish_id)
        );

        create table app.chat_sessions (
          id uuid primary key default gen_random_uuid(),
          user_id uuid not null references app.users on delete cascade,
          pending_confirmation_id uuid references app.confirmations,
          summary text,
          request_max_total int,
          created_at timestamptz not null default now()
        );

        create table app.chat_messages (
          id bigserial primary key,
          session_id uuid not null references app.chat_sessions on delete cascade,
          role text not null, content jsonb not null,
          created_at timestamptz not null default now()
        );

        create table app.agent_traces (
          id bigserial primary key,
          session_id uuid references app.chat_sessions on delete cascade,
          request_id text not null, model text,
          input_tokens int, output_tokens int, latency_ms int,
          tool_calls jsonb, outcome text,
          created_at timestamptz not null default now()
        );

        create index on app.restaurants (city, cuisine);
        create index on app.dishes (restaurant_id);
        create index on app.dishes using gin (allergens);
        create index on app.orders (user_id, placed_at desc);
        """
    )


def downgrade() -> None:
    op.execute("drop schema if exists app cascade;")
