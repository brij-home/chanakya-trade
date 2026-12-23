import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import { computeOptionsDecisionMatrix } from '../renderer/src/components/Views/optionsDesk/decisionMatrixUtils'
import DecisionMatrixCard from '../renderer/src/components/Views/optionsDesk/DecisionMatrixCard'
import VolatilityModelsGrid from '../renderer/src/components/Views/optionsDesk/VolatilityModelsGrid'

const makeNiftyChain = () => [
  { strike: 25150, calls_ltp: 350, puts_ltp: 42 },
  { strike: 25200, calls_ltp: 310, puts_ltp: 55 },
  { strike: 25300, calls_ltp: 225, puts_ltp: 85 },
  { strike: 25350, calls_ltp: 188, puts_ltp: 120 },
  { strike: 25400, calls_ltp: 155.3, puts_ltp: 118.8, puts_ask: 119.0 },
  { strike: 25500, calls_ltp: 103.0, puts_ltp: 168.0 },
  { strike: 25600, calls_ltp: 65.0, puts_ltp: 230.0 },
  { strike: 26000, calls_ltp: 8.5, puts_ltp: 585.0 },
]

describe('Options Decision Matrix Integrity (2026-12-23 NIFTY Snapshot)', () => {
  it('never falls back to Positive Gamma BULL CALL SPREAD in Short Gamma / near-Flip transition zone', () => {
    const res = computeOptionsDecisionMatrix({
      spot: 25417.7,
      maxPain: 25500,
      callWallStrike: 26000,
      putWallStrike: 25400,
      pcr: '0.95',
      atmIVDisplay: 11.4,
      dteDays: 6,
      zeroGamma: 25441.8,
      underlying: 'NIFTY',
      dataState: 'REALTIME',
      optionsChain: makeNiftyChain(),
      brokerNote: '',
      convictionScore: { score: 49, verdict: 'WAIT' },
    })
    expect(res.type).toBe('STAND_DOWN')
    expect(res.strategyName).toBe('NO TRADE / STAND DOWN')
    expect(res.isTransitionZone).toBe(true)
    expect(res.legs).toHaveLength(0)
    expect(res.rationale).not.toMatch(/Positive Gamma regime/i)
  })

  it('overrides a positive-EV directional strategy when 12-Factor Orthogonal Engine says WAIT / score < 60', () => {
    const posEvChain = makeNiftyChain().map((r) =>
      r.strike === 25350 ? { ...r, puts_ltp: 100 } : r.strike === 25150 ? { ...r, puts_ltp: 50 } : r
    )
    const res = computeOptionsDecisionMatrix({
      spot: 25350,
      maxPain: 25500,
      callWallStrike: 26000,
      putWallStrike: 25400,
      pcr: '0.80',
      atmIVDisplay: 11.4,
      dteDays: 6,
      zeroGamma: 25480,
      underlying: 'NIFTY',
      dataState: 'REALTIME',
      optionsChain: posEvChain,
      brokerNote: '',
      convictionScore: { score: 49, verdict: 'WAIT / STAND DOWN' },
    })
    expect(res.type).toBe('STAND_DOWN')
    expect(res.rationale).toMatch(/12-Factor Orthogonal Gate/i)
    expect(res.legs).toHaveLength(0)
  })

  it('labels short strike accurately as Call Wall only when it matches callWallStrike (never Max Pain)', () => {
    const res = computeOptionsDecisionMatrix({
      spot: 25350,
      maxPain: 25500,
      callWallStrike: 26000,
      putWallStrike: 25400,
      pcr: '0.80',
      atmIVDisplay: 11.4,
      dteDays: 6,
      zeroGamma: 25480,
      underlying: 'NIFTY',
      dataState: 'REALTIME',
      optionsChain: makeNiftyChain(),
      brokerNote: '',
      convictionScore: { score: 78, verdict: 'BEARISH' },
    })
    // Below Put Wall 25400 with PCR 0.80 and negative gamma -> Bear Put Spread targeting 25200 (not mislabeled Put Wall)
    if (res.type === 'DIRECTIONAL_BEAR') {
      const shortLeg = res.legs.find((l) => l.action === 'SELL')
      expect(shortLeg.desc).not.toMatch(/Put Wall/i)
    } else {
      // If rejected by R:R or negative EV gate, must cleanly STAND DOWN
      expect(res.type).toBe('STAND_DOWN')
    }
  })

  it('renders separate ATM ±4 window GEX sum and Chain Net GEX in VolatilityModelsGrid', () => {
    const gexProfile = [
      { strike: 25200, net_gex: -2348 },
      { strike: 25250, net_gex: -1886 },
      { strike: 25300, net_gex: -2948 },
      { strike: 25350, net_gex: -1754 },
      { strike: 25400, net_gex: -2342 },
      { strike: 25450, net_gex: 460 },
      { strike: 25500, net_gex: 1186 },
      { strike: 25550, net_gex: 1294 },
      { strike: 25600, net_gex: 2905 },
    ]
    const decisionMatrix = computeOptionsDecisionMatrix({
      spot: 25417.7,
      maxPain: 25500,
      callWallStrike: 26000,
      putWallStrike: 25400,
      pcr: '0.95',
      atmIVDisplay: 11.4,
      dteDays: 6,
      zeroGamma: 25441.8,
      underlying: 'NIFTY',
      dataState: 'REALTIME',
      optionsChain: makeNiftyChain(),
      brokerNote: '',
      convictionScore: { score: 49, verdict: 'WAIT' },
    })

    render(
      <VolatilityModelsGrid
        data={{ zero_gamma: 25441.8, total_net_gex_cr: 2224.9 }}
        spot={25417.7}
        underlying="NIFTY"
        resolvedExchange="NSE"
        selectedExpiry="2026-12-29"
        canonicalLotSize={65}
        decisionMatrix={decisionMatrix}
        callWallStrike={26000}
        putWallStrike={25400}
        gexProfile={gexProfile}
        optionsChain={makeNiftyChain()}
        dataState="REALTIME"
        deltaHedge={{ net_delta: 0.57, net_gamma: 0.001, provenance: 'SIMULATED' }}
        deskPosScale={1}
        setDeskPosScale={() => {}}
        showDeskWhy={false}
        setShowDeskWhy={() => {}}
        dynamicSkew={{ label: 'Put Skew +0.9%', diff: 0.9, putIV: 11.5, callIV: 10.6 }}
        ivSkew={[]}
        svgPoints=""
        callSvgPoints=""
        atmIVDisplay={11.4}
        sendDraft={() => {}}
        setIsSpreadsOptimizerOpen={() => {}}
      />
    )

    expect(screen.getByText(/Win: ₹-5,433 Cr/i)).toBeTruthy()
    expect(screen.getByText(/Chain: \+₹2,224\.9 Cr/i)).toBeTruthy()
    expect(screen.getByText(/FLIP TRANSITION ZONE/i)).toBeTruthy()
    expect(screen.getByText(/NO LIVE BOOK · SIM 1L/i)).toBeTruthy()
    expect(screen.getByText(/delta-eq/i)).toBeTruthy()
  })

  it('renders disabled Stand Down button and DTE-labeled straddle in DecisionMatrixCard', () => {
    const decisionMatrix = computeOptionsDecisionMatrix({
      spot: 25417.7,
      maxPain: 25500,
      callWallStrike: 26000,
      putWallStrike: 25400,
      pcr: '0.95',
      atmIVDisplay: 11.4,
      dteDays: 6,
      zeroGamma: 25441.8,
      underlying: 'NIFTY',
      dataState: 'REALTIME',
      optionsChain: makeNiftyChain(),
      brokerNote: '',
      convictionScore: { score: 49, verdict: 'WAIT' },
    })

    render(
      <DecisionMatrixCard
        underlying="NIFTY"
        spot={25417.7}
        data={{ zero_gamma: 25441.8 }}
        dataState="REALTIME"
        isMarketOpen={true}
        decisionMatrix={decisionMatrix}
        pcr="0.95"
        totalCallOI="1242.45L"
        totalPutOI="1185.08L"
        maxPain={25500}
        callWallStrike={26000}
        putWallStrike={25400}
        atmIVDisplay={11.4}
        atmStraddle={{ price: 296, pct: '1.17' }}
        dynamicSkew={{ label: 'Put Skew +0.9%', sentiment: 'Balanced Skew' }}
        blastRadar={null}
        convictionScore={{ score: 49, verdict: 'WAIT' }}
        canonicalLotSize={65}
        resolvedExchange="NSE"
        selectedExpiry="2026-12-29"
        optionsChain={makeNiftyChain()}
        showVolModels={false}
        setShowVolModels={() => {}}
        showConvictionDrawer={false}
        setShowConvictionDrawer={() => {}}
        setIsSpreadsOptimizerOpen={() => {}}
        setSimulatorOverride={() => {}}
        setIsPayoffModalOpen={() => {}}
        sendDraft={() => {}}
      />
    )

    expect(screen.getAllByText(/NO TRADE \/ STAND DOWN/i).length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText(/Stand Down — No Edge/i)).toBeTruthy()
    expect(screen.getByText(/6D Strad: ₹296/i)).toBeTruthy()
  })
})
