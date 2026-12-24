-- New Supabase projects no longer grant the API roles access to tables in the public
-- schema, so the bot's secret key gets "permission denied" without these grants.
-- https://supabase.com/changelog/45329-breaking-change-tables-not-exposed-to-data-and-graphql-api-automatically
BEGIN;

ALTER TABLE weather_ensemble_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE actual_temperature_outcomes ENABLE ROW LEVEL SECURITY;
ALTER TABLE macro_indicator_series ENABLE ROW LEVEL SECURITY;
ALTER TABLE macro_market_outcomes ENABLE ROW LEVEL SECURITY;
ALTER TABLE weather_market_outcomes ENABLE ROW LEVEL SECURITY;
ALTER TABLE paper_accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE paper_ledger_entries ENABLE ROW LEVEL SECURITY;

-- The role only exists on Supabase, so skip this on a plain Postgres database.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        GRANT USAGE ON SCHEMA public TO service_role;
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO service_role;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO service_role;

        -- Cover tables that later migrations create.
        ALTER DEFAULT PRIVILEGES IN SCHEMA public
            GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO service_role;
        ALTER DEFAULT PRIVILEGES IN SCHEMA public
            GRANT USAGE, SELECT ON SEQUENCES TO service_role;
    END IF;
END
$$;

COMMIT;
