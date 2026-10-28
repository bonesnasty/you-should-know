/**
 * You should know — desktop half.
 *
 * Renders the side agent's note as a strip in the composer's `top` area (the
 * banner seat above the input) and drives the three actions from the original
 * Claude Code mod: Learn more, Knew this already, Dismiss.
 *
 * Data comes from the package's own backend at /api/plugins/you-should-know/.
 * Everything degrades to "render nothing" when the backend is not mounted, so a
 * gateway without the plugin API never shows a broken strip.
 */

import { host, useValue, haptic } from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useEffect, useState } from 'react'

const POLL_MS = 3000
const RETRY_MS = 30000

const styles = {
  band: {
    display: 'flex',
    flexDirection: 'column',
    gap: '4px',
    margin: '0 0 4px',
    padding: '7px 10px',
    border: '1px solid var(--ui-stroke-secondary)',
    borderRadius: '9px',
    background: 'var(--ui-widget-surface-background)',
    color: 'var(--ui-text-secondary)',
    fontSize: '12px',
    lineHeight: '1.4'
  },
  row: { display: 'flex', alignItems: 'flex-start', gap: '6px' },
  mark: { color: 'var(--ui-accent)', flex: '0 0 auto', lineHeight: '1.3' },
  text: { flex: '1 1 auto', color: 'var(--ui-text-primary)' },
  actions: { display: 'flex', alignItems: 'center', gap: '10px', paddingLeft: '16px' },
  button: {
    appearance: 'none',
    border: 'none',
    background: 'transparent',
    padding: '0',
    font: 'inherit',
    fontSize: '11px',
    color: 'var(--ui-text-tertiary)',
    cursor: 'pointer'
  },
  detail: {
    paddingLeft: '16px',
    color: 'var(--ui-text-tertiary)',
    whiteSpace: 'pre-wrap'
  }
}

function NoteBand({ ctx }) {
  const sessionId = useValue(host.state.focusedSessionId)
  const [note, setNote] = useState(null)
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [offline, setOffline] = useState(false)

  useEffect(() => {
    let alive = true
    let timer = null
    let misses = 0

    const tick = async () => {
      try {
        const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''
        const payload = await ctx.rest(`/note${query}`)
        if (!alive) return
        misses = 0
        if (offline) setOffline(false)
        const next = payload && payload.note ? payload.note : null
        setNote(prev => {
          if (!next) return null
          if (prev && prev.id === next.id) return prev
          return next
        })
        if (!next) setOpen(false)
      } catch {
        if (!alive) return
        misses += 1
        if (misses === 1) setOffline(true)
      }
      if (!alive) return
      timer = setTimeout(tick, misses > 0 ? RETRY_MS : POLL_MS)
    }

    tick()
    return () => {
      alive = false
      if (timer) clearTimeout(timer)
    }
  }, [sessionId])

  if (!note || offline) return null

  const close = async reason => {
    setBusy(true)
    try {
      haptic('tap')
      await ctx.rest(`/note/${note.id}/dismiss`, { method: 'POST', body: { reason } })
    } catch {
      /* leave it on screen; the next poll will re-read the truth */
    } finally {
      setBusy(false)
      setNote(null)
      setOpen(false)
    }
  }

  return jsxs('div', {
    style: styles.band,
    role: 'status',
    'aria-live': 'polite',
    children: [
      jsxs('div', {
        style: styles.row,
        children: [
          jsx('span', { style: styles.mark, 'aria-hidden': true, children: '✦' }),
          jsx('span', { style: styles.text, children: note.note })
        ]
      }),
      open && note.detail ? jsx('div', { style: styles.detail, children: note.detail }) : null,
      jsxs('div', {
        style: styles.actions,
        children: [
          jsx('button', {
            type: 'button',
            style: styles.button,
            disabled: busy,
            onClick: () => setOpen(value => !value),
            children: open ? 'Hide detail' : 'Learn more'
          }),
          jsx('button', {
            type: 'button',
            style: styles.button,
            disabled: busy,
            onClick: () => close('known'),
            children: 'Knew this already'
          }),
          jsx('button', {
            type: 'button',
            style: styles.button,
            disabled: busy,
            onClick: () => close('dismissed'),
            children: 'Dismiss'
          })
        ]
      })
    ]
  })
}

export default {
  id: 'you-should-know',
  name: 'You should know',
  register(ctx) {
    ctx.register({
      id: 'note-band',
      area: 'composer.top',
      order: 20,
      render: () => jsx(NoteBand, { ctx })
    })
  }
}
