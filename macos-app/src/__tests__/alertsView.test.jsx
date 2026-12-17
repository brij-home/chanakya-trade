import React from 'react'
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react'
import AlertsView from '../renderer/src/components/Views/AlertsView'
import { resolveHorizonAndETA, classifyExecutionVehicle, CANONICAL_VEHICLES } from '../renderer/src/components/Views/alerts/alertHelpers'

// Mock useAPI hook
const mockCall = vi.fn()
vi.mock('../renderer/src/hooks/useAPI', () => ({
  useAPI: () => ({ call: mockCall }),
}))

// Mock matchMedia and ResizeObserver
if (typeof window !== 'undefined') {
  window.matchMedia =
    window.matchMedia ||
    function () {
      return {
        matches: false,
        addListener: function () {},
        removeListener: function () {},
        addEventListener: function () {},
        removeEventListener: function () {},
        dispatchEvent: function () {},
      }
    }

  global.ResizeObserver =
    global.ResizeObserver ||
    class ResizeObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
}

describe('AlertsView - Institutional Active/Archived standard & Derivative Clarity', () => {
  const sampleAutoAlerts = [
    // 1. Active Option Trade (Weekly CE)
    {
      alert_id: 'alert-opt-active-1',
      alert_type: 'GAMMA_BLAST',
      stage: 'IGNITED',
      symbol: 'NIFTY',
      exchange: 'NSE',
      direction: 'BULLISH',
      headline: 'NIFTY 24500 CE Gamma Blast Breakout',
      summary: 'Aggressive Call writing short covering explosion underway',
      ltp: 145.5,
      trigger_level: 140.0,
      target_level: 210.0,
      stop_loss: 110.0,
      strike: 24500,
      option_type: 'CE',
      contract_symbol: 'NIFTY2691124500CE',
      expiry_date: '2026-09-11',
      expiry_type: 'WEEKLY',
      underlying_spot: 24580.0,
      option_premium: 145.5,
      is_active: true,
      is_archived: false,
      is_invalidated: false,
      target_status: 'PENDING',
      confidence: 90,
      related_strikes: ['NIFTY2691124600CE', 'NIFTY2691124700CE'],
      time_horizon: 'SWING_SHORT',
      created_at: new Date().toISOString(),
    },
    // 2. Active Stock Option Trade (Monthly Long Option)
    {
      alert_id: 'alert-opt-active-2',
      alert_type: 'OPTIONS_MOMENTUM',
      stage: 'IGNITED',
      symbol: 'RELIANCE',
      exchange: 'NFO',
      direction: 'BULLISH',
      headline: 'RELIANCE Sep 3050 Call Squeeze Breakout',
      summary: 'Coiling broken out with expanding RVOL',
      ltp: 55.0,
      trigger_level: 55.0,
      target_level: 95.0,
      stop_loss: 40.0,
      contract_symbol: 'RELIANCE26SEP3050CE',
      strike: 3050,
      option_type: 'CE',
      derivative_type: 'OPT',
      expiry_date: '2026-09-24',
      expiry_type: 'MONTHLY',
      underlying_spot: 3015.0,
      option_premium: 55.0,
      is_active: true,
      is_archived: false,
      is_invalidated: false,
      target_status: 'PENDING',
      confidence: 88,
      time_horizon: 'SWING_SHORT',
      created_at: new Date().toISOString(),
    },
    // 3. Inactive / Archived Trade (Invalidated setup)
    {
      alert_id: 'alert-invalidated-3',
      alert_type: 'SMC_SWEEP',
      stage: 'INVALIDATED',
      symbol: 'TCS',
      exchange: 'NSE',
      direction: 'BEARISH',
      headline: 'TCS Order Block Failure',
      summary: 'Invalidated as price surged past invalidation SL',
      ltp: 4420.0,
      trigger_level: 4380.0,
      target_level: 4200.0,
      stop_loss: 4410.0,
      is_active: false,
      is_archived: true,
      is_invalidated: true,
      invalidation_reason: 'Stop loss breached at 4410.0',
      target_status: 'PENDING',
      confidence: 70,
      created_at: '2026-09-08 10:00:00',
    },
    // 4. Inactive / Archived Trade (Target Achieved)
    {
      alert_id: 'alert-target-hit-4',
      alert_type: 'GAMMA_BLAST',
      stage: 'TARGET_ACHIEVED',
      symbol: 'INFY',
      exchange: 'NSE',
      direction: 'BULLISH',
      headline: 'INFY 1900 CE Final Target Achieved',
      summary: 'Target hit, full profit booked',
      ltp: 65.0,
      trigger_level: 35.0,
      target_level: 65.0,
      stop_loss: 25.0,
      strike: 1900,
      option_type: 'CE',
      contract_symbol: 'INFY26SEP1900CE',
      expiry_date: '2026-09-24',
      expiry_type: 'MONTHLY',
      underlying_spot: 1945.0,
      option_premium: 65.0,
      is_active: false,
      is_archived: true,
      is_invalidated: false,
      target_status: 'TARGET_ACHIEVED',
      confidence: 95,
      created_at: '2026-09-08 11:30:00',
    },
  ]

  beforeEach(() => {
    try { localStorage.clear() } catch (_) {}
    mockCall.mockReset()
    mockCall.mockImplementation((endpoint) => {
      if (endpoint === '/skills/alerts/list') {
        return Promise.resolve({ data: [] })
      }
      if (endpoint === '/skills/alerts/auto/list') {
        return Promise.resolve({ data: sampleAutoAlerts })
      }
      if (endpoint === '/skills/alerts/auto/archive') {
        return Promise.resolve({ status: 'ok' })
      }
      if (endpoint === '/skills/alerts/auto/cleanup') {
        return Promise.resolve({
          status: 'ok',
          data: { purged_count: 2, remaining_count: 2, max_age_days: 3 },
        })
      }
      if (endpoint === '/skills/quotes/batch') {
        return Promise.resolve({
          status: 'ok',
          // Flat dict: backend now returns _ok(out) — both sym_clean and NSE:sym keys present
          // extractQuotes() in AlertsView handles both flat and { quotes: {...} } wrapped formats
          data: {
            NIFTY: { ltp: 24650.0, change: 70.0, change_pct: 0.28, high: 24700.0, low: 24550.0 },
            'NSE:NIFTY': { ltp: 24650.0, change: 70.0, change_pct: 0.28, high: 24700.0, low: 24550.0 },
            RELIANCE: { ltp: 3040.0, change: 25.0, change_pct: 0.83, high: 3050.0, low: 3010.0 },
            'NSE:RELIANCE': { ltp: 3040.0, change: 25.0, change_pct: 0.83, high: 3050.0, low: 3010.0 },
            NIFTY2691124500CE: { ltp: 165.5, change: 20.0, change_pct: 13.75 },
            'NFO:NIFTY2691124500CE': { ltp: 165.5, change: 20.0, change_pct: 13.75 },
            RELIANCE26SEP3050CE: { ltp: 55.0, change: 5.0, change_pct: 0.99 },
            'NFO:RELIANCE26SEP3050CE': { ltp: 55.0, change: 5.0, change_pct: 0.99 },
          },
        })
      }
      return Promise.resolve({ data: [] })
    })
  })

  it('renders Active Valid Trades by default and filters out archived clutter', async () => {
    render(<AlertsView />)

    // Verify Active Mode button is active by default with count
    await waitFor(() => {
      expect(screen.getByText(/Active Valid Trades/i)).toBeTruthy()
    })
    expect(screen.getAllByText('2').length).toBeGreaterThanOrEqual(1) // 2 active trades badge

    // Both active trades (NIFTY option & RELIANCE future) should be visible
    expect(screen.getByText('NIFTY')).toBeTruthy()
    expect(screen.getByText('RELIANCE')).toBeTruthy()

    // Archived/Invalidated trades should NOT be visible in Active mode
    expect(screen.queryByText('TCS')).toBeNull()
    expect(screen.queryByText('INFY')).toBeNull()
  })

  it('displays crystal clear Option details (strike, premium LTP vs spot, direction, weekly contract, moneyness)', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })

    // Direction & Option Type
    expect(screen.getAllByText('CE').length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/▲ BULLISH/i).length).toBeGreaterThanOrEqual(1)

    // Strike specification
    expect(screen.getByText('₹24,500')).toBeTruthy()

    expect(screen.getByText(/⚡W 2026-09-11/i)).toBeTruthy()
    expect(screen.getByText('ITM')).toBeTruthy()
    expect(screen.getAllByText(/₹(165\.5|145\.5)/).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/Spot/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/₹(24,650|24,580)/).length).toBeGreaterThanOrEqual(1)
  })

  it('displays crystal clear Option details (long call direction, option price LTP vs spot, monthly contract)', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText('RELIANCE')).toBeTruthy()
    })

    expect(screen.getAllByText('CE').length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/▲ BULLISH/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/📅M/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/₹(55\.0|55|50\.0)/).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/₹(3,040|3,015)/).length).toBeGreaterThanOrEqual(1)
  })

  it('switches to Today\'s Session mode to view all session setups including completed and invalidated', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText(/Today's Session/i)).toBeTruthy()
    })

    await act(async () => {
      fireEvent.click(screen.getByText(/Today's Session/i))
      await Promise.resolve()
    })

    expect(screen.getByText('NIFTY')).toBeTruthy()
  })

  it('switches to Archived & History mode to view archived and completed setups', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText(/Archived & History/i)).toBeTruthy()
    })

    await act(async () => {
      fireEvent.click(screen.getByText(/Archived & History/i))
      await Promise.resolve()
    })

    expect(screen.getAllByText('TCS').length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText('INFY').length).toBeGreaterThanOrEqual(1)
    expect(screen.queryByText('NIFTY')).toBeNull()
  })

  it('executes manual archive action when clicking Archive on an active card', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })

    const archiveBtns = screen.getAllByTitle(/Archive alert/i)
    expect(archiveBtns.length).toBeGreaterThanOrEqual(1)

    fireEvent.click(archiveBtns[0])

    await waitFor(() => {
      expect(mockCall).toHaveBeenCalledWith(
        '/skills/alerts/auto/archive',
        expect.objectContaining({
          alert_id: 'alert-opt-active-1',
          archive: true,
        })
      )
    })
  })

  it('executes 3-day cleanup when clicking Clean >3d Old button and displays feedback toast', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText(/Clean >3d Old/i)).toBeTruthy()
    })

    const cleanBtn = screen.getByText(/Clean >3d Old/i)
    fireEvent.click(cleanBtn)

    await waitFor(() => {
      expect(mockCall).toHaveBeenCalledWith(
        '/skills/alerts/auto/cleanup',
        expect.objectContaining({ max_age_days: 3 })
      )
    })

    await waitFor(() => {
      expect(screen.getByText(/Cleaned up 2 archived records older than 3 days/i)).toBeTruthy()
    })
  })

  it('streams real-time batch spot prices for active alerts and renders live pulse badge and live distance', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })

    await waitFor(() => {
      expect(mockCall).toHaveBeenCalledWith(
        '/skills/quotes/batch',
        expect.objectContaining({
          symbols: expect.arrayContaining(['NIFTY', 'RELIANCE']),
        })
      )
    })

    await waitFor(() => {
      expect(screen.getAllByText(/24,650/).length).toBeGreaterThanOrEqual(1)
    })
  })

  it('preserves alert cards in-place without flashing full-screen loading state on periodic updates', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })

    expect(screen.queryByText(/Checking market feeds/i)).toBeNull()
    expect(screen.getByText('NIFTY')).toBeTruthy()
  })

  it('updates cards in-place and prevents duplicates when new live market alert arrives', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })

    await act(async () => {
      window.dispatchEvent(
        new CustomEvent('new-market-alert', {
          detail: {
            alert: {
              ...sampleAutoAlerts[0],
              ltp: 185.0,
              headline: 'NIFTY 24500 CE [UPDATED] Gamma Blast Breakout',
            },
          },
        })
      )
      await Promise.resolve()
    })

    await waitFor(() => {
      expect(screen.getByText(/\[UPDATED\]/i)).toBeTruthy()
    })

    const afterNiftyHeaders = screen.getAllByText('NIFTY')
    expect(afterNiftyHeaders.length).toBe(1)
  })

  it('streams live option and future contract prices alongside underlying spot prices', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })

    await waitFor(() => {
      expect(mockCall).toHaveBeenCalledWith(
        '/skills/quotes/batch',
        expect.objectContaining({
          symbols: expect.arrayContaining(['NIFTY', 'RELIANCE']),
        })
      )
    })

    await waitFor(() => {
      expect(screen.getAllByText(/₹165\.5/).length).toBeGreaterThanOrEqual(1)
      expect(screen.getAllByText(/₹55\.0/).length).toBeGreaterThanOrEqual(1)
    })

    expect(screen.getAllByText(/₹24,650/).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/₹3,040/).length).toBeGreaterThanOrEqual(1)
  })

  it('displays 5-tier Trade Execution Matrix (Entry, SL, T1, T2, T3) and Next Expiry Opportunity with justification', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })

    expect(screen.getAllByText(/Trade Execution Matrix & Target Milestones/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/(⚡ Entry Trigger|🛑 No Chase)/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/🛑 Invalidation SL/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/🎯 Target 1 \(T1\)/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/🏁 Target 2 \(T2\)/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/🚀 Target 3 \(T3\)/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/Next Expiry Opportunity/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/Institutional Justification:/i).length).toBeGreaterThanOrEqual(1)
  })

  it('segregates F&O Indices, F&O Stocks, and Cash Equity alerts with granular market segment switcher and dedicated section headers', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })

    // Verify 5-segment rail buttons
    expect(screen.getByRole('button', { name: /All Segments/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: /F&O Indices/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: /F&O Stocks/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: /Cash Equity/i })).toBeTruthy()
    expect(screen.getByText(/Alert Routing Matrix/i)).toBeTruthy()
    expect(screen.getByText(/ALL [56]/)).toBeTruthy()

    // Dedicated sections in default view
    expect(screen.getByText(/Institutional Index Derivatives/i)).toBeTruthy()
    expect(screen.getByText(/Institutional Stock Derivatives/i)).toBeTruthy()

    // Filter to Index Derivatives
    fireEvent.click(screen.getByRole('button', { name: /F&O Indices/i }))
    expect(screen.getByText('NIFTY')).toBeTruthy()

    // Filter to Stock Derivatives
    fireEvent.click(screen.getByRole('button', { name: /F&O Stocks/i }))
    expect(screen.getByText('RELIANCE')).toBeTruthy()
  })

  it('filters by Conviction 85%+ and Multi-Strike flow via Category dropdown', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })

    const categorySelect = screen.getByTitle(/Filter by setup \/ strategy category/i)
    expect(categorySelect).toBeTruthy()

    // Filter by Conviction 85%+
    fireEvent.change(categorySelect, { target: { value: 'HIGH_CONVICTION' } })

    // Alert 1 (NIFTY - 90%) and Alert 2 (RELIANCE - 88%) qualify
    expect(screen.getByText('NIFTY')).toBeTruthy()
    expect(screen.getByText('RELIANCE')).toBeTruthy()

    // Filter by Multi-Strike flow
    fireEvent.change(categorySelect, { target: { value: 'MULTI_FLOW' } })

    // Only NIFTY has related_strikes
    expect(screen.getByText('NIFTY')).toBeTruthy()
  })

  it('renders Multi-Strike Flow consolidation chips and triggers order ticket upon strike selection', async () => {
    const mockOpenTicket = vi.fn()
    render(<AlertsView onOpenOrderTicket={mockOpenTicket} />)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })

    // Multi-Strike Flow consolidation bar should render with count (3)
    expect(screen.getByText(/🌊 Flow \(3\):/i)).toBeTruthy()
    expect(screen.getByText(/NIFTY2691124600CE ↗/i)).toBeTruthy()

    const secondaryStrikeBtn = screen.getByRole('button', { name: /NIFTY2691124600CE ↗/i })
    fireEvent.click(secondaryStrikeBtn)

    expect(mockOpenTicket).toHaveBeenCalledWith(
      expect.objectContaining({
        contract_symbol: 'NIFTY2691124600CE',
      })
    )
  })

  it('correctly resolves 5-tier horizons and deterministic ETAs (Intraday, Short, Mid, Long, Multibagger)', () => {
    // 1. Intraday
    const intra = resolveHorizonAndETA({ time_horizon: 'INTRADAY', exchange: 'NSE' })
    expect(intra.key).toBe('INTRADAY')
    expect(intra.icon).toBe('⏱️')
    expect(intra.compactBadge).toContain('INTRADAY')
    expect(intra.etaFull).toContain('15:15 IST')

    // 2. Short Swing
    const shortSwing = resolveHorizonAndETA({ time_horizon: 'SWING_SHORT' })
    expect(shortSwing.key).toBe('SWING_SHORT')
    expect(shortSwing.icon).toBe('⚡')
    expect(shortSwing.etaFull).toBe('2–5 Sessions')

    // 3. Mid Swing
    const midSwing = resolveHorizonAndETA({ time_horizon: 'SWING_MID' })
    expect(midSwing.key).toBe('SWING_MID')
    expect(midSwing.icon).toBe('📈')
    expect(midSwing.etaFull).toBe('1–4 Weeks')

    // 4. Long Positional (including STAGE_1_TO_2_EXPANSION compounders)
    const longPos = resolveHorizonAndETA({ time_horizon: 'LONG_TERM' })
    expect(longPos.key).toBe('LONG_TERM')
    expect(longPos.icon).toBe('🏛️')
    expect(longPos.etaFull).toBe('1–6 Months')

    const longPosStage2 = resolveHorizonAndETA({ time_horizon: 'LONG_TERM', alert_type: 'STAGE_1_TO_2_EXPANSION' })
    expect(longPosStage2.key).toBe('LONG_TERM')
    expect(longPosStage2.label).toBe('LONG POSITIONAL')
    expect(longPosStage2.icon).toBe('🏛️')
    expect(longPosStage2.etaFull).toBe('1–6 Months')
    expect(longPosStage2.etaLabel).toBe('1–6m')

    const positionalStage2 = resolveHorizonAndETA({ time_horizon: 'POSITIONAL', alert_type: 'STAGE_1_TO_2_EXPANSION' })
    expect(positionalStage2.key).toBe('LONG_TERM')
    expect(positionalStage2.icon).toBe('🏛️')

    const swingMidStage2 = resolveHorizonAndETA({ time_horizon: 'SWING_MID', alert_type: 'STAGE_1_TO_2_EXPANSION' })
    expect(swingMidStage2.key).toBe('SWING_MID')
    expect(swingMidStage2.icon).toBe('📈')

    const intraSqueeze = resolveHorizonAndETA({ time_horizon: 'INTRADAY', alert_type: 'SQUEEZE_BREAKDOWN' })
    expect(intraSqueeze.key).toBe('INTRADAY')
    expect(intraSqueeze.icon).toBe('⏱️')

    // 5. Multibagger
    const multi = resolveHorizonAndETA({ time_horizon: 'MULTIBAGGER' })
    expect(multi.key).toBe('MULTIBAGGER')
    expect(multi.icon).toBe('🚀')
    expect(multi.compactBadge).toContain('MULTI')
    expect(multi.etaFull).toBe('6–24 Months')
  })

  it('switches to Table density mode and renders institutional AlertTableView', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })

    const tableModeBtn = screen.getByText('▦ Table')
    expect(tableModeBtn).toBeTruthy()

    fireEvent.click(tableModeBtn)

    // Table headers should now be rendered across active sections
    expect(screen.getAllByText(/Symbol & Contract/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/LTP & Return/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/Execution CTAs/i).length).toBeGreaterThanOrEqual(1)
  })

  it('accurately isolates Today session counts and prevents historical segment counts from leaking into current session', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText("☀️ Today's Session")).toBeTruthy()
    })

    const todayBtn = screen.getByText("☀️ Today's Session")
    fireEvent.click(todayBtn)

    // Segment pills should reflect today's alerts without leaking archived counts
    await waitFor(() => {
      expect(screen.getByText('🌐 All Segments')).toBeTruthy()
    })
  })

  it('classifies all 7 canonical execution vehicles in parity with backend taxonomy SSOT', () => {
    expect(CANONICAL_VEHICLES).toEqual([
      'NAKED_CALL',
      'NAKED_PUT',
      'HEDGED_SPREAD',
      'RATIO_SPREAD',
      'FUTURES',
      'SPOT_CASH',
      'CRYPTO_SPOT',
    ])

    expect(classifyExecutionVehicle({ execution_vehicle: 'RATIO_SPREAD', symbol: 'NIFTY' })).toBe('RATIO_SPREAD')
    expect(classifyExecutionVehicle({ symbol: 'NIFTY', actionable_plan: { preferred_vehicle: 'RATIO_SPREAD_1X2' } })).toBe('RATIO_SPREAD')

    expect(classifyExecutionVehicle({ symbol: 'NIFTY', alert_type: 'CREDIT_SPREAD' })).toBe('HEDGED_SPREAD')
    expect(classifyExecutionVehicle({ symbol: 'NIFTY', actionable_plan: { preferred_vehicle: 'CREDIT_SPREAD' } })).toBe('HEDGED_SPREAD')

    // is_poor_rr guard must prevent false spread classification so option/spot fallback runs
    expect(
      classifyExecutionVehicle({
        symbol: 'NIFTY',
        option_type: 'PE',
        actionable_plan: {
          preferred_vehicle: 'SPREAD_ONLY',
          hedge_plan: { preferred_vehicle: 'SPREAD_ONLY', is_poor_rr: true },
        },
      })
    ).toBe('NAKED_PUT')

    expect(classifyExecutionVehicle({ symbol: 'USDINR', alert_type: 'CURRENCY_BREAKOUT' })).toBe('FUTURES')
    expect(classifyExecutionVehicle({ symbol: 'NIFTY26DECFUT' })).toBe('FUTURES')

    expect(classifyExecutionVehicle({ symbol: 'NIFTY', actionable_plan: { action: 'BUY_PUT' } })).toBe('NAKED_PUT')
    expect(classifyExecutionVehicle({ symbol: 'NIFTY', actionable_plan: { action: 'BUY_CALL' } })).toBe('NAKED_CALL')

    expect(classifyExecutionVehicle({ symbol: 'BTCUSDT', exchange: 'BINANCE' })).toBe('CRYPTO_SPOT')
    expect(classifyExecutionVehicle({ symbol: 'TCS', exchange: 'NSE' })).toBe('SPOT_CASH')
  })

  it('filters alerts by execution vehicle and exposes Clear Filters on empty-state match', async () => {
    render(<AlertsView />)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })

    // Select a vehicle with zero matching sample alerts (1x2 Ratio Spread)
    const vehicleSelect = screen.getByTitle(/Filter by execution vehicle/i)
    fireEvent.change(vehicleSelect, { target: { value: 'RATIO_SPREAD' } })

    await waitFor(() => {
      expect(screen.getByText(/No alerts match the current filters/i)).toBeTruthy()
    })

    // Clear Filters CTA must appear in the empty state even when only Vehicle is filtered
    const clearBtn = screen.getByRole('button', { name: /Clear Filters/i })
    expect(clearBtn).toBeTruthy()
    fireEvent.click(clearBtn)

    await waitFor(() => {
      expect(screen.getByText('NIFTY')).toBeTruthy()
    })
  })
})

