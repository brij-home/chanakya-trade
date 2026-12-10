import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react'
import LiveRadarView from '../renderer/src/components/Views/LiveRadarView'
import DepthRadarPanel from '../renderer/src/components/Views/liveRadar/DepthRadarPanel'
import DepthLadderWidget from '../renderer/src/components/Widgets/DepthLadderWidget'
import { useChatStore } from '../renderer/src/store/chatStore'
import { deriveSentinelIntel } from '../renderer/src/utils/sentinelIntel'

const mockRadarData = {
  status: 'ok',
  segment: 'ALL',
  discovery_profile: 'FNO_ONLY',
  fno_only: true,
  count: 3,
  data: [
    {
      symbol: 'NIFTY',
      segment: 'INDEX_FNO',
      ltp: 22850.0,
      spread: 0.5,
      spread_bps: 0.2,
      spread_status: 'TIGHT',
      total_bid_qty: 45000,
      total_ask_qty: 18000,
      bid_notional_cr: 10.28,
      ask_notional_cr: 4.11,
      notional_ratio: 2.5,
      obi: 0.43,
      obi_pct: 43.0,
      micro_price: 22851.2,
      micro_skew_bps: 0.5,
      has_resting_wall: true,
      wall_side: 'BID',
      wall_price: 22840.0,
      wall_qty: 32000,
      wall_ratio: 3.2,
      iceberg_detected: false,
      iceberg_side: null,
      iceberg_price: null,
      decision_intel: {
        bias: 'BULLISH',
        badge: '🛡️ BULLISH DEMAND FLOOR',
        tag: 'WALL BID (3.2x)',
        headline: 'Resting Buy Floor @ ₹22,840.00 (3.2x depth)',
        meaning: 'Institutional demand absorbing sell volume.',
        decision: 'FAVOR CALLS / LONGS: Anchor Invalidation Stop-Loss below ₹22,840.',
      },
      bids: [{ price: 22850.0, quantity: 1500, orders: 12 }],
      asks: [{ price: 22850.5, quantity: 900, orders: 8 }],
      provenance: 'LIVE_STREAM_L2',
      updated_at: '16:40:00',
    },
    {
      symbol: 'RELIANCE',
      segment: 'STOCK_FNO',
      ltp: 2950.0,
      spread: 0.25,
      spread_bps: 0.8,
      spread_status: 'TIGHT',
      total_bid_qty: 62000,
      total_ask_qty: 15000,
      bid_notional_cr: 18.29,
      ask_notional_cr: 4.42,
      notional_ratio: 4.14,
      obi: 0.61,
      obi_pct: 61.0,
      micro_price: 2950.8,
      micro_skew_bps: 2.7,
      has_resting_wall: false,
      wall_side: null,
      wall_price: null,
      wall_ratio: 1.0,
      iceberg_detected: false,
      iceberg_side: null,
      iceberg_price: null,
      decision_intel: {
        bias: 'BULLISH',
        badge: '🟢 AGGRESSIVE BUY PRESSURE',
        tag: 'OBI +61%',
        headline: 'Buyers Stacking Bids (+61.0% OBI)',
        meaning: 'Bids heavily dominate asks across top 5 depth levels.',
        decision: 'FAVOR LONGS / MOMENTUM: Breakout probability elevated.',
      },
      bids: [{ price: 2950.0, quantity: 5000, orders: 24 }],
      asks: [{ price: 2950.25, quantity: 1200, orders: 9 }],
      provenance: 'LIVE_BROKER_L2',
      updated_at: '16:40:00',
    },
    {
      symbol: 'INFY',
      segment: 'STOCK_FNO',
      ltp: 1820.0,
      spread: 0.5,
      spread_bps: 2.7,
      spread_status: 'MODERATE',
      total_bid_qty: 12000,
      total_ask_qty: 38000,
      bid_notional_cr: 2.18,
      ask_notional_cr: 6.91,
      notional_ratio: 0.32,
      obi: -0.52,
      obi_pct: -52.0,
      micro_price: 1819.2,
      micro_skew_bps: -4.4,
      has_resting_wall: true,
      wall_side: 'ASK',
      wall_price: 1825.0,
      wall_qty: 24000,
      wall_ratio: 3.5,
      iceberg_detected: false,
      iceberg_side: null,
      iceberg_price: null,
      decision_intel: {
        bias: 'BEARISH',
        badge: '🏰 BEARISH SUPPLY CEILING',
        tag: 'WALL ASK (3.5x)',
        headline: 'Resting Sell Wall @ ₹1,825.00 (3.5x depth)',
        meaning: 'Heavy institutional limit sell orders clustered.',
        decision: 'FAVOR PUTS / SHORTS: Take profit on calls.',
      },
      bids: [{ price: 1820.0, quantity: 800, orders: 5 }],
      asks: [{ price: 1820.5, quantity: 3200, orders: 18 }],
      provenance: 'LIVE_BROKER_L2',
      updated_at: '16:40:00',
    },
  ],
}

const mockFocusData = {
  status: 'ok',
  data: {
    provenance: 'LIVE_FYERS_SCREENER_V3',
    as_of: '2026-12-02 14:15:00 IST',
    discovery_profile: 'FNO_ONLY',
    bullish_count: 14,
    bearish_count: 11,
    active_fno_count: 218,
    total_candidates: 2,
    near_expiries: { fw002: '29 Dec 26' },
    buckets: {
      intraday_movers: ['SWIGGY', 'PAYTM'],
      derivatives_oi_leaders: ['SWIGGY'],
      coiling_near_pivot: ['PAYTM'],
      options_hot_contracts: ['NSE:NIFTY26DEC24500CE'],
    },
    top_candidates: [
      {
        symbol: 'SWIGGY',
        asset_class: 'FNO_STOCK',
        direction: 'BULLISH',
        score: 28.4,
        ltp: 452.5,
        vwap: 446.0,
        day_chg_pct: 7.75,
        chg_5m_pct: 1.4,
        chg_15m_pct: 2.1,
        vol_chg_pct: 185.0,
        turnover_cr: 1261.6,
        fut_oi_bias: 'LONG_BUILDUP',
        fut_oi_chg_pct: 12.5,
        opt_flow_bias: 'CALL_SHORT_COV',
        matched_screens: ['TOP_GAINER', 'SPURT_5M', 'FUT_LONG_OI'],
      },
      {
        symbol: 'PAYTM',
        asset_class: 'FNO_STOCK',
        direction: 'BEARISH',
        score: 21.1,
        ltp: 810.0,
        vwap: 825.0,
        day_chg_pct: -4.6,
        chg_5m_pct: -0.9,
        chg_15m_pct: -1.5,
        vol_chg_pct: 120.0,
        turnover_cr: 940.0,
        fut_oi_bias: 'SHORT_BUILDUP',
        fut_oi_chg_pct: 9.2,
        opt_flow_bias: 'PUT_SHORT_COV',
        opt_flow_detail: 'PAYTM26DEC800PE · OI -18.5% · LTP +42.0%',
        fut_opt_divergence: '',
        matched_screens: ['TOP_LOSER', 'MOST_ACTIVE'],
      },
    ],
  },
}

describe('LiveRadarView — Screener v3, L2 Depth Radar & Honest Regime Integration', () => {
  beforeEach(() => {
    useChatStore.setState({ port: 8765, sidecarError: null, activeView: 'live_radar' })
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url) => {
        const urlStr = String(url)
        if (urlStr.includes('/api/fyers/screeners/focus')) {
          return Promise.resolve({ ok: true, json: async () => mockFocusData })
        }
        if (urlStr.includes('/api/market/depth-radar')) {
          return Promise.resolve({ ok: true, json: async () => mockRadarData })
        }
        if (urlStr.includes('/api/market/order-book/')) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              status: 'ok',
              data: {
                symbol: 'RELIANCE',
                ltp: 2950.0,
                spread: 0.25,
                bids: [{ price: 2950.0, quantity: 5000, orders: 24 }],
                asks: [{ price: 2950.25, quantity: 1200, orders: 9 }],
                obi_weighted: 0.61,
                provenance: 'LIVE_BROKER_L2',
              },
            }),
          })
        }
        if (urlStr.includes('/api/market/dynamics')) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              status: 'DEGRADED',
              current_phase: 'MORNING_INSTITUTIONAL_EXPANSION',
              volatility_regime: 'UNKNOWN',
              india_vix: null,
              schedule: {
                squareoff_cutoff: '15:15 IST',
                derivative_close: '15:40 IST',
                cash_close: '15:30 IST',
              },
              sample_index_calibration: {
                symbol: 'NIFTY',
                mandate: 'POUNCE_MOMENTUM',
                preferred_vehicle: 'NAKED_OPTION_BUY',
                is_breakout_allowed: true,
              },
            }),
          })
        }
        if (urlStr.includes('/api/mode')) {
          return Promise.resolve({
            ok: true,
            json: async () => ({ mode: 'PAPER', discovery_policy: { profile: 'FNO_ONLY', fno_only: true } }),
          })
        }
        if (urlStr.includes('/skills/quant/armed-radar')) {
          return Promise.resolve({
            ok: true,
            json: async () => ({ status: 'ok', data: { items: [] } }),
          })
        }
        if (urlStr.includes('/api/market/event-shield')) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              status: 'ok',
              fno_ban_overview: {
                provenance: 'NSE_OFFICIAL',
                banned_symbols: ['APLAPOLLO'],
                mwpl_limits_count: 218,
              },
              participant_oi: {
                status: 'AVAILABLE',
                market_bias: 'BULLISH',
                fii_index_long_ratio: 0.42,
              },
            }),
          })
        }
        if (urlStr.includes('/api/market/feed-watchdog')) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              status: 'STANDBY_UNAVAILABLE',
              primary_provider: 'fyers',
              standby_provider: null,
            }),
          })
        }
        return Promise.resolve({
          ok: true,
          json: async () => ({
            active_total: 10,
            slots: [],
            schedule: { cash_close: '15:30 IST', derivative_close: '15:40 IST' },
          }),
        })
      })
    )
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('renders full-page Screener v3 Explorer with buckets, filters, sorting, and actions', async () => {
    const handleOpenOrder = vi.fn()
    render(<LiveRadarView onOpenOrderTicket={handleOpenOrder} />)

    await waitFor(() => {
      expect(screen.getByText('SWIGGY')).toBeInTheDocument()
      expect(screen.getByText('PAYTM')).toBeInTheDocument()
    })

    // Human-readable OI bias badges & metadata instead of cryptic codes
    expect(screen.getByText('Long Buildup')).toBeInTheDocument()
    expect(screen.getByText('Short Buildup')).toBeInTheDocument()
    expect(screen.getByText('Call Short Cov')).toHaveAttribute('title', expect.stringMatching(/BULLISH/i))
    expect(screen.getByText('Put Short Cov')).toHaveAttribute('title', expect.stringMatching(/BEARISH/i))

    // Hovering option flow badge opens instant popover with strike OI/LTP detail
    const putCovBadge = screen.getByText('Put Short Cov')
    fireEvent.mouseEnter(putCovBadge)
    expect(screen.getByRole('tooltip')).toHaveTextContent('PAYTM26DEC800PE · OI -18.5% · LTP +42.0%')
    fireEvent.mouseLeave(putCovBadge)
    expect(screen.getByText(/29 Dec 26/i)).toBeInTheDocument()
    expect(screen.getByText(/VIX: UNAVAILABLE/i)).toBeInTheDocument()

    // Filter by Bearish
    fireEvent.click(screen.getByRole('button', { name: /Bearish/i }))
    expect(screen.getByText('PAYTM')).toBeInTheDocument()
    expect(screen.queryByText('SWIGGY')).not.toBeInTheDocument()

    // Reset back to All Bias and stage order
    fireEvent.click(screen.getByRole('button', { name: /All Bias/i }))
    const orderBtns = screen.getAllByRole('button', { name: /^Order$/i })
    fireEvent.click(orderBtns[0])
    expect(handleOpenOrder).toHaveBeenCalledWith(
      expect.objectContaining({ symbol: 'SWIGGY', side: 'BUY' })
    )
  })

  it('renders L2 Depth & DOM tab and displays sortable L2 metrics', async () => {
    const handleOpenOrder = vi.fn()
    render(<LiveRadarView onOpenOrderTicket={handleOpenOrder} />)

    fireEvent.click(screen.getByTestId('live-tab-depth'))

    await waitFor(() => {
      expect(screen.getByText(/Institutional L2 Market Depth Radar/i)).toBeInTheDocument()
      expect(screen.getByText('RELIANCE')).toBeInTheDocument()
      expect(screen.getByText('INFY')).toBeInTheDocument()
    })

    expect(screen.getByText('+61%')).toBeInTheDocument()
    expect(screen.getByText('-52%')).toBeInTheDocument()

    const searchInput = screen.getByPlaceholderText(/Search symbol/i)
    fireEvent.change(searchInput, { target: { value: 'INFY' } })
    expect(screen.getByText('INFY')).toBeInTheDocument()
    expect(screen.queryByText('RELIANCE')).not.toBeInTheDocument()

    fireEvent.change(searchInput, { target: { value: '' } })
    const stageButtons = screen.getAllByRole('button', { name: /^Stage$/i })
    fireEvent.click(stageButtons[0])
    expect(handleOpenOrder).toHaveBeenCalledWith(expect.objectContaining({ symbol: expect.any(String) }))
  })

  it('toggles Active Inspector dock and expands table to full-width when collapsed', async () => {
    localStorage.clear()
    render(<LiveRadarView onOpenOrderTicket={vi.fn()} />)

    fireEvent.click(screen.getByTestId('live-tab-depth'))
    await waitFor(() => {
      expect(screen.getByText(/Institutional L2 Market Depth Radar/i)).toBeInTheDocument()
    })

    expect(screen.queryByText('ACTIVE INSPECTOR')).not.toBeInTheDocument()
    expect(screen.getByText(/Inspector: Hidden/i)).toBeInTheDocument()

    fireEvent.click(screen.getByTestId('inspect-dom-RELIANCE'))
    expect(screen.getByText('ACTIVE INSPECTOR')).toBeInTheDocument()
    expect(screen.getByText(/Inspector: Docked/i)).toBeInTheDocument()
    await act(async () => {
      await Promise.resolve()
    })

    fireEvent.click(screen.getByTestId('close-radar-inspector'))
    expect(screen.queryByText('ACTIVE INSPECTOR')).not.toBeInTheDocument()

    fireEvent.click(screen.getByTestId('toggle-radar-inspector'))
    expect(screen.getByText('ACTIVE INSPECTOR')).toBeInTheDocument()
    await act(async () => {
      await Promise.resolve()
    })
  })

  it('isolates Sentinel hover card to column with solid opaque portal', async () => {
    render(<LiveRadarView />)

    fireEvent.click(screen.getByTestId('live-tab-depth'))
    await waitFor(() => {
      expect(screen.getByText(/Institutional L2 Market Depth Radar/i)).toBeInTheDocument()
      expect(document.querySelectorAll('td.group\\/sentinel').length).toBeGreaterThan(0)
    })

    const sentinelCells = document.querySelectorAll('td.group\\/sentinel')
    expect(screen.queryByTestId('sentinel-portal-card')).not.toBeInTheDocument()

    fireEvent.mouseEnter(sentinelCells[0])
    const portalCard = screen.getByTestId('sentinel-portal-card')
    expect(portalCard).toBeInTheDocument()
    expect(portalCard.style.position).toBe('fixed')
    expect(portalCard.style.backgroundColor).toBe('rgb(13, 21, 39)')
    expect(screen.getByText(/Trading Decision Blueprint:/i)).toBeInTheDocument()

    fireEvent.mouseLeave(sentinelCells[0])
    expect(screen.queryByTestId('sentinel-portal-card')).not.toBeInTheDocument()
  })

  it('renders Regime & Armed Radar tab with honest UNAVAILABLE VIX when null', async () => {
    render(<LiveRadarView />)

    fireEvent.click(screen.getByTestId('live-tab-regime'))
    await waitFor(() => {
      expect(screen.getByText(/Intraday Market Dynamics Governor/i)).toBeInTheDocument()
      expect(screen.getAllByText('UNAVAILABLE').length).toBeGreaterThan(0)
      expect(screen.queryByText('14.00')).not.toBeInTheDocument()
      expect(screen.getByText(/NSE Official Exchange Shield/i)).toBeInTheDocument()
      expect(screen.getByText(/APLAPOLLO/i)).toBeInTheDocument()
      expect(screen.getByText(/Cross-Feed Watchdog/i)).toBeInTheDocument()
      expect(screen.getByText(/STANDBY_UNAVAILABLE/i)).toBeInTheDocument()
    })
  })

  it('distinguishes PENDING_TBT / WS_L1 and DATA_SOCKET_5L slots honestly without fake L3 labels', async () => {
    const pendingIntel = deriveSentinelIntel({
      symbol: 'NSE:BIOCON26DECFUT',
      depth_source: 'WS_L1',
      is_stale: true,
      last_packet_age_seconds: null,
      obi_50: 0,
    })
    expect(pendingIntel.bias).toBe('PENDING')
    expect(pendingIntel.badge).toContain('AWAITING L3 TBT')

    const proxyIntel = deriveSentinelIntel({
      symbol: 'NSE:MCX26DECFUT',
      depth_source: 'DATA_SOCKET_5L',
      is_stale: false,
      last_packet_age_seconds: 6.0,
      obi_50: -0.37,
    })
    expect(proxyIntel.bias).toBe('L2_PROXY')
    expect(proxyIntel.badge).toContain('L2 5-DEPTH PROXY')

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url) => {
        const urlStr = String(url)
        if (urlStr.includes('/api/fyers/tbt-status')) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              status: 'ok',
              data: {
                active_total: 2,
                schedule: { cash_close: '15:30 IST', derivative_close: '15:45 IST' },
                slots: [
                  {
                    slot_number: 1,
                    symbol: 'NSE:BIOCON26DECFUT',
                    role: 'DYNAMIC_SCOUT',
                    duration_seconds: 10,
                    last_packet_age_seconds: null,
                    is_stale: true,
                    depth_source: 'WS_L1',
                    ltp: 388.8,
                    obi_50: 0.0,
                  },
                  {
                    slot_number: 2,
                    symbol: 'NSE:MCX26DECFUT',
                    role: 'DYNAMIC_SCOUT',
                    duration_seconds: 10,
                    last_packet_age_seconds: 6.0,
                    is_stale: false,
                    depth_source: 'DATA_SOCKET_5L',
                    ltp: 4082.0,
                    obi_50: -0.37,
                  },
                ],
              },
            }),
          })
        }
        return Promise.resolve({ ok: true, json: async () => mockFocusData })
      })
    )

    render(<LiveRadarView />)
    fireEvent.click(screen.getByTestId('live-tab-tbt'))
    await waitFor(() => {
      expect(screen.getByText('NSE:BIOCON26DECFUT')).toBeInTheDocument()
      expect(screen.getByText('Awaiting')).toBeInTheDocument()
      expect(screen.getByText('5L · 6s')).toBeInTheDocument()
      expect(screen.getByText('5L: -0.37')).toBeInTheDocument()
      expect(screen.queryByText(/BALANCED AUCTION/i)).not.toBeInTheDocument()
    })
  })

  it('surfaces explicit retry error state in DepthRadarPanel when depth-radar times out or fails', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn((url) => {
        const urlStr = String(url)
        if (urlStr.includes('/api/market/depth-radar')) {
          return Promise.reject(new DOMException('signal timed out', 'TimeoutError'))
        }
        return Promise.resolve({ ok: true, json: async () => mockFocusData })
      })
    )

    render(<LiveRadarView />)
    fireEvent.click(screen.getByTestId('live-tab-depth'))

    await waitFor(() => {
      expect(screen.getByText(/Depth radar request timed out/i)).toBeInTheDocument()
      expect(screen.getByRole('button', { name: /Retry Depth Radar/i })).toBeInTheDocument()
    })
  })

  it('DepthLadderWidget preserves BSE prefix and renders honest empty-book state', async () => {
    const requestedUrls = []
    vi.stubGlobal(
      'fetch',
      vi.fn((url) => {
        requestedUrls.push(String(url))
        return Promise.resolve({
          ok: true,
          json: async () => ({
            status: 'ok',
            data: {
              symbol: 'BSE:SENSEX26DECFUT',
              ltp: 84430.0,
              spread: 0.0,
              bids: [],
              asks: [],
              provenance: 'LIVE_STREAM_L1',
            },
          }),
        })
      })
    )

    render(<DepthLadderWidget symbol="BSE:SENSEX26DECFUT" />)

    await waitFor(() => {
      expect(screen.getByText('BSE:SENSEX26DECFUT')).toBeInTheDocument()
      expect(screen.getByText(/No L2 depth levels available yet/i)).toBeInTheDocument()
    })
    expect(requestedUrls.some((u) => u.includes('BSE%3ASENSEX26DECFUT'))).toBe(true)
  })

  it('renders EOD settlement snapshot notice and neutralizes wall pills when exchange is closed', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          status: 'ok',
          segment: 'INDICES',
          count: 1,
          data: [
            {
              symbol: 'BSE:SENSEX26DECFUT',
              segment: 'INDEX_FUT',
              is_market_open: false,
              depth_tier: 'L2_5',
              ltp: 84282.1,
              spread: 4.0,
              spread_bps: 0.5,
              spread_status: 'TIGHT',
              total_bid_qty: 160,
              total_ask_qty: 2040,
              bid_notional_cr: 1.35,
              ask_notional_cr: 17.19,
              notional_ratio: 0.08,
              obi: -0.643,
              obi_pct: -64.3,
              micro_price: 84281.2,
              micro_skew_bps: -0.1,
              has_resting_wall: true,
              wall_side: 'ASK',
              wall_price: 84290.0,
              wall_ratio: 4.5,
              decision_intel: {
                bias: 'NEUTRAL',
                badge: '🕰️ EOD SETTLEMENT SNAPSHOT',
                tag: 'MARKET CLOSED',
                headline: 'Frozen Closing Book (Bid ₹1.35Cr / Ask ₹17.19Cr)',
                meaning: 'Closing-auction resting orders.',
                decision: 'MARKET CLOSED: Wait for next live session.',
              },
              bids: [{ price: 84280.0, quantity: 160, orders: 1 }],
              asks: [{ price: 84284.0, quantity: 2040, orders: 1 }],
              provenance: 'EOD_SETTLEMENT',
              updated_at: '17:20:00',
            },
          ],
        }),
      })
    )

    render(<DepthRadarPanel isEvening={true} discoveryPolicy="FNO_ONLY" />)

    await waitFor(() => {
      expect(screen.getByText(/Showing EOD closing settlement snapshots/i)).toBeInTheDocument()
      expect(screen.getByText('L2-5')).toBeInTheDocument()
      expect(screen.getByText(/Switch to MCX Live/)).toBeInTheDocument()
      expect(screen.queryByText(/🛡️ WALL/)).not.toBeInTheDocument()
    })
  })
})
