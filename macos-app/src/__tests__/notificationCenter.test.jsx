import React from 'react'
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { useNotificationStore, normalizeNotification } from '../renderer/src/store/notificationStore'
import { useToastStore } from '../renderer/src/hooks/useToast'
import NotificationBell from '../renderer/src/components/Notifications/NotificationBell'
import NotificationDropdown from '../renderer/src/components/Notifications/NotificationDropdown'

describe('Notification Center & Store Invariants', () => {
  beforeEach(() => {
    localStorage.clear()
    useNotificationStore.getState().clearAll()
    useNotificationStore.getState().setDropdownOpen(false)
    useToastStore.getState().clearAll()
  })

  it('normalizes incoming alert payloads correctly', () => {
    const rawAlert = {
      alert_id: 'test-gamma-1',
      symbol: 'NSE:NIFTY',
      strike: 24500,
      option_type: 'CE',
      alert_type: 'GAMMA_BLAST',
      stage: 'IGNITED',
      direction: 'BULLISH',
      underlying_spot: 24580,
      option_premium: 142.5,
      stop_loss: 110,
      target_level: 210,
      confidence: 88,
      headline: 'NIFTY 24500 CE Gamma Blast',
      summary: 'Call gamma squeeze ignited',
      environment: 'LIVE',
    }

    const item = normalizeNotification(rawAlert)
    expect(item.id).toBe('test-gamma-1')
    expect(item.symbol).toBe('NIFTY')
    expect(item.strike).toBe(24500)
    expect(item.option_type).toBe('CE')
    expect(item.direction).toBe('BULLISH')
    expect(item.stage).toBe('IGNITED')
    expect(item.spot).toBe(24580)
    expect(item.premium).toBe(142.5)
    expect(item.sl).toBe(110)
    expect(item.t1).toBe(210)
    expect(item.confidence).toBe(88)
    expect(item.read).toBe(false)
  })

  it('rejects payloads with missing, empty, or UNKNOWN symbol', () => {
    expect(normalizeNotification(null)).toBeNull()
    expect(normalizeNotification({})).toBeNull()
    expect(normalizeNotification({ symbol: 'UNKNOWN' })).toBeNull()
    expect(normalizeNotification({ symbol: '' })).toBeNull()
    expect(normalizeNotification({ symbol: '—' })).toBeNull()
    expect(normalizeNotification({ alert: { symbol: 'UNKNOWN' } })).toBeNull()
  })

  it('defensively unwraps nested .alert or .data payloads', () => {
    const wrappedEvent = {
      type: 'alert_created',
      event_type: 'ALERT_CREATED',
      alert: {
        alert_id: 'aa-wrapped-infy-1',
        symbol: 'NSE:INFY',
        direction: 'BULLISH',
        alert_type: 'ORB_BREAKOUT',
        stage: 'IGNITED',
        ltp: 1890,
      },
    }
    const item = normalizeNotification(wrappedEvent)
    expect(item).not.toBeNull()
    expect(item.id).toBe('aa-wrapped-infy-1')
    expect(item.symbol).toBe('INFY')
    expect(item.direction).toBe('BULLISH')
    expect(item.alert_type).toBe('ORB_BREAKOUT')
  })

  it('does not add notification when symbol is UNKNOWN or invalid', () => {
    const store = useNotificationStore.getState()
    store.addNotification({ symbol: 'UNKNOWN', alert_id: 'bad-1' })
    store.addNotification({ id: 'bad-2' })
    expect(useNotificationStore.getState().notifications.length).toBe(0)
  })

  it('adds notification and increments unread count', () => {
    const store = useNotificationStore.getState()
    expect(store.unreadCount).toBe(0)
    expect(store.notifications.length).toBe(0)

    store.addNotification({
      id: 'alert-1',
      symbol: 'RELIANCE',
      direction: 'BEARISH',
      alert_type: 'SMC_SWEEP',
      stage: 'ACTIVE',
      summary: 'Bearish liquidity sweep',
      ltp: 2840,
    })

    const after = useNotificationStore.getState()
    expect(after.notifications.length).toBe(1)
    expect(after.unreadCount).toBe(1)
    expect(after.notifications[0].symbol).toBe('RELIANCE')
    expect(after.notifications[0].read).toBe(false)
  })

  it('marks single notification as read and all as read', () => {
    const store = useNotificationStore.getState()
    store.addNotification({ id: 'a1', symbol: 'NIFTY' })
    store.addNotification({ id: 'a2', symbol: 'BANKNIFTY' })

    expect(useNotificationStore.getState().unreadCount).toBe(2)

    store.markAsRead('a1')
    expect(useNotificationStore.getState().unreadCount).toBe(1)
    expect(useNotificationStore.getState().notifications.find((n) => n.id === 'a1').read).toBe(true)

    store.markAllAsRead()
    expect(useNotificationStore.getState().unreadCount).toBe(0)
    expect(useNotificationStore.getState().notifications.every((n) => n.read)).toBe(true)
  })

  it('removes a notification and clears all', () => {
    const store = useNotificationStore.getState()
    store.addNotification({ id: 'a1', symbol: 'NIFTY' })
    store.addNotification({ id: 'a2', symbol: 'BANKNIFTY' })

    store.removeNotification('a1')
    expect(useNotificationStore.getState().notifications.length).toBe(1)
    expect(useNotificationStore.getState().notifications[0].id).toBe('a2')

    store.clearAll()
    expect(useNotificationStore.getState().notifications.length).toBe(0)
    expect(useNotificationStore.getState().unreadCount).toBe(0)
  })
})

describe('Toast Graceful Eviction Queue', () => {
  beforeEach(() => {
    useToastStore.getState().clearAll()
  })

  it('gracefully evicts the oldest toast when queue limit is reached', () => {
    const store = useToastStore.getState()

    // Add 3 toasts
    store.addToast({ title: 'Alert 1' })
    store.addToast({ title: 'Alert 2' })
    store.addToast({ title: 'Alert 3' })

    let state = useToastStore.getState()
    expect(state.toasts.length).toBe(3)
    expect(state.toasts.every((t) => !t.exiting)).toBe(true)

    // Add 4th toast -> oldest toast should be marked exiting: true
    store.addToast({ title: 'Alert 4' })
    state = useToastStore.getState()

    // Oldest toast (Alert 1) should now have exiting: true
    const alert1 = state.toasts.find((t) => t.title === 'Alert 1')
    expect(alert1.exiting).toBe(true)

    // The new toast is present and active
    const alert4 = state.toasts.find((t) => t.title === 'Alert 4')
    expect(alert4.exiting).toBe(false)
  })
})

describe('Notification UI Components', () => {
  beforeEach(() => {
    localStorage.clear()
    useNotificationStore.getState().clearAll()
    useNotificationStore.getState().setDropdownOpen(false)
  })

  it('renders NotificationBell with unread badge when unread > 0', () => {
    useNotificationStore.getState().addNotification({
      id: 'ui-test-1',
      symbol: 'TCS',
      direction: 'BULLISH',
    })

    render(<NotificationBell />)
    expect(screen.getByText('🔔')).toBeInTheDocument()
    expect(screen.getByText('1')).toBeInTheDocument()
  })

  it('toggles NotificationDropdown and triggers 1-Click trade', () => {
    const handleTrade = vi.fn()
    useNotificationStore.getState().addNotification({
      id: 'trade-test-1',
      symbol: 'INFY',
      contract_symbol: 'INFY',
      direction: 'BULLISH',
      entry: 1850,
      sl: 1820,
      t1: 1910,
    })

    render(
      <NotificationDropdown
        isOpen={true}
        onClose={vi.fn()}
        onOpenOrderTicket={handleTrade}
      />
    )

    expect(screen.getByText('INFY')).toBeInTheDocument()
    expect(screen.getByText('⚡ Trade')).toBeInTheDocument()

    fireEvent.click(screen.getByText('⚡ Trade'))
    expect(handleTrade).toHaveBeenCalledTimes(1)
    expect(handleTrade).toHaveBeenCalledWith(
      expect.objectContaining({
        symbol: 'INFY',
        price: 1850,
        stopLoss: 1820,
        target: 1910,
      })
    )
  })

  it('correctly renders and formats spot, premium, ltp, sl, and t1 without fmt reference errors', () => {
    useNotificationStore.getState().addNotification({
      id: 'full-levels-test',
      symbol: 'BANKNIFTY',
      contract_symbol: 'BANKNIFTY 55000 CE',
      direction: 'BULLISH',
      spot: 54950,
      premium: 320.5,
      ltp: 325.0,
      sl: 280,
      t1: 410,
      confidence: 88,
    })

    render(
      <NotificationDropdown
        isOpen={true}
        onClose={vi.fn()}
        onOpenOrderTicket={vi.fn()}
      />
    )

    expect(screen.getByText(/Spot/i)).toBeInTheDocument()
    expect(screen.getByText(/Prem/i)).toBeInTheDocument()
    expect(screen.getByText(/SL ₹/i)).toBeInTheDocument()
    expect(screen.getByText(/T1 ₹/i)).toBeInTheDocument()
    expect(screen.getByText('88%')).toBeInTheDocument()
  })

  it('aligns Bell Active count and badges with isAlertActive (includes STALK/TRAILING_UPDATE, excludes archived)', () => {
    const store = useNotificationStore.getState()
    const todayIso = new Date().toISOString()
    store.syncRecentAlerts([
      {
        alert_id: 'aa-index-positional-spread-sensex-20261208',
        symbol: 'SENSEX',
        stage: 'STALK',
        is_active: true,
        is_archived: false,
        created_at: todayIso,
      },
      {
        alert_id: 'aa-smt-sweep-midcpnifty-pe-20261208',
        symbol: 'MIDCPNIFTY',
        stage: 'TRAILING_UPDATE',
        is_active: true,
        is_archived: false,
        created_at: todayIso,
      },
      {
        alert_id: 'aa-archived-early-warning-tcs-20261208',
        symbol: 'TCS',
        stage: 'EARLY_WARNING',
        is_active: false,
        is_archived: true,
        created_at: todayIso,
      },
      {
        alert_id: 'aa-closed-runner-infy-20261208',
        symbol: 'INFY',
        stage: 'RUNNER_EXIT',
        is_active: false,
        is_archived: true,
        created_at: todayIso,
      },
    ])

    render(
      <NotificationDropdown
        isOpen={true}
        onClose={vi.fn()}
        onOpenOrderTicket={vi.fn()}
      />
    )

    expect(screen.getByText(/Active \(2\)/)).toBeInTheDocument()
    expect(screen.getByText('🏁 RUNNER EXIT')).toBeInTheDocument()
    expect(screen.getByText('👀 STALKING')).toBeInTheDocument()
    expect(screen.queryByText('🟢 ACTIVE')).not.toBeInTheDocument()
  })

  it('clears stale Bell notifications when backend fetchAlerts returns empty array', async () => {
    const store = useNotificationStore.getState()
    store.addNotification({
      id: 'stale-1',
      symbol: 'RELIANCE',
      stage: 'IGNITED',
      created_at: '2026-12-08 09:00:00 IST',
      _receivedAtMs: Date.now() - 120_000,
    })
    expect(useNotificationStore.getState().notifications.length).toBe(1)

    const mockCall = vi.fn().mockResolvedValue({
      status: 'ok',
      data: [],
      counts: { active: 0, archived: 0, today: 0, today_closed: 0, total: 0 },
    })
    await store.fetchAlerts(mockCall, false)

    expect(useNotificationStore.getState().notifications.length).toBe(0)
    expect(useNotificationStore.getState().serverCounts?.total).toBe(0)
  })

  it('preserves full AutoAlert fields through normalizeNotification for AlertsView parity', () => {
    const item = normalizeNotification({
      alert_id: 'aa-gamma-nifty-20261208',
      symbol: 'NIFTY',
      stage: 'TRAILING_UPDATE',
      environment: 'LIVE',
      is_live: true,
      should_trail: true,
      trailing_stop: 215.5,
      telegram_dispatched: true,
      r_multiple: 1.8,
      pnl_pct: 42.5,
    })

    expect(item.environment).toBe('LIVE')
    expect(item.is_live).toBe(true)
    expect(item.should_trail).toBe(true)
    expect(item.trailing_stop).toBe(215.5)
    expect(item.telegram_dispatched).toBe(true)
    expect(item.r_multiple).toBe(1.8)
    expect(item.pnl_pct).toBe(42.5)
  })
})
