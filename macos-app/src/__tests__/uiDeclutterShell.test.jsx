import React from 'react'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import ActivityBar from '../renderer/src/components/Shell/ActivityBar'
import TopStatusStrip from '../renderer/src/components/Shell/TopStatusStrip'
import DetailDrawer from '../renderer/src/components/Shell/DetailDrawer'
import Dialog from '../renderer/src/components/Common/Dialog'
import { useOverlayStore, OVERLAY_BASE_Z, OVERLAY_Z_STEP, inspectInDrawer } from '../renderer/src/store/overlayStore'
import { useWorkspaceStore } from '../renderer/src/store/workspaceStore'
import { useChatStore } from '../renderer/src/store/chatStore'
import { useClientErrorStore } from '../renderer/src/store/clientErrorStore'
import { useNotificationStore } from '../renderer/src/store/notificationStore'

describe('UI De-Clutter, Single-Nav Authority & Unified Overlay Stack', () => {
  beforeEach(() => {
    useOverlayStore.getState().closeAll()
    useOverlayStore.getState().clearDetail()
    useClientErrorStore.getState().clearClientErrors()
    useWorkspaceStore.getState().resetWorkspaceLayout()
    useWorkspaceStore.getState().setDiscoveryPolicy('FNO_ONLY')
    useNotificationStore.setState({ selectedNotification: null })
    useChatStore.setState({
      appMode: 'PAPER',
      modeLoading: false,
      activeView: 'options',
      brokerStatuses: {
        fyers: { configured: true, authenticated: true, rtt_ms: 35, token_ttl_seconds: 3600 },
        flattrade: { configured: true, authenticated: false },
      },
    })
  })

  it('manages LIFO modal stack and deterministic z-index ordering in overlayStore', () => {
    const store = useOverlayStore.getState()
    store.openOverlay('command_palette')
    store.openOverlay('order_ticket', { symbol: 'NIFTY' })

    expect(useOverlayStore.getState().getOverlayZIndex('command_palette')).toBe(OVERLAY_BASE_Z)
    expect(useOverlayStore.getState().getOverlayZIndex('order_ticket')).toBe(OVERLAY_BASE_Z + OVERLAY_Z_STEP)
    expect(useOverlayStore.getState().isTopOverlay('order_ticket')).toBe(true)
    expect(useOverlayStore.getState().isTopOverlay('command_palette')).toBe(false)

    // Popping top leaves bottom intact
    const popped = useOverlayStore.getState().closeTop()
    expect(popped.type).toBe('order_ticket')
    expect(useOverlayStore.getState().isOverlayOpen('command_palette')).toBe(true)
    expect(useOverlayStore.getState().isOverlayOpen('order_ticket')).toBe(false)

    useOverlayStore.getState().closeAll()
    expect(useOverlayStore.getState().stack).toHaveLength(0)
  })

  it('dismisses only the top-most stacked Dialog on Escape', () => {
    const onCloseBottom = vi.fn()
    const onCloseTop = vi.fn()
    render(
      <>
        <Dialog isOpen={true} onClose={onCloseBottom} title="Bottom Dialog" overlayId="dlg-bottom">
          <div>Bottom</div>
        </Dialog>
        <Dialog isOpen={true} onClose={onCloseTop} title="Top Dialog" overlayId="dlg-top">
          <div>Top</div>
        </Dialog>
      </>
    )

    fireEvent.keyDown(window, { key: 'Escape' })
    expect(onCloseTop).toHaveBeenCalledTimes(1)
    expect(onCloseBottom).not.toHaveBeenCalled()
  })

  it('renders ActivityBar segregated into DESK, RSRCH, and SYS groups with alert badge', () => {
    render(<ActivityBar alertCount={7} />)
    const nav = screen.getByTestId('activity-bar')
    expect(nav).toHaveTextContent('DESK')
    expect(nav).toHaveTextContent('RSRCH')
    expect(nav).toHaveTextContent('SYS')
    expect(nav).toHaveTextContent('7')
    expect(screen.getByLabelText('Options & GEX Desk')).toHaveAttribute('aria-pressed', 'true')
  })

  it('keeps TopStatusStrip free of duplicate nav tabs and houses layout controls in the workspace menu', () => {
    const onToggleTheme = vi.fn()
    const onOpenHotkeys = vi.fn()
    render(
      <TopStatusStrip
        appMode="PAPER"
        modeLoading={false}
        unknownFreezeCount={0}
        theme="dark"
        onToggleTheme={onToggleTheme}
        onOpenCommandPalette={() => {}}
        onOpenOrderTicket={() => {}}
        onOpenBrokers={() => {}}
        onOpenOpsDrawer={() => {}}
        onOpenOpsDeck={() => {}}
        onOpenHotkeys={onOpenHotkeys}
      />
    )

    // Breadcrumb & policy shown cleanly without duplicating ActivityBar nav tabs
    expect(screen.getByTestId('active-view-breadcrumb')).toHaveTextContent('Options & GEX Desk')
    expect(screen.getByTestId('active-view-breadcrumb')).toHaveTextContent('FNO_ONLY')
    expect(screen.queryByRole('navigation', { name: /Workspace views/i })).not.toBeInTheDocument()

    // Open unified overflow menu popover
    fireEvent.click(screen.getByTestId('workspace-menu-btn'))
    const menu = screen.getByTestId('workspace-menu-popover')
    expect(menu).toHaveTextContent('Focus Mode')
    expect(menu).toHaveTextContent('Execution Drawer')
    expect(menu).toHaveTextContent('Inspector Drawer')
    expect(menu).toHaveTextContent('Keyboard Shortcuts')

    fireEvent.click(screen.getByText('Keyboard Shortcuts'))
    expect(onOpenHotkeys).toHaveBeenCalledTimes(1)
  })

  it('renders live client errors and real alert inspection in DetailDrawer with zero placeholder text', () => {
    useClientErrorStore.getState().recordClientError({
      component: 'WS_MULTIPLEX',
      eventType: 'SEQ_GAP',
      priority: 'P1',
      reason: 'Dropped 2 frames on alerts channel',
    })
    useWorkspaceStore.getState().toggleRightDrawer('diagnostics')

    const { rerender } = render(<DetailDrawer />)
    expect(screen.getByTestId('detail-drawer-diagnostics')).toHaveTextContent('Client Errors (1)')
    expect(screen.getByTestId('detail-drawer-diagnostics')).toHaveTextContent('Dropped 2 frames on alerts channel')
    expect(screen.getByTestId('right-inspector-drawer')).not.toHaveTextContent(/Phase 3/i)

    useOverlayStore.getState().setDetail({
      kind: 'alert',
      data: {
        symbol: 'NIFTY',
        contract_symbol: 'NIFTY26DEC24500CE',
        stage: 'IGNITED',
        direction: 'BULLISH',
        trigger_level: 145.5,
        stop_loss: 118.0,
        target_1: 200.5,
        confidence: 82,
        environment: 'REAL/LIVE',
      },
    })
    useWorkspaceStore.getState().toggleRightDrawer('inspector')
    rerender(<DetailDrawer />)

    const inspector = screen.getByTestId('detail-drawer-inspector')
    expect(inspector).toHaveTextContent('NIFTY26DEC24500CE')
    expect(inspector).toHaveTextContent('145.5')
    expect(inspector).toHaveTextContent('118')
    expect(inspector).toHaveTextContent('200.5')
    // Handles object payloads from GET /api/mode ({ profile: ... }) safely without crashing React
    useWorkspaceStore.getState().setDiscoveryPolicy({ profile: 'FNO_ONLY', discovery_segments: ['INDEX_FNO'] })
    expect(useWorkspaceStore.getState().discoveryPolicy).toBe('FNO_ONLY')
    useWorkspaceStore.getState().setDiscoveryPolicy('INDEX_GG4_DESK')
    expect(useWorkspaceStore.getState().discoveryPolicy).toBe('INDEX_GG4_DESK')
    useWorkspaceStore.getState().setDiscoveryPolicy(null)
    expect(useWorkspaceStore.getState().discoveryPolicy).toBeNull()

    expect(inspector).toHaveTextContent('Stage Ticket')
  })

  it('applies trader workspace presets cleanly and supports inspectInDrawer helper', () => {
    useWorkspaceStore.getState().applyPreset('eod_review')
    expect(useWorkspaceStore.getState().density).toBe('analyst')
    expect(useWorkspaceStore.getState().bottomDrawerOpen).toBe(true)
    expect(useWorkspaceStore.getState().bottomDrawerTab).toBe('pnl')
    expect(useWorkspaceStore.getState().rightDrawerOpen).toBe(true)
    expect(useWorkspaceStore.getState().rightDrawerTab).toBe('diagnostics')

    inspectInDrawer(
      { kind: 'order', title: 'NIFTY BUY', subtitle: 'FILLED', data: { order_id: 'ORD-1' } },
      { workspaceStore: useWorkspaceStore }
    )
    expect(useOverlayStore.getState().detail?.title).toBe('NIFTY BUY')
    expect(useWorkspaceStore.getState().rightDrawerOpen).toBe(true)
    expect(useWorkspaceStore.getState().rightDrawerTab).toBe('inspector')

    useWorkspaceStore.getState().applyPreset('live_scalp')
    expect(useWorkspaceStore.getState().density).toBe('compact')
    expect(useWorkspaceStore.getState().bottomDrawerOpen).toBe(false)
    expect(useWorkspaceStore.getState().rightDrawerOpen).toBe(false)
  })
})
