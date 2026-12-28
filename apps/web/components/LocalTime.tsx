'use client'

import { useEffect, useState } from 'react'

function format(value: string, timeZone?: string) {
  return new Intl.DateTimeFormat('en-US', {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
    timeZone,
  }).format(new Date(value))
}

/** The server only knows UTC, so switch to the viewer's time zone in the browser. */
export function LocalTime({ value }: { value: string }) {
  const [text, setText] = useState(() => `${format(value, 'UTC')} UTC`)
  useEffect(() => setText(format(value)), [value])
  return <time dateTime={value}>{text}</time>
}
