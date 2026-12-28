const currency = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })

export function formatCurrency(value: number) {
  return currency.format(Math.abs(value) < 0.005 ? 0 : value)
}

/** Currency with an explicit plus sign, for profit and loss. */
export function formatProfit(value: number) {
  return value >= 0.005 ? `+${formatCurrency(value)}` : formatCurrency(value)
}

export function profitClass(value: number) {
  if (Math.abs(value) < 0.005) {
    return ''
  }
  return value > 0 ? 'gain' : 'loss'
}

export function formatPercent(value: number) {
  return new Intl.NumberFormat('en-US', { style: 'percent', maximumFractionDigits: 1 }).format(value)
}

export function formatCents(price: number) {
  return `${Number((price * 100).toFixed(1))}¢`
}

export function formatAge(value: string) {
  const minutes = Math.max(0, Math.round((Date.now() - new Date(value).getTime()) / 60000))
  if (minutes < 1) {
    return 'just now'
  }
  if (minutes < 60) {
    return `${minutes} min ago`
  }
  const hours = Math.round(minutes / 60)
  return hours < 48 ? `${hours} hr ago` : `${Math.round(hours / 24)} days ago`
}

/** Turns names like "mean_reversion" into "Mean reversion". */
export function formatName(value: string | null | undefined) {
  if (!value) {
    return 'Unknown'
  }
  const words = value.replace(/_/g, ' ')
  return words.charAt(0).toUpperCase() + words.slice(1)
}
