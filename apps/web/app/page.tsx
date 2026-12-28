import { LocalTime } from '@/components/LocalTime'
import { OrdersTable, type OrderView } from '@/components/OrdersTable'
import { ProfitChart } from '@/components/ProfitChart'
import { fetchAllRows } from '@/lib/fetchAllRows'
import { formatAge, formatCurrency, formatName, formatPercent, formatProfit, profitClass } from '@/lib/format'
import { computeProfit, type LedgerRow } from '@/lib/profit'
import { supabase } from '@/lib/supabase'

export const dynamic = 'force-dynamic'

const MAX_LEDGER_ROWS = 50000
const WORKER_STALE_MS = 3 * 60 * 1000

const MODEL_LABELS: Record<string, string> = {
  weather_bracket_model: 'Weather',
  macro_threshold_model: 'Economic data',
}

type Config = { name: string; version: number }

type AccountRow = { id: string; strategy_configs: Config | null }

type ModelRow = {
  name: string
  trained_at: string
  train_metrics_json: {
    accuracy?: number
    log_loss?: number
    training_rows?: number
    synthetic_placeholder?: boolean
  } | null
}

type OrderRow = {
  id: string
  ticker: string
  side: string | null
  price: number | string | null
  qty: number | null
  status: string
  created_at: string
  metadata_json: { blocked_by?: string | null } | null
  market_catalog: { title: string } | null
  signals: { is_exit: boolean | null } | null
  strategy_runs: { strategy_configs: Config | null } | null
  fills: { fill_price: number | string; fill_qty: number }[]
}

function ordersQuery() {
  return supabase
    .from('orders')
    .select(`
      id, ticker, side, price, qty, status, created_at, metadata_json,
      market_catalog ( title ),
      signals ( is_exit:signal_payload->is_closing_order ),
      strategy_runs ( strategy_configs ( name, version ) ),
      fills ( fill_price, fill_qty )
    `)
    .order('created_at', { ascending: false })
    .limit(100)
}

function toOrderView(order: OrderRow): OrderView {
  const filledQty = order.fills.reduce((total, fill) => total + fill.fill_qty, 0)
  const filledCost = order.fills.reduce(
    (total, fill) => total + fill.fill_qty * Number(fill.fill_price),
    0,
  )
  const orderPrice = order.price === null ? null : Number(order.price)
  return {
    id: order.id,
    createdAt: order.created_at,
    ticker: order.ticker,
    title: order.market_catalog?.title ?? null,
    strategy: order.strategy_runs?.strategy_configs?.name ?? null,
    side: order.side,
    isExit: order.signals?.is_exit === true,
    price: filledQty > 0 ? filledCost / filledQty : orderPrice,
    qty: order.qty ?? 0,
    filledQty,
    status: order.status,
    blockedBy: order.status === 'rejected' ? order.metadata_json?.blocked_by ?? null : null,
  }
}

function latestModel(name: string) {
  return supabase
    .from('model_registry')
    .select('name,trained_at,train_metrics_json')
    .eq('name', name)
    .order('trained_at', { ascending: false })
    .limit(1)
}

export default async function DashboardPage() {
  const [ledger, accounts, weather, macro, placed, blocked, heartbeat] = await Promise.all([
    fetchAllRows<LedgerRow>(
      (from, to) =>
        supabase
          .from('paper_ledger_entries')
          .select('account_id,ticker,side,entry_type,amount,metadata_json,created_at')
          .in('entry_type', ['fill_debit', 'fill_fee', 'realized_credit', 'adjustment'])
          .order('created_at')
          .order('id')
          .range(from, to),
      1000,
      MAX_LEDGER_ROWS,
    ),
    supabase.from('paper_accounts').select('id,strategy_configs(name,version)'),
    latestModel('weather_bracket_model'),
    latestModel('macro_threshold_model'),
    ordersQuery().neq('status', 'rejected'),
    ordersQuery().eq('status', 'rejected'),
    supabase
      .from('system_events')
      .select('created_at')
      .eq('event_type', 'worker_heartbeat')
      .order('created_at', { ascending: false })
      .limit(1),
  ])

  const error = [ledger, accounts, weather, macro, placed, blocked, heartbeat].find(
    (response) => response.error,
  )?.error
  if (error) {
    return (
      <>
        <h1>Kalshi Bot</h1>
        <p className="card notice">Could not load data from Supabase: {error.message}</p>
      </>
    )
  }

  const now = Date.now()
  const { accounts: profits, points } = computeProfit(ledger.data)
  const strategies = ((accounts.data ?? []) as unknown as AccountRow[])
    .map((account) => ({
      id: account.id,
      config: account.strategy_configs,
      ...(profits.get(account.id) ?? { profit: 0, fees: 0, closed: 0, wins: 0, openCost: 0 }),
    }))
    .sort((a, b) => b.profit - a.profit)
  const totals = [...profits.values()].reduce(
    (sum, row) => ({
      profit: sum.profit + row.profit,
      fees: sum.fees + row.fees,
      closed: sum.closed + row.closed,
      wins: sum.wins + row.wins,
      openCost: sum.openCost + row.openCost,
    }),
    { profit: 0, fees: 0, closed: 0, wins: 0, openCost: 0 },
  )
  const models = [...(weather.data ?? []), ...(macro.data ?? [])] as ModelRow[]
  const lastSeen = heartbeat.data?.[0]?.created_at ?? null
  const workerRunning = lastSeen !== null && now - new Date(lastSeen).getTime() < WORKER_STALE_MS

  return (
    <>
      <header>
        <h1>Kalshi Bot</h1>
        <span className={workerRunning ? 'worker workerOn' : 'worker'}>
          {workerRunning
            ? 'Running'
            : lastSeen
              ? `Offline, last seen ${formatAge(lastSeen)}`
              : 'Not started yet'}
        </span>
      </header>

      <section className="card" aria-labelledby="performance">
        <h2 id="performance">Performance</h2>
        <div className="headline">
          <div>
            <div className={`hero ${profitClass(totals.profit)}`}>{formatProfit(totals.profit)}</div>
            <p>Paper profit after fees, from closed trades</p>
          </div>
          <dl>
            <div>
              <dt>Closed trades</dt>
              <dd>{totals.closed}</dd>
            </div>
            <div>
              <dt>Win rate</dt>
              <dd>{totals.closed ? formatPercent(totals.wins / totals.closed) : '–'}</dd>
            </div>
            <div>
              <dt>Fees paid</dt>
              <dd>{formatCurrency(totals.fees)}</dd>
            </div>
            <div>
              <dt>In open trades</dt>
              <dd>{formatCurrency(totals.openCost)}</dd>
            </div>
          </dl>
        </div>
        {ledger.data.length >= MAX_LEDGER_ROWS && (
          <p className="notice">
            Only the oldest {MAX_LEDGER_ROWS.toLocaleString('en-US')} ledger entries are counted, so
            recent trades are missing from these numbers.
          </p>
        )}
        {points.length === 0 ? (
          <p className="empty">No trades have closed yet. The profit chart starts with the first one.</p>
        ) : (
          <ProfitChart now={now} points={points} />
        )}

        {strategies.length > 0 && (
          <div className="tableWrap">
            <table>
              <thead>
                <tr>
                  <th>Strategy</th>
                  <th className="number">Profit</th>
                  <th className="number">Closed trades</th>
                  <th className="number">Win rate</th>
                  <th className="number">In open trades</th>
                </tr>
              </thead>
              <tbody>
                {strategies.map((row) => (
                  <tr key={row.id}>
                    <td>
                      {formatName(row.config?.name)}{' '}
                      {row.config && <span className="muted">v{row.config.version}</span>}
                    </td>
                    <td className={`number ${profitClass(row.profit)}`}>{formatProfit(row.profit)}</td>
                    <td className="number">{row.closed}</td>
                    <td className="number">
                      {row.closed ? formatPercent(row.wins / row.closed) : '–'}
                    </td>
                    <td className="number">{formatCurrency(row.openCost)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section className="card" aria-labelledby="models">
        <h2 id="models">Prediction models</h2>
        {models.length === 0 ? (
          <p className="empty">No model has been trained yet.</p>
        ) : (
          <div className="tableWrap">
            <table>
              <thead>
                <tr>
                  <th>Model</th>
                  <th className="number">Test accuracy</th>
                  <th className="number">Log loss (lower is better)</th>
                  <th className="number">Training examples</th>
                  <th>Last trained</th>
                </tr>
              </thead>
              <tbody>
                {models.map((model) => {
                  const metrics = model.train_metrics_json
                  return (
                    <tr key={model.name}>
                      <td>
                        {MODEL_LABELS[model.name] ?? formatName(model.name)}
                        {metrics?.synthetic_placeholder !== false && (
                          <small className="loss">Trained on made-up data</small>
                        )}
                      </td>
                      <td className="number">
                        {metrics?.accuracy === undefined ? '–' : formatPercent(metrics.accuracy)}
                      </td>
                      <td className="number">{metrics?.log_loss?.toFixed(3) ?? '–'}</td>
                      <td className="number">
                        {metrics?.training_rows?.toLocaleString('en-US') ?? '–'}
                      </td>
                      <td className="nowrap">
                        <LocalTime value={model.trained_at} />
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section className="card" aria-labelledby="orders">
        <h2 id="orders">Orders</h2>
        <OrdersTable
          blocked={((blocked.data ?? []) as unknown as OrderRow[]).map(toOrderView)}
          placed={((placed.data ?? []) as unknown as OrderRow[]).map(toOrderView)}
        />
      </section>
    </>
  )
}
