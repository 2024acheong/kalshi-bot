export type LedgerRow = {
  account_id: string
  ticker: string | null
  side: string | null
  entry_type: string
  amount: number | string
  metadata_json: { fill_qty?: number; qty?: number; reason?: string } | null
  created_at: string
}

export type ProfitPoint = { time: number; total: number }

export type AccountProfit = {
  profit: number
  fees: number
  closed: number
  wins: number
  openCost: number
}

type Holding = { qty: number; cost: number }
type Market = { yes: Holding; no: Holding }

function emptyProfit(): AccountProfit {
  return { profit: 0, fees: 0, closed: 0, wins: 0, openCost: 0 }
}

/** Removes contracts at their average cost (fees included) and returns that cost. */
function takeCost(holding: Holding, qty: number) {
  const taken = Math.min(qty, holding.qty)
  if (taken <= 0) {
    return 0
  }
  const cost = (holding.cost * taken) / holding.qty
  holding.qty -= taken
  holding.cost -= cost
  return cost
}

/**
 * Works out profit after fees from paper ledger rows, oldest first.
 *
 * Profit counts only once contracts are closed or settled. Contracts still held
 * are reported as openCost, so buying something does not look like a loss.
 */
export function computeProfit(rows: LedgerRow[]) {
  const accounts = new Map<string, AccountProfit>()
  const markets = new Map<string, Map<string, Market>>()
  const events: { accountId: string; time: number; profit: number }[] = []

  for (const row of rows) {
    if (row.entry_type === 'adjustment') {
      // The account was reset to its starting cash, so earlier trades no longer count.
      accounts.delete(row.account_id)
      markets.delete(row.account_id)
      for (let i = events.length - 1; i >= 0; i -= 1) {
        if (events[i].accountId === row.account_id) {
          events.splice(i, 1)
        }
      }
      continue
    }
    if (!row.ticker) {
      continue
    }

    const account = accounts.get(row.account_id) ?? emptyProfit()
    accounts.set(row.account_id, account)
    const held = markets.get(row.account_id) ?? new Map<string, Market>()
    markets.set(row.account_id, held)
    const market = held.get(row.ticker) ?? {
      yes: { qty: 0, cost: 0 },
      no: { qty: 0, cost: 0 },
    }
    held.set(row.ticker, market)

    const amount = Number(row.amount)
    if (row.entry_type === 'fill_debit' || row.entry_type === 'fill_fee') {
      const holding = row.side === 'yes' ? market.yes : market.no
      holding.cost -= amount
      if (row.entry_type === 'fill_debit') {
        holding.qty += Number(row.metadata_json?.fill_qty ?? 0)
      } else {
        account.fees -= amount
      }
      continue
    }

    // realized_credit: a yes/no pair turned back into $1 each, or the market settled.
    let cost: number
    if (row.metadata_json?.reason === 'market_settlement') {
      cost = market.yes.cost + market.no.cost
      held.delete(row.ticker)
    } else {
      const qty = Number(row.metadata_json?.qty ?? 0)
      cost = takeCost(market.yes, qty) + takeCost(market.no, qty)
    }
    const profit = amount - cost
    account.profit += profit
    account.closed += 1
    account.wins += profit > 0 ? 1 : 0
    events.push({ accountId: row.account_id, time: new Date(row.created_at).getTime(), profit })
  }

  for (const [accountId, held] of markets) {
    const account = accounts.get(accountId)
    for (const market of held.values()) {
      if (account) {
        account.openCost += market.yes.cost + market.no.cost
      }
    }
  }

  let total = 0
  const points: ProfitPoint[] = events.map((event) => {
    total += event.profit
    return { time: event.time, total }
  })
  return { accounts, points }
}
