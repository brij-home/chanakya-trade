import React from 'react'
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, act } from '@testing-library/react'
import {
  useMarketStore,
  enqueueTickerBatch,
  flushMarketBatchForTests,
  useSymbolFlashRef,
} from '../renderer/src/hooks/useRealtimeMarket'
import {
  subscribeMultiplexChannel,
  resetMultiplexStreamForTests,
  useWsHealthStore,
} from '../renderer/src/utils/multiplexStream'
import { useClientErrorStore } from '../renderer/src/store/clientErrorStore'
import { useWorkspaceStore } from '../renderer/src/store/workspaceStore'
import { useChatStore } from '../renderer/src/store/chatStore'
import { resetMarketScheduleForTests, useMarketSchedule } from '../renderer/src/hooks/useMarketSchedule'
import OptionChainRow from '../renderer/src/components/Views/optionsDesk/OptionChainRow'
import SpreadRiskPreview, { evaluateSpreadRiskPreview } from '../renderer/src/components/Modals/SpreadRiskPreview'
import CommandPalette from '../renderer/src/components/Modals/CommandPalette'
import BottomExecutionDrawer from '../renderer/src/components/Shell/BottomExecutionDrawer'

describe('Phase 3 Stream Hygiene, Safety, Spread Risk & Command Palette Gates', () => {
  const OriginalWebSocket = globalThis.WebSocket

  beforeEach(() => {
    resetMultiplexStreamForTests()
    resetMarketScheduleForTests()
    useClientErrorStore.getState().clearClientErrors()
    useWorkspaceStore.getState().resetWorkspaceLayout()
    useMarketStore.setState({
      tickers: [],
      tickerMap: {},
      flashMap: {},
      connectionState: 'idle',
      lastUpdated: null,
    })
    useChatStore.setState({
      port: 8765,
      selectedSymbol: 'NIFTY',
      activeView: 'options',
      draft: '',
      autoSubmit: false,
    })
    vi.restoreAllMocks()
  })

  afterEach(() => {
    resetMultiplexStreamForTests()
    globalThis.WebSocket = OriginalWebSocket
    vi.useRealTimers()
  })

  it('batches bursts of WS ticker updates into a single store flush per frame', () => {
    let storeChanges = 0
    const unsub = useMarketStore.subscribe(() => {
      storeChanges += 1
    })

    enqueueTickerBatch([{ symbol: 'NSE:NIFTY', ltp: 24500 }], 'WS')
    enqueueTickerBatch([{ symbol: 'NSE:NIFTY', ltp: 24501 }], 'WS')
    enqueueTickerBatch([{ symbol: 'NSE:NIFTY', ltp: 24505 }], 'WS')
    expect(storeChanges).toBe(0)

    flushMarketBatchForTests()
    expect(storeChanges).toBe(1)
    expect(useMarketStore.getState().getTicker('NIFTY').ltp).toBe(24505)
    unsub()
  })

  it('clears recycled row dataset.flash immediately on symbol change (anti-ghosting guard)', () => {
    useMarketStore.setState({ tickerMap: { NIFTY: { symbol: 'NIFTY', ltp: 24500 }, BANKNIFTY: { symbol: 'BANKNIFTY', ltp: 52000 } } })

    function Cell({ sym }) {
      const ref = useSymbolFlashRef(sym)
      return <span ref={ref} data-testid="flash-cell">{sym}</span>
    }

    const { rerender } = render(<Cell sym="NIFTY" />)
    const cell = screen.getByTestId('flash-cell')

    act(() => {
      useMarketStore.setState({
        tickerMap: { NIFTY: { symbol: 'NIFTY', ltp: 24520 }, BANKNIFTY: { symbol: 'BANKNIFTY', ltp: 52000 } },
      })
    })
    expect(cell.dataset.flash).toBe('up')

    // Recycled row binds to a different symbol -> flash MUST clear immediately
    rerender(<Cell sym="BANKNIFTY" />)
    expect(cell.dataset.flash).toBeUndefined()
  })

  it('publishes reactive WS health telemetry and tracks alerts sequence gaps', () => {
    const sockets = []
    class FakeWS {
      static OPEN = 1
      static CONNECTING = 0
      constructor() {
        this.readyState = FakeWS.OPEN
        sockets.push(this)
      }
      send() {}
      close() {
        this.readyState = 3
      }
    }
    globalThis.WebSocket = FakeWS
    const unsub = subscribeMultiplexChannel('alerts', 8765, { onMessage: () => {} })
    expect(sockets).toHaveLength(1)
    sockets[0].onmessage({ data: JSON.stringify({ channel: 'alerts', seq: 1, data: { alert_id: 'a-1' } }) })
    sockets[0].onmessage({ data: JSON.stringify({ channel: 'alerts', seq: 4, data: { alert_id: 'a-4' } }) })
    expect(useWsHealthStore.getState().subscribedChannels).toContain('alerts')
    expect(useWsHealthStore.getState().seqGapCount).toBe(2)
    expect(useClientErrorStore.getState().errors.some((e) => e.event_type === 'SEQ_GAP')).toBe(true)
    unsub()
  })

  it('deduplicates useMarketSchedule polling across multiple mounted consumers', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({ status: 'OK', active_phase: 'CASH_CONTINUOUS', windows: {} }),
    })

    function Consumer() {
      const sched = useMarketSchedule()
      return <span>{sched?.active_phase || 'wait'}</span>
    }
    render(
      <>
        <Consumer />
        <Consumer />
        <Consumer />
      </>
    )
    expect(fetchSpy).toHaveBeenCalledTimes(1)
  })

  it('removes synthetic fallback blast levels (bid*0.75 / bid*1.35) from OptionChainRow and emits UNAVAILABLE', () => {
    const onOpenBlast = vi.fn()
    const row = {
      strike: 24500,
      is_atm: true,
      calls_oi: '10k',
      calls_oi_chg: '+1k',
      calls_gex: '+5Cr',
      calls_iv: '14.0%',
      calls_bid: 100,
      calls_ask: 101,
      calls_blast: true,
      calls_blast_reason: 'Spike without blueprint',
      puts_oi: '8k',
      puts_oi_chg: '+500',
      puts_gex: '-3Cr',
      puts_iv: '14.5%',
      puts_bid: 80,
      puts_ask: 81,
      puts_blast: false,
    }
    render(
      <table>
        <tbody>
          <OptionChainRow
            row={row}
            spot={24500}
            underlying="NIFTY"
            maxCallOIVal={100}
            maxPutOIVal={100}
            dteDays={3}
            isMarketOpen={true}
            chainViewMode="STANDARD"
            showVisualBars={false}
            setIsPayoffModalOpen={() => {}}
            handleStageOptionOrder={() => {}}
            handleOpenBlastPopover={onOpenBlast}
          />
        </tbody>
      </table>
    )
    fireEvent.click(screen.getByText('BLAST'))
    expect(onOpenBlast).toHaveBeenCalledTimes(1)
    const blastPayload = onOpenBlast.mock.calls[0][0]
    expect(blastPayload.evidence_status).toBe('UNAVAILABLE')
    expect(blastPayload.stop_loss).toBeNull()
    expect(blastPayload.target_1).toBeNull()
    expect(blastPayload.target_2).toBeNull()
    expect(blastPayload.risk_reward).toBeNull()
  })

  it('detects Dec 2026 vs Jan 2027 SENSEX lot-size mismatch (20 vs 25) and leg imbalance in SpreadRiskPreview', () => {
    const legs = [
      { action: 'BUY', type: 'CE', strike: 82000, premium: 250, lots: 1, expiry: '2026-12-24' },
      { action: 'SELL', type: 'CE', strike: 82500, premium: 180, lots: 1, expiry: '2027-01-28' },
    ]
    const risk = evaluateSpreadRiskPreview(legs, 'SENSEX', '')
    expect(risk.lotMismatch).toBe(true)
    expect(risk.legImbalanced).toBe(true)

    render(<SpreadRiskPreview legs={legs} underlying="SENSEX" expiry="" />)
    expect(screen.getByTestId('lot-mismatch-warning')).toHaveTextContent('Dec 2026 vs Jan 2027 Lot-Size Mismatch')
    expect(screen.getByTestId('leg-imbalance-warning')).toHaveTextContent('Leg Imbalance')
  })

  it('CommandPalette Enter jumps without LLM call, Shift+Enter stages ticket, Alt+Enter sends to AI, prefixes work', () => {
    const onOpenTicket = vi.fn()
    const onClose = vi.fn()
    const { rerender } = render(
      <CommandPalette isOpen={true} onClose={onClose} onOpenOrderTicket={onOpenTicket} />
    )
    const input = screen.getByTestId('command-palette-input')
    fireEvent.change(input, { target: { value: 'NIFTY' } })

    // Enter jumps directly to symbol without calling sendDraft
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(useChatStore.getState().selectedSymbol).toMatch(/^NIFTY/)
    expect(useChatStore.getState().autoSubmit).toBe(false)
    expect(onOpenTicket).not.toHaveBeenCalled()

    // Shift+Enter stages order ticket
    rerender(<CommandPalette isOpen={true} onClose={onClose} onOpenOrderTicket={onOpenTicket} />)
    fireEvent.change(screen.getByTestId('command-palette-input'), { target: { value: 'BANKNIFTY' } })
    fireEvent.keyDown(screen.getByTestId('command-palette-input'), { key: 'Enter', shiftKey: true })
    expect(onOpenTicket).toHaveBeenCalledWith(expect.objectContaining({ symbol: 'BANKNIFTY' }))

    // Alt+Enter sends explicitly to AI
    fireEvent.change(screen.getByTestId('command-palette-input'), { target: { value: 'RELIANCE' } })
    fireEvent.keyDown(screen.getByTestId('command-palette-input'), { key: 'Enter', altKey: true })
    expect(useChatStore.getState().draft).toContain('analyze RELIANCE')
    expect(useChatStore.getState().autoSubmit).toBe(true)

    // @ prefix switches density
    fireEvent.change(screen.getByTestId('command-palette-input'), { target: { value: '@analyst' } })
    fireEvent.keyDown(screen.getByTestId('command-palette-input'), { key: 'Enter' })
    expect(useWorkspaceStore.getState().density).toBe('analyst')
  })

  it('BottomExecutionDrawer does not poll when closed', () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue({ ok: true, json: async () => ({}) })
    useWorkspaceStore.setState({ bottomDrawerOpen: false, bottomDrawerTab: 'orders' })
    render(<BottomExecutionDrawer />)
    expect(fetchSpy).not.toHaveBeenCalled()
  })
})
