import React from 'react'
import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import { resolveAlertLifecycle, computeNextExpiryOpportunity, getCanonicalLotSize } from '../renderer/src/components/Views/alerts/alertHelpers'
import { TradeExecutionMatrix } from '../renderer/src/components/Views/alerts/TradeExecutionMatrix'
import AutoAlertCard from '../renderer/src/components/Views/alerts/AutoAlertCard'

describe('RCA 2026-12-21: BANKNIFTY BEARISH LEVEL_ARMED_TRIGGER (uncontracted index spot)', () => {
  const liveBankNiftyAlert = {
    alert_id: 'aa-level-armed-trigger-banknifty-cam-l4-bear-20261221',
    alert_type: 'LEVEL_ARMED_TRIGGER',
    stage: 'IGNITED',
    symbol: 'BANKNIFTY',
    exchange: 'NFO',
    segment: 'FNO_INDEX',
    direction: 'BEARISH',
    headline: '[LIVE] BREAKDOWN IGNITED: BANKNIFTY crossed ₹63,130.8 (LTP: ₹63,121.6)',
    summary: 'Confirmed breakdown past ₹63,130.8 (Live ₹63,121.6). Causal BEARISH level setup near CAM_L4.',
    ltp: 63121.55,
    underlying_spot: 63113.5,
    trigger_level: 63130.84,
    stop_loss: 63870.9,
    tactical_sl: 63870.9,
    target_level: 61598.7,
    no_chase_boundary: 63105.39,
    strike: null,
    option_type: null,
    contract_symbol: null,
    option_premium: null,
    derivative_type: null,
    confidence: 84,
    created_at: '2026-12-21 13:30:17 IST',
    triggered_at: '2026-12-21 13:30:24 IST',
    bid_ask_spread_pct: 0.03,
    execution_friction_badge: '⚡ PRIME LIQUIDITY — TIGHT SPREAD',
    order_book_depth_imbalance: -0.1732,
    metrics: {
      spot: 63113.5,
      target_1: 61598.7,
      target_2: 60462.6,
      target_3: 58947.8,
      scrutiny: {
        status: 'APPROVED',
        score: 76,
        auditor_model: 'QUANT_FALLBACK',
        trap_risk_warning: 'Watch for sudden short-covering bounce near ₹61,598.7.',
      },
    },
    actionable_plan: {
      target: '₹61,598.7',
      target_1: '₹61,598.7',
      no_chase_boundary: '₹63,105.4',
      sizing_status: 'UNAVAILABLE_EXACT_CONTRACT',
    },
  }

  it('classifies uncontracted LEVEL_ARMED_TRIGGER as spot setup, keeps BEARISH targets below entry, and never falsely hits T1/T2/T3', () => {
    const lifecycle = resolveAlertLifecycle(liveBankNiftyAlert, {
      liveSpot: { ltp: 63121.55 },
      liveContract: null,
    })

    expect(lifecycle.isDerivative).toBe(false)
    expect(lifecycle.isOptionSell).toBe(false)
    expect(lifecycle.isBull).toBe(false)
    expect(lifecycle.isBear).toBe(true)
    expect(lifecycle.isUpwardPayoff).toBe(false)

    // Strict bearish monotonicity: SL > Entry > T1 > T2 > T3
    expect(lifecycle.levels.entry).toBeCloseTo(63130.84, 2)
    expect(lifecycle.levels.sl).toBeCloseTo(63870.9, 1)
    expect(lifecycle.levels.t1).toBeCloseTo(61598.7, 1)
    expect(lifecycle.levels.t2).toBeCloseTo(60462.6, 1)
    expect(lifecycle.levels.t3).toBeCloseTo(58947.8, 1)
    expect(lifecycle.levels.t1).toBeLessThan(lifecycle.levels.entry)
    expect(lifecycle.levels.t2).toBeLessThan(lifecycle.levels.t1)
    expect(lifecycle.levels.t3).toBeLessThan(lifecycle.levels.t2)

    // At LTP 63121.55, none of T1/T2/T3 or SL are hit!
    expect(lifecycle.isT1Hit).toBe(false)
    expect(lifecycle.isT2Hit).toBe(false)
    expect(lifecycle.isT3Hit).toBe(false)
    expect(lifecycle.isSLHit).toBe(false)
  })

  it('renders direction-aware bearish playbook copy and never shows Short Option Decay or MOONSHOT', () => {
    const lifecycle = resolveAlertLifecycle(liveBankNiftyAlert, {
      liveSpot: { ltp: 63121.55 },
      liveContract: null,
    })

    render(
      <TradeExecutionMatrix
        alert={liveBankNiftyAlert}
        levels={lifecycle.levels}
        lifecycle={lifecycle}
        isBull={lifecycle.isBull}
        isDerivative={lifecycle.isDerivative}
        currentPrice={lifecycle.currentPrice}
      />
    )

    expect(screen.queryByText(/Short Option Decay/i)).toBeNull()
    expect(screen.queryByText(/MOONSHOT/i)).toBeNull()
    expect(screen.getByText('SELL')).toBeDefined()
    expect(screen.getByText(/Max chase floor:/i)).toBeDefined()
    expect(screen.getByText(/Max downside capture on trending breakdown/i)).toBeDefined()
    expect(screen.getByText(/If price closes above/i)).toBeDefined()
  })

  it('does not mislabel QUANT_FALLBACK scrutiny as AI in AutoAlertCard header badge (standalone & embedded)', () => {
    const { unmount } = render(
      <AutoAlertCard
        alert={liveBankNiftyAlert}
        onSendTelegram={() => {}}
        onTrade={() => {}}
        onDismiss={() => {}}
      />
    )

    expect(screen.getByText(/QNT 76/i)).toBeDefined()
    expect(screen.queryByText(/🛡️ AI 76/i)).toBeNull()
    unmount()

    render(
      <AutoAlertCard
        alert={liveBankNiftyAlert}
        embedded
        onSendTelegram={() => {}}
        onTrade={() => {}}
        onDismiss={() => {}}
      />
    )
    expect(screen.getByText(/QNT 76/i)).toBeDefined()
    expect(screen.queryByText(/🛡️ AI 76/i)).toBeNull()
  })

  it('shows signed +risk% SL label on short setups and excludes LEVEL_ARMED_TRIGGER from next-expiry roll hints', () => {
    const lifecycle = resolveAlertLifecycle(liveBankNiftyAlert, {
      liveSpot: { ltp: 63121.55 },
      liveContract: null,
    })

    render(
      <TradeExecutionMatrix
        alert={liveBankNiftyAlert}
        levels={lifecycle.levels}
        lifecycle={lifecycle}
        isBull={lifecycle.isBull}
        isDerivative={lifecycle.isDerivative}
        currentPrice={lifecycle.currentPrice}
      />
    )
    expect(screen.getByText(/\+1\.2% risk/i)).toBeDefined()
    expect(computeNextExpiryOpportunity(liveBankNiftyAlert, { dte: 1, isWeekly: false })).toBeNull()
  })

  it('resolves Jan 2027+ effective-dated lot sizes for SENSEX and revised NSE stocks', () => {
    expect(getCanonicalLotSize('SENSEX', null, '2026-12-31')).toBe(20)
    expect(getCanonicalLotSize('SENSEX', null, '2027-01-07')).toBe(25)
    expect(getCanonicalLotSize('HDFCBANK', null, '2027-01-28')).toBe(750)
    expect(getCanonicalLotSize('INFY', null, '2027-01-28')).toBe(500)
    expect(getCanonicalLotSize('TCS', null, '2027-01-28')).toBe(250)
  })

  it('consumes server-authoritative alert.vm when provided', () => {
    const withVm = {
      ...liveBankNiftyAlert,
      exchange: 'NFO',
      contract_symbol: 'FAKE-SHOULD-BE-OVERRIDDEN',
      vm: {
        is_derivative: false,
        is_option_sell: false,
        payoff_direction: 'DOWN',
        intraday_cutoff_ist: '15:15',
      },
    }
    const lc = resolveAlertLifecycle(withVm, { liveSpot: { ltp: 63121.55 } })
    expect(lc.isDerivative).toBe(false)
    expect(lc.isOptionSell).toBe(false)
    expect(lc.horizonInfo.etaLabel).toContain('15:15')
  })

  it('handles contaminated option_premium equal to spot LTP without inferring Short Option Sell', () => {
    const contaminated = {
      ...liveBankNiftyAlert,
      option_premium: 63121.55,
    }
    const lifecycle = resolveAlertLifecycle(contaminated, {
      liveSpot: { ltp: 63121.55 },
    })

    expect(lifecycle.isDerivative).toBe(false)
    expect(lifecycle.isOptionSell).toBe(false)
    expect(lifecycle.isT1Hit).toBe(false)
    expect(lifecycle.isT2Hit).toBe(false)
    expect(lifecycle.isT3Hit).toBe(false)
  })
})
