'use client'

import { useEffect, useMemo, useRef, useState, type PointerEvent } from 'react'
import { formatCurrency, formatProfit } from '@/lib/format'
import type { ProfitPoint } from '@/lib/profit'

const DAY = 24 * 60 * 60 * 1000
const RANGES = [
  { label: '1 week', days: 7 },
  { label: '1 month', days: 30 },
  { label: 'All', days: null },
]
const HEIGHT = 240
const MARGIN = { top: 12, right: 12, bottom: 28, left: 64 }

function niceTicks(min: number, max: number) {
  const rough = Math.max(max - min, 0.04) / 4
  const power = 10 ** Math.floor(Math.log10(rough))
  const step = ([1, 2, 5, 10].find((multiple) => multiple * power >= rough) ?? 10) * power
  const first = Math.floor(min / step)
  const last = Math.max(Math.ceil(max / step), first + 1)
  return Array.from({ length: last - first + 1 }, (_, index) => (first + index) * step)
}

function formatTime(time: number, withHour: boolean) {
  return new Intl.DateTimeFormat('en-US', {
    month: 'short',
    day: 'numeric',
    ...(withHour ? { hour: 'numeric', minute: '2-digit' } : {}),
  }).format(time)
}

/** Running profit after fees. `now` comes from the server so both renders agree. */
export function ProfitChart({ points, now }: { points: ProfitPoint[]; now: number }) {
  const [days, setDays] = useState<number | null>(30)
  const [width, setWidth] = useState(0)
  const [hovered, setHovered] = useState<number | null>(null)
  const frame = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!frame.current) {
      return
    }
    const observer = new ResizeObserver(([entry]) => setWidth(entry.contentRect.width))
    observer.observe(frame.current)
    return () => observer.disconnect()
  }, [])

  const chart = useMemo(() => {
    const firstTime = points[0]?.time ?? now
    const start = days === null ? firstTime - (now - firstTime) * 0.02 - 1 : now - days * DAY
    const before = points.filter((point) => point.time < start).at(-1)?.total ?? 0
    const visible = [
      { time: start, total: before },
      ...points.filter((point) => point.time >= start),
      { time: now, total: points.at(-1)?.total ?? 0 },
    ]
    const totals = visible.map((point) => point.total)
    const ticks = niceTicks(Math.min(0, ...totals), Math.max(0, ...totals))
    const x = (time: number) =>
      MARGIN.left + ((time - start) / (now - start)) * (width - MARGIN.left - MARGIN.right)
    const y = (total: number) =>
      MARGIN.top +
      ((ticks[ticks.length - 1] - total) / (ticks[ticks.length - 1] - ticks[0])) *
        (HEIGHT - MARGIN.top - MARGIN.bottom)
    const line = visible
      .map((point, index) =>
        index === 0
          ? `M${x(point.time)},${y(point.total)}`
          : `H${x(point.time)}V${y(point.total)}`,
      )
      .join('')
    return { start, visible, ticks, x, y, line }
  }, [days, now, points, width])

  function hover(event: PointerEvent<SVGSVGElement>) {
    const left = event.currentTarget.getBoundingClientRect().left
    const share = (event.clientX - left - MARGIN.left) / (width - MARGIN.left - MARGIN.right)
    const time = chart.start + Math.min(Math.max(share, 0), 1) * (now - chart.start)
    // The first visible point is always at or before the cursor.
    setHovered(chart.visible.filter((point) => point.time <= time).length - 1)
  }

  const active = hovered === null ? null : chart.visible[hovered]
  const baseline = chart.y(0)

  return (
    <div>
      <div className="segments" role="group" aria-label="Chart range">
        {RANGES.map((range) => (
          <button
            aria-pressed={range.days === days}
            key={range.label}
            onClick={() => {
              setDays(range.days)
              setHovered(null)
            }}
            type="button"
          >
            {range.label}
          </button>
        ))}
      </div>
      <div className="chart" ref={frame} style={{ height: HEIGHT }}>
        {width > 0 && (
          <svg
            aria-label={`Running profit after fees, now ${formatProfit(points.at(-1)?.total ?? 0)}`}
            height={HEIGHT}
            onPointerDown={hover}
            onPointerLeave={() => setHovered(null)}
            onPointerMove={hover}
            role="img"
            width={width}
          >
            {chart.ticks.map((tick) => (
              <g key={tick}>
                <line
                  className={Math.abs(tick) < 1e-9 ? 'chartZero' : 'chartGrid'}
                  x1={MARGIN.left}
                  x2={width - MARGIN.right}
                  y1={chart.y(tick)}
                  y2={chart.y(tick)}
                />
                <text dy="0.32em" textAnchor="end" x={MARGIN.left - 10} y={chart.y(tick)}>
                  {formatCurrency(tick)}
                </text>
              </g>
            ))}
            {[0, 0.5, 1].map((share, index) => {
              const time = chart.start + share * (now - chart.start)
              return (
                <text
                  key={share}
                  textAnchor={['start', 'middle', 'end'][index] as 'start' | 'middle' | 'end'}
                  x={chart.x(time)}
                  y={HEIGHT - 6}
                >
                  {formatTime(time, now - chart.start < 3 * DAY)}
                </text>
              )
            })}
            <path
              className="chartArea"
              d={`${chart.line}V${baseline}H${chart.x(chart.start)}Z`}
            />
            <path className="chartLine" d={chart.line} />
            {active && (
              <>
                <line
                  className="chartCrosshair"
                  x1={chart.x(active.time)}
                  x2={chart.x(active.time)}
                  y1={MARGIN.top}
                  y2={HEIGHT - MARGIN.bottom}
                />
                <circle
                  className="chartDot"
                  cx={chart.x(active.time)}
                  cy={chart.y(active.total)}
                  r={5}
                />
              </>
            )}
          </svg>
        )}
        {active && (
          <div
            className="tooltip"
            style={{ left: Math.min(Math.max(chart.x(active.time), 80), width - 80) }}
          >
            <strong>{formatProfit(active.total)}</strong>
            <span>{formatTime(active.time, true)}</span>
          </div>
        )}
      </div>
    </div>
  )
}
