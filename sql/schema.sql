-- Options chain snapshots collected daily from Yahoo Finance via yfinance.
-- Run once in the Supabase SQL editor (or with psql) before the first collection.

create table if not exists public.options_chain_snapshots (
    id               bigint generated always as identity primary key,
    snapshot_ts      timestamptz      not null,           -- when the collector ran (UTC)
    ticker           text             not null,           -- underlying symbol, e.g. SMH
    spot_price       numeric(14, 4),                      -- underlying price at snapshot time
    expiry           date             not null,
    strike           numeric(14, 4)   not null,
    option_type      char(1)          not null check (option_type in ('C', 'P')),
    contract_symbol  text             not null,           -- OCC-style symbol from Yahoo
    bid              numeric(14, 4),
    ask              numeric(14, 4),
    mid              numeric(14, 4),                      -- (bid + ask) / 2, null if either side is 0 or missing
    last_price       numeric(14, 4),
    last_trade_date  timestamptz,
    volume           bigint,
    open_interest    bigint,
    implied_vol      double precision,                    -- Yahoo impliedVolatility, as a decimal (0.45 = 45%)
    inserted_at      timestamptz      not null default now(),

    constraint options_chain_snapshots_uniq unique (snapshot_ts, contract_symbol)
);

create index if not exists options_chain_snapshots_ticker_ts_idx
    on public.options_chain_snapshots (ticker, snapshot_ts desc);

create index if not exists options_chain_snapshots_ticker_expiry_strike_idx
    on public.options_chain_snapshots (ticker, expiry, strike, option_type);

-- Supabase exposes the public schema through its REST API.
-- Enabling RLS with no policies blocks anon/authenticated API access.
-- The collector connects as the postgres role, which bypasses RLS.
alter table public.options_chain_snapshots enable row level security;
