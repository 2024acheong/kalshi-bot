import { defineRailway, github, preserve, project, redis, service } from "railway/iac";

export default defineRailway(() => {
  const kalshiBot = github("2024acheong/kalshi-bot", { branch: "main", checkSuites: false });

  const Redis = redis("Redis", { region: "sfo", volume: { alerts: { usage: { "100": {}, "80": {}, "95": {} } }, allowOnlineResize: true, region: "sfo", sizeMB: 500 } });
  Redis.deploy = { multiRegionConfig: { sfo: { numReplicas: 1 } }, startCommand: "/bin/sh -c \"rm -rf $RAILWAY_VOLUME_MOUNT_PATH/lost+found/ && exec docker-entrypoint.sh redis-server --requirepass $REDIS_PASSWORD --save 60 1 --dir $RAILWAY_VOLUME_MOUNT_PATH\"" };
  Redis.networking = { privateNetworkEndpoint: "redis" };
  const weatherDaily = service("weather-daily", {
    source: kalshiBot,
    build: { buildCommand: "python -m pip install -U pip && python -m pip install -e packages/core -e services/models", buildEnvironment: "V3", builder: "NIXPACKS", watchPatterns: ["scripts/jobs/**", "services/models/**", "packages/core/**", "pyproject.toml"] },
    start: "python scripts/jobs/weather_daily.py",
    deploy: { cronSchedule: "45 10 * * *", restartPolicyMaxRetries: 1 },
    replicas: { "sfo": 1 },
    env: { FRED_API_KEY: preserve(), KALSHI_LIVE_ENABLED: preserve(), KALSHI_PRIVATE_KEY: preserve(), KALSHI_USE_DEMO: preserve(), LOG_LEVEL: preserve(), REDIS_URL: preserve(), SUPABASE_SECRET_KEY: preserve(), SUPABASE_URL: preserve() },
  });
  const weatherForecasts = service("weather-forecasts", {
    source: kalshiBot,
    build: { buildCommand: "python -m pip install -U pip && python -m pip install -e packages/core -e services/models", buildEnvironment: "V3", builder: "NIXPACKS", watchPatterns: ["scripts/jobs/**", "services/models/**", "packages/core/**", "pyproject.toml"] },
    start: "python scripts/jobs/weather_forecasts.py",
    deploy: { cronSchedule: "15 */6 * * *", restartPolicyMaxRetries: 1 },
    replicas: { "sfo": 1 },
    env: { FRED_API_KEY: preserve(), KALSHI_LIVE_ENABLED: preserve(), KALSHI_PRIVATE_KEY_ID: preserve(), KALSHI_USE_DEMO: preserve(), LOG_LEVEL: preserve(), REDIS_URL: preserve(), SUPABASE_SECRET_KEY: preserve(), SUPABASE_URL: preserve() },
  });
  const worker = service("worker", {
    source: kalshiBot,
    build: { buildCommand: "python -m pip install -U pip && python -m pip install -e packages/core -e services/worker -e services/models", buildEnvironment: "V3", builder: "NIXPACKS", watchPatterns: ["services/worker/**", "services/models/**", "packages/core/**", "pyproject.toml"] },
    start: "python -m worker.main",
    replicas: { "sfo": 1 },
    env: { KALSHI_API_KEY_ID: preserve(), KALSHI_BASE_URL: preserve(), KALSHI_LIVE_ENABLED: preserve(), KALSHI_PRIVATE_KEY: preserve(), KALSHI_USE_DEMO: preserve(), LOG_LEVEL: preserve(), REDIS_URL: preserve(), SUPABASE_SECRET_KEY: preserve(), SUPABASE_URL: preserve(), TICKER_DISCOVERY_LIMIT: preserve(), TICKER_DISCOVERY_MAX_PAGES: preserve(), TICKER_DISCOVERY_MIN_VOLUME: preserve() },
  });
  const macroDaily = service("macro-daily", {
    source: kalshiBot,
    build: { buildCommand: "python -m pip install -U pip && python -m pip install -e packages/core -e services/models -e services/worker", buildEnvironment: "V3", builder: "NIXPACKS", watchPatterns: ["scripts/jobs/**", "services/models/**", "services/worker/**", "packages/core/**", "pyproject.toml"] },
    start: "python scripts/jobs/macro_daily.py",
    deploy: { cronSchedule: "30 12 * * 1-5", restartPolicyMaxRetries: 1 },
    replicas: { "sfo": 1 },
    env: { FRED_API_KEY: preserve(), KALSHI_API_KEY_ID: preserve(), KALSHI_LIVE_ENABLED: preserve(), KALSHI_PRIVATE_KEY: preserve(), KALSHI_USE_DEMO: preserve(), REDIS_URL: preserve(), SUPABASE_SECRET_KEY: preserve(), SUPABASE_URL: preserve() },
  });
  const weatherNowcast = service("weather-nowcast", {
    source: kalshiBot,
    build: { buildCommand: "python -m pip install -U pip && python -m pip install -e packages/core -e services/worker -e services/weather_nowcast", buildEnvironment: "V3", builder: "RAILPACK" },
    start: "python -m weather_nowcast.main",
    replicas: { "sfo": 1 },
    env: { SUPABASE_SECRET_KEY: preserve(), SUPABASE_URL: preserve() },
  });
  const api = service("api", {
    source: kalshiBot,
    build: { buildCommand: "python -m pip install -U pip && python -m pip install -e packages/core -e apps/api", buildEnvironment: "V3", builder: "NIXPACKS", watchPatterns: ["apps/api/**", "packages/core/**", "pyproject.toml"] },
    start: "uvicorn api.main:app --host 0.0.0.0 --port $PORT",
    deploy: { restartPolicyMaxRetries: 3 },
    healthcheck: "/health",
    healthcheckTimeout: 30,
    replicas: { "sfo": 1 },
    env: { CORS_ALLOWED_ORIGINS: preserve(), JWT_SECRET: preserve(), OPERATOR_PASSWORD: preserve(), REDIS_URL: preserve(), SUPABASE_SECRET_KEY: preserve(), SUPABASE_URL: preserve() },
  });

  return project("adaptable-peace", {
    variables: { managed: true },
    resources: [weatherDaily, weatherForecasts, worker, macroDaily, weatherNowcast, api, Redis],
  });
});
