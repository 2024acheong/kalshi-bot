-- Keeps the tables that grow on every market update or forecast at a bounded size.
BEGIN;

-- One row per forecast run and ensemble member, instead of one row per forecast hour.
-- Old forecasts are kept because Open-Meteo only serves about three days of past members.
CREATE TABLE IF NOT EXISTS weather_forecast_archive (
    location_lat NUMERIC(6,3) NOT NULL,
    location_lon NUMERIC(6,3) NOT NULL,
    forecast_issued_at TIMESTAMPTZ NOT NULL,
    ensemble_member INTEGER NOT NULL,
    first_target_datetime TIMESTAMPTZ NOT NULL,
    -- Hourly temperatures from first_target_datetime, in hundredths of a degree C.
    temperatures_centi_c SMALLINT[] NOT NULL,
    PRIMARY KEY (location_lat, location_lon, forecast_issued_at, ensemble_member)
);

ALTER TABLE weather_forecast_archive ENABLE ROW LEVEL SECURITY;

CREATE OR REPLACE FUNCTION prune_trading_history(
    snapshot_max_age INTERVAL DEFAULT '7 days',
    snapshot_max_rows BIGINT DEFAULT 200000,
    rejected_max_age INTERVAL DEFAULT '3 days',
    rejected_max_rows BIGINT DEFAULT 25000,
    heartbeat_max_age INTERVAL DEFAULT '2 days',
    event_max_age INTERVAL DEFAULT '30 days'
) RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    rejected_cutoff TIMESTAMPTZ;
BEGIN
    -- "timestamp" can be Kalshi's last trade time, so age is measured from created_at.
    DELETE FROM market_snapshots
    WHERE created_at < now() - snapshot_max_age
       OR id <= (SELECT max(id) FROM market_snapshots) - snapshot_max_rows;

    -- Every blocked order is saved with its signal, which can happen on each price update.
    SELECT created_at INTO rejected_cutoff
    FROM orders
    WHERE status = 'rejected'
    ORDER BY created_at DESC
    OFFSET rejected_max_rows
    LIMIT 1;
    rejected_cutoff := greatest(rejected_cutoff, now() - rejected_max_age);

    DELETE FROM orders
    WHERE status = 'rejected'
      AND created_at <= rejected_cutoff
      AND NOT EXISTS (SELECT 1 FROM fills WHERE fills.order_id = orders.id);

    DELETE FROM signals
    WHERE created_at <= rejected_cutoff
      AND NOT EXISTS (SELECT 1 FROM orders WHERE orders.signal_id = signals.id);

    DELETE FROM system_events
    WHERE created_at < now() - event_max_age
       OR (event_type = 'worker_heartbeat' AND created_at < now() - heartbeat_max_age);
END
$$;

CREATE OR REPLACE FUNCTION archive_weather_forecasts(
    max_age INTERVAL DEFAULT '4 days'
) RETURNS VOID
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    cutoff TIMESTAMPTZ := now() - max_age;
BEGIN
    INSERT INTO weather_forecast_archive (
        location_lat, location_lon, forecast_issued_at, ensemble_member,
        first_target_datetime, temperatures_centi_c
    )
    SELECT
        location_lat,
        location_lon,
        forecast_issued_at,
        ensemble_member,
        min(target_datetime),
        array_agg((temperature_c * 100)::SMALLINT ORDER BY target_datetime)
    FROM weather_ensemble_snapshots
    WHERE forecast_issued_at < cutoff
    GROUP BY location_lat, location_lon, forecast_issued_at, ensemble_member
    ON CONFLICT DO NOTHING;

    DELETE FROM weather_ensemble_snapshots
    WHERE forecast_issued_at < cutoff;
END
$$;

REVOKE ALL ON FUNCTION prune_trading_history FROM PUBLIC;
REVOKE ALL ON FUNCTION archive_weather_forecasts FROM PUBLIC;

-- Run them inside the database. Plain Postgres without pg_cron can call them by hand.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_cron') THEN
        CREATE EXTENSION IF NOT EXISTS pg_cron WITH SCHEMA pg_catalog;
        PERFORM cron.schedule(
            'prune-trading-history', '7 * * * *', 'SELECT public.prune_trading_history()'
        );
        PERFORM cron.schedule(
            'archive-weather-forecasts', '37 3 * * *', 'SELECT public.archive_weather_forecasts()'
        );
        -- pg_cron logs every run and never clears its own log.
        PERFORM cron.schedule(
            'prune-cron-log',
            '47 3 * * *',
            $job$DELETE FROM cron.job_run_details WHERE end_time < now() - interval '7 days'$job$
        );
    ELSE
        RAISE NOTICE 'pg_cron is not available, so automatic cleanup is not scheduled';
    END IF;
END
$$;

COMMIT;
