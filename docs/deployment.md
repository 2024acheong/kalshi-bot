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

Create one Railway service per row. Under the service's Settings, enter the custom build command, the custom start command and, for cron jobs, the schedule:

| Service | Start command | Install packages | Schedule |
| --- | --- | --- | --- |
| API | `uvicorn api.main:app --host 0.0.0.0 --port $PORT` | `-e packages/core -e apps/api` | always on |
| Worker | `python -m worker.main` | `-e packages/core -e services/worker -e services/models` | always on |
| Weather Nowcast | `python -m weather_nowcast.main` | `-e packages/core -e services/worker -e services/weather_nowcast` | always on |
| Macro Daily | `python scripts/jobs/macro_daily.py` | `-e packages/core -e services/models -e services/worker` | `30 12 * * 1-5` |
| Weather Forecasts | `python scripts/jobs/weather_forecasts.py` | `-e packages/core -e services/models` | `15 */6 * * *` |
| Weather Daily | `python scripts/jobs/weather_daily.py` | `-e packages/core -e services/models` | `45 10 * * *` |

The build command is `python -m pip install` followed by the packages in the table. The API also needs the healthcheck path `/health`. Set the restart policy to "On Failure".

Railway cron schedules are UTC. Cron services should finish and exit; the worker is the only long-running market stream. Weather Nowcast also runs all day, but only trades on paper and needs just `SUPABASE_URL` and `SUPABASE_SECRET_KEY`.

On a new database, Weather Daily logs `No weather model trained today` until Weather Forecasts has stored forecasts for days whose markets have since settled, usually two to three days.

Railway [stops reading](https://docs.railway.com/config-as-code/reference) `railway.toml` files on January 1, 2027, and services created recently already ignore them. The files in `railway/` only matter to older services until then. Before that date, check that each older service has the settings above saved in the dashboard.

Railway builds with Railpack, which reads `railpack.json` in the repository root. It adds the `libgomp1` system package, because LightGBM cannot be imported without it. Older services may still build with Nixpacks, where the root `nixpacks.toml` makes sure Python is included.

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
