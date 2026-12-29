# Railway + Vercel Deployment

This project deploys as separate services:

- Vercel: `apps/web`
- Railway: FastAPI control plane
- Railway: always-on worker
- Railway: always-on weather nowcast paper trader
- Railway cron: macro daily job
- Railway cron: weather forecast job
- Railway cron: weather daily outcome/train job

## Vercel

Create a Vercel project with root directory `apps/web`.

Set:

- `NEXT_PUBLIC_API_BASE_URL`: public Railway URL for the FastAPI service
- `SUPABASE_URL`
- `SUPABASE_SECRET_KEY`

The web project includes `apps/web/vercel.json` with the Next.js framework, install command, and build command.

## Railway Services

Create one Railway service per config file:

| Service | Config file | Start command | Schedule |
| --- | --- | --- | --- |
| API | `railway/api.toml` | `uvicorn api.main:app --host 0.0.0.0 --port $PORT` | always on |
| Worker | `railway/worker.toml` | `python -m worker.main` | always on |
| Weather Nowcast | `railway/weather-nowcast.toml` | `python -m weather_nowcast.main` | always on |
| Macro Daily | `railway/macro-daily.toml` | `python scripts/jobs/macro_daily.py` | `30 12 * * 1-5` |
| Weather Forecasts | `railway/weather-forecasts.toml` | `python scripts/jobs/weather_forecasts.py` | `15 */6 * * *` |
| Weather Daily | `railway/weather-daily.toml` | `python scripts/jobs/weather_daily.py` | `45 10 * * *` |

Railway cron schedules are UTC. Cron services should finish and exit; the worker is the only long-running market stream. Weather Nowcast also runs all day, but only trades on paper and needs just `SUPABASE_URL` and `SUPABASE_SECRET_KEY`.

On a new database, Weather Daily logs `No weather model trained today` until Weather Forecasts has stored forecasts for days whose markets have since settled, usually two to three days.

For each Railway service, point config-as-code at the matching file path, for example `/railway/worker.toml`. In a monorepo, Railway's root directory and config-file path are separate settings.

The root `nixpacks.toml` forces Railway's Nixpacks builder to include Python even though the monorepo also has Node workspace files.

## Database

Apply every file in `infra/migrations`, in filename order, before starting any service. They work on an empty Supabase project, and running them again is safe:

```bash
for f in infra/migrations/*.sql; do psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f "$f"; done
```

Without `psql`, paste each file into the Supabase SQL Editor instead.

### Automatic cleanup

`0013_data_retention.sql` schedules cleanup inside the database with `pg_cron`:

| Data | Kept |
| --- | --- |
| `market_snapshots` | 7 days, up to 200,000 rows |
| Rejected orders and their signals | 3 days, up to 25,000 orders |
| Hourly weather forecasts | 4 days, then moved to `weather_forecast_archive` in a compact form |
| Worker heartbeats | 2 days |
| Other system events | 30 days |

Other orders, fills, positions, the paper ledger and the weather archive are kept permanently, so check the database size now and then. To change a limit, edit the function defaults in a new migration.

## Required Variables

Set these on Railway services that need them:

- `SUPABASE_URL`
- `SUPABASE_SECRET_KEY` or `SUPABASE_SERVICE_KEY`
- `DATABASE_URL` for the worker: the Supabase **Session pooler** connection string (port 5432). Without it, the worker does not save price snapshots.
- `KALSHI_API_KEY_ID` for the worker. Without it Kalshi refuses the live connection, and the worker only checks prices every 30 seconds.
- `KALSHI_PRIVATE_KEY` (the key itself) or `KALSHI_PRIVATE_KEY_PATH` (a mounted file) for the worker
- `SNAPSHOT_INTERVAL_SECONDS=60` (optional): how often the worker saves a price snapshot of each market that changed. At 60 seconds, 20 markets fill the 200,000 rows that are kept in about 7 days. Strategies still see every change.
- `KALSHI_USE_DEMO=true`
- `KALSHI_LIVE_ENABLED=false`
- `FRED_API_KEY` for macro cron
- `JWT_SECRET`
- `OPERATOR_PASSWORD`
- `CORS_ALLOWED_ORIGINS=https://your-vercel-app.vercel.app`
- `WEATHER_OUTCOME_CITIES=NYC`
- `TICKER_REFRESH_INTERVAL_SECONDS=300` (optional): how often the worker replaces markets that have closed and settles paper positions in them

Keep live trading disabled until paper performance and kill-switch/risk checks are proven.

## CI/CD

GitHub Actions runs:

- Python editable installs and full `pytest`
- `pnpm install --frozen-lockfile`
- `pnpm --dir apps/web build`

Use branch protection so Railway/Vercel deploy from `dev` only after CI passes.
