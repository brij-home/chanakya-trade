import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor, cleanup } from '@testing-library/react'
import QuantRadarPanel from '../renderer/src/components/Views/QuantRadarPanel'
import { useChatStore } from '../renderer/src/store/chatStore'

describe('QuantRadarPanel UI Tests', () => {
  beforeEach(() => {
    useChatStore.setState({ port: 8765, sidecarError: null })
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('renders readiness, armed radar, multi-profile tournament, and honest IV unavailable state', async () => {
    global.fetch = vi.fn().mockImplementation((url) => {
      const s = String(url)
      if (s.includes('/skills/quant/readiness')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              status: 'ok',
              data: {
                execution_safety: { trading_mode: 'PAPER', live_orders_blocked: true },
                discovery_policy: { profile: 'FNO_PRIORITY', fno_only: false },
                broker_and_feed: { fyers_token: { fresh_since_0630_ist: true } },
                calibration_and_research: { meta_model_status: 'CALIBRATED', meta_model_samples: 17159, meta_model_oos_brier: 0.1398 },
                open_gaps: ['IV daily surface depth < 20 sessions'],
              },
            }),
        })
      }
      if (s.includes('/skills/quant/armed-radar')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              status: 'ok',
              data: {
                items: [
                  {
                    symbol: 'NIFTY',
                    stage: 'ARMED',
                    direction: 'BULLISH',
                    anchor_name: 'PDH',
                    anchor_price: 25100,
                    distance_atr: 0.21,
                    tbt_scout_promoted: true,
                  },
                ],
              },
            }),
        })
      }
      if (s.includes('/skills/quant/tournament')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              status: 'ok',
              data: {
                status: 'COMPLETED',
                profiles: {
                  FUTURES_15M_SWING: {
                    detectors: {
                      LEVEL_ARMED_TRIGGER: { trades: 120, win_rate_pct: 42.5, net_expectancy_r: 0.22, governance: 'PROMOTED_SHADOW' },
                    },
                  },
                },
              },
            }),
        })
      }
      if (s.includes('/skills/quant/meta-labeler')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ status: 'ok', data: { model_status: 'CALIBRATED', model: { sample_count: 17159, oos_brier_score: 0.1398 } } }),
        })
      }
      if (s.includes('/skills/quant/iv-surface/')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ status: 'ok', data: { status: 'AVAILABLE', atm_iv_30d: 14.5, iv_rank: null, vrp: 1.9, skew_25d: 0.08 } }),
        })
      }
      if (s.includes('/skills/quant/cas-regime/')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ status: 'ok', data: { segment_close: '15:40:00', entry_cutoff: '15:15:00', allow_new_entry: true, is_cas_dispersion_window: false } }),
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ status: 'ok', data: { wins: 3, losses: 1, net_r: 2.4, why_top_driver: 'OPEN_DRIVE' } }),
      })
    })

    render(<QuantRadarPanel />)

    await waitFor(() => {
      expect(screen.getByText('MODE: PAPER')).toBeInTheDocument()
      expect(screen.getByText('SCOPE: FNO_PRIORITY')).toBeInTheDocument()
      expect(screen.getByText('IVR UNAVAILABLE')).toBeInTheDocument()
      expect(screen.getAllByText('NIFTY').length).toBeGreaterThanOrEqual(2)
      expect(screen.getByText('PROMOTED_SHADOW')).toBeInTheDocument()
      expect(screen.getByText(/IV daily surface depth < 20 sessions/)).toBeInTheDocument()
    })
  })

  it('progressively renders fast cards even while slow endpoints time out or fail', async () => {
    global.fetch = vi.fn().mockImplementation((url) => {
      const s = String(url)
      if (s.includes('/skills/quant/readiness')) {
        return Promise.resolve({ ok: false, status: 504 })
      }
      if (s.includes('/skills/quant/meta-labeler')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              status: 'ok',
              data: { model_status: 'CALIBRATED', model: { sample_count: 21904, oos_brier_score: 0.2248 } },
            }),
        })
      }
      if (s.includes('/skills/quant/tournament')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              status: 'ok',
              data: {
                status: 'COMPLETED',
                profiles: {
                  OPTIONS_ATM_EQUIVALENT: {
                    detectors: {
                      LEVEL_ARMED_TRIGGER: { trades: 337, win_rate_pct: 47.48, net_expectancy_r: 0.0506, governance: 'PROMOTED_SHADOW' },
                      BAD_SETUP: { trades: 45, win_rate_pct: 22.0, net_expectancy_r: -0.35, governance: 'SHADOW_QUARANTINE' },
                    },
                  },
                },
              },
            }),
        })
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ status: 'ok', data: {} }) })
    })

    render(<QuantRadarPanel />)

    await waitFor(() => {
      expect(screen.getByText(/21904 OOS/)).toBeInTheDocument()
      expect(screen.getByText('PROMOTED_SHADOW')).toBeInTheDocument()
      const qChip = screen.getByText('SHADOW_QUARANTINE')
      expect(qChip).toBeInTheDocument()
      expect(qChip.style.color).toContain('--color-loss')
      expect(screen.getByRole('status')).toHaveTextContent(/readiness: API 504/i)
    })
  })

  it('renders adaptive regime posteriors, payoff matrix depth, bandit weights, and shadow ablation', async () => {
    global.fetch = vi.fn().mockImplementation((url) => {
      const s = String(url)
      if (s.includes('/skills/quant/readiness')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              status: 'ok',
              data: {
                execution_safety: { trading_mode: 'PAPER', live_orders_blocked: true },
                discovery_policy: { profile: 'FNO_ONLY', fno_only: true },
                broker_and_feed: { fyers_token: { fresh_since_0630_ist: true } },
                calibration_and_research: {
                  option_payoff_matrix_max_trades: 18,
                  option_payoff_matrix_calibrated: false,
                },
                open_gaps: [],
              },
            }),
        })
      }
      if (s.includes('/skills/quant/meta-labeler')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              status: 'ok',
              data: {
                model_status: 'CALIBRATED',
                model_family: 'gbdt_isotonic_conformal',
                linear_baseline_oos_brier: 0.2234,
                conformal_q_global: 0.14,
                model: { sample_count: 17826, oos_brier_score: 0.2217 },
              },
            }),
        })
      }
      if (s.includes('/skills/quant/tournament')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              status: 'ok',
              data: {
                status: 'COMPLETED',
                bandit_allocations: {
                  DARVAS_BOX_BREAKOUT: { bandit_weight: 1.18, bandit_stage: 'PROMOTED_CORE' },
                },
                detectors: {
                  DARVAS_BOX_BREAKOUT: {
                    trades: 70,
                    win_rate_pct: 42.86,
                    net_expectancy_r: 0.1784,
                    governance: 'PROMOTED_SHADOW',
                    bandit_weight: 1.18,
                    bandit_stage: 'PROMOTED_CORE',
                    best_profile: 'OPTIONS_ATM_EQUIVALENT',
                  },
                },
                profiles: {
                  OPTIONS_PAYOFF_MATRIX: {
                    by_detector_and_structure: {
                      ORB_BREAKOUT: {
                        CREDIT_VERTICAL: { trades: 18, win_rate_pct: 61.1, net_expectancy_r: 0.19 },
                      },
                    },
                  },
                },
              },
            }),
        })
      }
      if (s.includes('/skills/quant/shadow-ablation')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              status: 'ok',
              data: {
                total_candidates: 6,
                suppressor_ablation: {
                  VWAP_TREND_GATE: { avoided_adverse_moves: 1, missed_favorable_moves: 3, net_r_saved: -4.2 },
                },
                recommendations: [{ gate: 'VWAP_TREND_GATE', action: 'RELAX_OR_MORPH_PAYOFF' }],
              },
            }),
        })
      }
      if (s.includes('/api/market/regime')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              status: 'ok',
              governor: {
                data_status: 'AVAILABLE',
                regime: 'TREND_EXPANSION',
                regime_posteriors: { TREND_EXPANSION: 0.62, PINNED_RANGE: 0.28, HIGH_VOL_SHOCK: 0.10 },
              },
            }),
        })
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ status: 'ok', data: {} }) })
    })

    render(<QuantRadarPanel />)

    await waitFor(() => {
      expect(screen.getByText('GBDT+CONFORMAL')).toBeInTheDocument()
      expect(screen.getByText('DEPTH 18/30')).toBeInTheDocument()
      expect(screen.getAllByText('TREND_EXPANSION').length).toBeGreaterThanOrEqual(2)
      expect(screen.getByText('CREDIT_VERTICAL')).toBeInTheDocument()
      expect(screen.getByText(/VWAP_TREND_GATE: RELAX_OR_MORPH_PAYOFF/)).toBeInTheDocument()
      expect(screen.getByText(/1\.18x \(PROMOTED_CORE\)/)).toBeInTheDocument()
    })
  })

  it('renders honest STANDBY_EOD TBT status and SESSION_CLOSED stage with SL/T1 levels', async () => {
    global.fetch = vi.fn().mockImplementation((url) => {
      const s = String(url)
      if (s.includes('/skills/quant/armed-radar')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              status: 'ok',
              data: {
                items: [
                  {
                    symbol: 'NIFTY',
                    stage: 'SESSION_CLOSED',
                    direction: 'BULLISH',
                    anchor_name: 'PDH',
                    anchor_price: 25800,
                    distance_atr: 0.1,
                    stop_loss: 25740,
                    target_1: 25930,
                    no_chase_boundary: 25820,
                    updated_at: '2026-12-10 15:35:00 IST',
                    tbt_scout_promoted: false,
                    tbt_scout_active: false,
                    tbt_scout_status: 'STANDBY_EOD',
                  },
                ],
              },
            }),
        })
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ status: 'ok', data: {} }) })
    })

    render(<QuantRadarPanel />)

    await waitFor(() => {
      expect(screen.getAllByText('SESSION_CLOSED').length).toBeGreaterThanOrEqual(2)
      expect(screen.getByText('STANDBY_EOD')).toBeInTheDocument()
      expect(screen.getByText(/25740 \/ 25930/)).toBeInTheDocument()
    })
  })
})
