-- App-scoped accounts on the shared Riches Digital Ventures identity (Clerk user id). Additive and
-- idempotent; main.py's create_all also creates it. Rollback: migrations/005_app_accounts.down.sql
create table if not exists app_accounts (
    id          varchar primary key,
    identity_id varchar not null,
    app         varchar not null default 'kaventafi',
    status      varchar not null default 'active',
    created_at  timestamptz default now(),
    closed_at   timestamptz,
    constraint uq_app_accounts_identity_app unique (identity_id, app)
);
create index if not exists ix_app_accounts_identity_id on app_accounts (identity_id);
alter table app_accounts enable row level security;
