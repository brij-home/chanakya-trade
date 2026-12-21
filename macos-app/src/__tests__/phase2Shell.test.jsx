import React from 'react'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import TopStatusStrip from '../renderer/src/components/Shell/TopStatusStrip'
import KillSwitchModal from '../renderer/src/components/Modals/KillSwitchModal'
import LiveTickerRibbon from '../renderer/src/components/Common/LiveTickerRibbon'
import { useWorkspaceStore, clampBottomDrawerHeight, clampRightDrawerWidth } from '../renderer/src/store/workspaceStore'
import { useChatStore } from '../renderer/src/store/chatStore'

describe('Phase 2 Design System, Shell & Kill-Switch Safety', () => {
  beforeEach(() => {
    useWorkspaceStore.getState().resetWorkspaceLayout()
    useChatStore.setState({
      appMode: 'PAPER',
      modeLoading: false,
      activeView: 'options',
      brokerStatuses: {
        fyers: { configured: true, authenticated: true, role: 'both', rtt_ms: 42, token_ttl_seconds: 3600 },
        flattrade: { configured: true, authenticated: true, role: 'standby', rtt_ms: 68 },
      },
    })
  })

  it('defaults to compact density, persists toggle to analyst, and clamps drawer dimensions', () => {
    expect(useWorkspaceStore.getState().density).toBe('compact')
    expect(document.documentElement.dataset.density).toBe('compact')

    useWorkspaceStore.getState().toggleDensity()
    expect(useWorkspaceStore.getState().density).toBe('analyst')
    expect(document.documentElement.dataset.density).toBe('analyst')

    expect(clampBottomDrawerHeight(50, 1080)).toBe(150)
    expect(clampBottomDrawerHeight(999, 720)).toBeLessThanOrEqual(480)
    expect(clampRightDrawerWidth(100, 1280)).toBe(260)
    expect(clampRightDrawerWidth(999, 1280)).toBeLessThanOrEqual(560)
  })

  it('renders TopStatusStrip with permanent accent bar, dual brokers, density toggle, and UNKNOWN_FREEZE lock', () => {
    const { rerender } = render(
      <TopStatusStrip
        appMode="PAPER"
        modeLoading={false}
        unknownFreezeCount={0}
        theme="dark"
        onToggleTheme={() => {}}
        onOpenCommandPalette={() => {}}
        onOpenOrderTicket={() => {}}
        onOpenBrokers={() => {}}
        onOpenOpsDrawer={() => {}}
        onOpenOpsDeck={() => {}}
      />
    )

    expect(screen.getByTestId('mode-accent-bar')).toBeInTheDocument()
    expect(screen.getByTestId('mode-status-badge')).toHaveTextContent('PAPER')
    expect(screen.getByTestId('broker-status-pill')).toHaveTextContent('FYR')
    expect(screen.getByTestId('broker-status-pill')).toHaveTextContent('FT')
    expect(screen.getByTestId('density-toggle-btn')).toHaveTextContent('CMP')

    fireEvent.click(screen.getByTestId('density-toggle-btn'))
    expect(screen.getByTestId('density-toggle-btn')).toHaveTextContent('ANL')

    rerender(
      <TopStatusStrip
        appMode="LIVE"
        modeLoading={false}
        unknownFreezeCount={2}
        theme="dark"
        onToggleTheme={() => {}}
        onOpenCommandPalette={() => {}}
        onOpenOrderTicket={() => {}}
        onOpenBrokers={() => {}}
        onOpenOpsDrawer={() => {}}
        onOpenOpsDeck={() => {}}
      />
    )
    expect(screen.getByTestId('mode-status-badge')).toHaveTextContent('FREEZE')
    expect(screen.getByTestId('mode-status-badge')).toHaveTextContent('(2)')
  })

  it('enforces typed FLATTEN confirmation in KillSwitchModal before POST /api/orders/flatten-all', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (url) => {
      const u = String(url)
      if (u.includes('/api/orders/summary')) return { ok: true, json: async () => ({ open: 1, pending: 0, unknown_freeze: 0 }) }
      if (u.includes('/api/portfolio')) return { ok: true, json: async () => ({ positions: [{ symbol: 'NIFTY', qty: 65 }] }) }
      if (u.includes('/api/fyers/killswitch')) return { ok: true, json: async () => ({ status: 'OK' }) }
      if (u.includes('/api/orders/flatten-all')) return { ok: true, json: async () => ({ status: 'PENDING_RECONCILIATION' }) }
      return { ok: false, json: async () => ({}) }
    })

    const onClose = vi.fn()
    render(<KillSwitchModal isOpen={true} onClose={onClose} />)

    const confirmBtn = screen.getByTestId('kill-switch-confirm-btn')
    expect(confirmBtn).toBeDisabled()

    const input = screen.getByPlaceholderText('FLATTEN')
    fireEvent.change(input, { target: { value: 'flatten' } })
    expect(confirmBtn).toBeDisabled()

    fireEvent.change(input, { target: { value: 'FLATTEN' } })
    expect(confirmBtn).not.toBeDisabled()

    fireEvent.click(confirmBtn)
    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        expect.stringContaining('/api/orders/flatten-all'),
        expect.objectContaining({ method: 'POST' })
      )
    })
    fetchSpy.mockRestore()
  })

  it('retains FINNIFTY in LiveTickerRibbon', () => {
    render(
      <LiveTickerRibbon
        tickers={[
          { symbol: 'NIFTY', display_name: 'NIFTY 50', category: 'INDEX', unit: '₹', ltp: 24500, change_pct: 0.25, direction: 'up' },
          { symbol: 'FINNIFTY', display_name: 'FIN NIFTY', category: 'INDEX', unit: '₹', ltp: 23800, change_pct: -0.15, direction: 'down' },
        ]}
        selectedSymbol="NIFTY"
        onSelectSymbol={() => {}}
      />
    )
    expect(screen.getByText('FIN NIFTY')).toBeInTheDocument()
  })
})
