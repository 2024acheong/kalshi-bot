'use client'

import { useState } from 'react'
import { LocalTime } from '@/components/LocalTime'
import { formatCents, formatName } from '@/lib/format'

export type OrderView = {
  id: string
  createdAt: string
  ticker: string
  title: string | null
  strategy: string | null
  side: string | null
  isExit: boolean
  price: number | null
  qty: number
  filledQty: number
  status: string
  blockedBy: string | null
}

const STATUS_LABELS: Record<string, string> = {
  proposed: 'Pending',
  approved: 'Pending',
  submitted: 'Waiting',
  partially_filled: 'Partly filled',
  filled: 'Filled',
  cancelled: 'Cancelled',
  rejected: 'Blocked',
}

export function OrdersTable({ placed, blocked }: { placed: OrderView[]; blocked: OrderView[] }) {
  const [showBlocked, setShowBlocked] = useState(false)
  const orders = showBlocked ? blocked : placed

  return (
    <>
      <div className="segments" role="group" aria-label="Which orders to show">
        <button aria-pressed={!showBlocked} onClick={() => setShowBlocked(false)} type="button">
          Placed
        </button>
        <button aria-pressed={showBlocked} onClick={() => setShowBlocked(true)} type="button">
          Blocked by risk checks
        </button>
      </div>
      {orders.length === 0 ? (
        <p className="empty">
          {showBlocked ? 'No orders have been blocked recently.' : 'No orders placed yet.'}
        </p>
      ) : (
        <div className="tableWrap">
          <table className="ordersTable">
            <thead>
              <tr>
                <th>Market</th>
                <th>Order</th>
                <th className="number">Price</th>
                <th className="number">Filled</th>
                <th>Status</th>
                <th>Time</th>
              </tr>
            </thead>
            <tbody>
              {orders.map((order) => (
                <tr key={order.id}>
                  <td className="market">
                    {order.title ?? order.ticker}
                    <small>
                      {order.title && order.title !== order.ticker ? `${order.ticker} · ` : ''}
                      {formatName(order.strategy)}
                    </small>
                  </td>
                  <td className="nowrap">
                    {order.isExit ? 'Exit with' : 'Buy'} {order.side?.toUpperCase() ?? '?'}
                  </td>
                  <td className="number">{order.price === null ? '–' : formatCents(order.price)}</td>
                  <td className="number nowrap">
                    {order.filledQty} of {order.qty}
                  </td>
                  <td>
                    <span className={`status status-${order.status}`}>
                      {STATUS_LABELS[order.status] ?? formatName(order.status)}
                    </span>
                    {order.blockedBy && <small>{formatName(order.blockedBy)}</small>}
                  </td>
                  <td className="nowrap">
                    <LocalTime value={order.createdAt} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  )
}
