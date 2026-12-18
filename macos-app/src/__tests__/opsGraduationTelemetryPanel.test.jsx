import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor, cleanup, fireEvent, act } from '@testing-library/react'
import OpsDeckView from '../renderer/src/components/Views/OpsDeckView'
import OpsGraduationTelemetryPanel from '../renderer/src/components/Views/ops/OpsGraduationTelemetryPanel'
import { useChatStore } from '../renderer/src/store/chatStore'

describe('Phase D OpsDeck Graduation & RED Telemetry Panel', () => {
  beforeEach(() => {
    useChatStore.setState({ port: 8765, sidecarError: null })
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('renders graduation x/30 progress, RAM pressure, Static IP status, and RED queues cleanly', async () => {
    global.fetch = vi.fn().mockImplementation((url) => {
      if (String(url).includes('/api/system/graduation')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              zero_futures_policy_active: true,
              checks: [
                {
                  check_id: 'execution_tco_slippage_parity',
                  passed: false,
                  summary: 'Shadow TCO bounds',
                  details: {
                    trade_count: 14,
                    required_trades: 30,
                    avg_slippage_bps: 7.5,
                    avg_total_tco_bps: 18.2,
                    sleeve_scope: 'GG4_INDEX',
                    auto_paper_shadow_enabled: true,
                    open_shadow_positions: 2,
                    replay_gg4_trade_count: 1519,
                    legacy_non_gg4_trade_count: 60,
                    non_gg4_paper_trade_count: 0,
                  },
                },
                {
                  check_id: 'sebi_algo_static_ip_2fa_preflight',
                  passed: false,
                  summary: 'SEBI preflight',
                  details: {
                    checks: [
                      {
                        name: 'Static IP Egress',
                        passed: false,
                        status: 'PENDING_STATIC_IP',
                        message: 'FYERS_STATIC_IP pending live cutover',
                      },
                    ],
                  },
                },
                {
                  check_id: 'alpha_purged_oos_validation',
                  passed: true,
                  summary: 'Purged OOS Brier',
                  details: {
                    status: 'CALIBRATED',
                    brier_score: 0.2608,
                    fold_count: 4,
                    sample_count: 110,
                  },
                },
              ],
            }),
        })
      }
      return Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            memory_pressure: {
              rss_mb: 512,
              system_used_pct: 64.5,
              pressure_warning: false,
            },
            red: {
              queue_age_alerts: [],
              queues: {
                market_event_bus: {
                  latest_depth: 3,
                  capacity: 16384,
                  latest_age_ms: 4.2,
                  max_age_ms: 19.8,
                  samples: 42,
                },
              },
            },
          }),
      })
    })

    render(<OpsGraduationTelemetryPanel />)

    await waitFor(() => {
      expect(screen.getByTestId('grad-tco-progress')).toHaveTextContent('14 / 30')
      expect(screen.getByTestId('grad-tco-scope')).toHaveTextContent(
        'GG4_INDEX PAPER • Shadow ON • Open 2 • Excl: 1519 Replay / 60 Non-GG4'
      )
      expect(screen.getByTestId('telemetry-ram-status')).toHaveTextContent('NOMINAL')
      expect(screen.getByTestId('grad-static-ip-badge')).toHaveTextContent('PENDING_STATIC_IP')
      expect(screen.getByText('market_event_bus')).toBeInTheDocument()
      expect(screen.getByTestId('telemetry-queue-alerts')).toHaveTextContent('0 Saturation Alerts')
    })
  })

  it('opens Graduation & Telemetry tab inside OpsDeckView', async () => {
    global.fetch = vi.fn().mockImplementation((url) => {
      if (String(url).includes('/api/system/graduation')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ zero_futures_policy_active: true, checks: [] }),
        })
      }
      if (String(url).includes('/api/system/telemetry-red')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              memory_pressure: { rss_mb: 420, system_used_pct: 84.0, pressure_warning: true },
              red: { queue_age_alerts: [], queues: {} },
            }),
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ overall_status: 'HEALTHY', incidents: [], circuit_breaker: { state: 'CLOSED' } }),
      })
    })

    render(<OpsDeckView />)
    const tab = await screen.findByTestId('tab-graduation')
    await act(async () => {
      fireEvent.click(tab)
    })

    await waitFor(() => {
      expect(screen.getByTestId('ops-graduation-panel')).toBeInTheDocument()
      expect(screen.getByTestId('telemetry-ram-status')).toHaveTextContent('HIGH (>80%)')
    })
  })

  it('renders live backend telemetry-red queue schema (depth, oldest_age_ms, warn_age_ms, breach)', async () => {
    global.fetch = vi.fn().mockImplementation((url) => {
      if (String(url).includes('/api/system/graduation')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ zero_futures_policy_active: true, checks: [] }),
        })
      }
      return Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            memory_pressure: { process_rss_mb: 780, system_ram_pct: 62.0, pressure_warning: false },
            red: {
              queue_age_alerts: [{ queue_name: 'ws_dispatch_queue', depth: 412, oldest_age_ms: 8250.4 }],
              queues: {
                ws_dispatch_queue: {
                  depth: 412,
                  capacity: 32768,
                  utilization_pct: 1.26,
                  oldest_age_ms: 8250.4,
                  warn_age_ms: 5000.0,
                  queue_age_breach: true,
                },
                market_event_bus: {
                  depth: 1,
                  capacity: 16384,
                  utilization_pct: 0.01,
                  oldest_age_ms: 0.2,
                  warn_age_ms: 5000.0,
                  queue_age_breach: false,
                },
              },
            },
          }),
      })
    })

    render(<OpsGraduationTelemetryPanel />)

    await waitFor(() => {
      expect(screen.getByTestId('telemetry-queue-alerts')).toHaveTextContent('1 Alert(s)')
      expect(screen.getByText('412 / 32768 (1.3%)')).toBeInTheDocument()
      expect(screen.getByText('8250.4')).toBeInTheDocument()
      expect(screen.getByText('BREACH')).toBeInTheDocument()
      expect(screen.getByText('OK')).toBeInTheDocument()
    })
  })

  it('renders GG4 skip telemetry and compute/control env mismatch warning when present', async () => {
    global.fetch = vi.fn().mockImplementation((url) => {
      if (String(url).includes('/api/system/graduation')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              zero_futures_policy_active: true,
              checks: [
                {
                  check_id: 'execution_tco_slippage_parity',
                  passed: false,
                  summary: 'Shadow TCO bounds',
                  details: {
                    trade_count: 0,
                    required_trades: 30,
                    avg_slippage_bps: 0,
                    avg_total_tco_bps: 0,
                    sleeve_scope: 'GG4_INDEX',
                    auto_paper_shadow_enabled: false,
                    compute_env_mismatch: true,
                    open_shadow_positions: 0,
                    replay_gg4_trade_count: 1519,
                    legacy_non_gg4_trade_count: 60,
                    non_gg4_paper_trade_count: 2,
                    gg4_trace_summary: {
                      total_skips: 12,
                      top_reasons: [
                        { sleeve: 'S2_PM_PB_CR', underlying: 'NIFTY', reason: 'VRP_NON_POSITIVE', count: 10 },
                        { sleeve: 'S1_0DTE_BO_EMA', underlying: 'SENSEX', reason: 'NO_BREAKOUT_OR_EMA_SLOPE', count: 2 },
                      ],
                    },
                  },
                },
              ],
            }),
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ memory_pressure: {}, red: { queue_age_alerts: [], queues: {} } }),
      })
    })

    render(<OpsGraduationTelemetryPanel />)

    await waitFor(() => {
      expect(screen.getByTestId('grad-tco-mismatch')).toHaveTextContent('Compute/Control env mismatch')
      expect(screen.getByTestId('grad-tco-gg4-skips')).toHaveTextContent('Today GG4 Skips (12)')
      expect(screen.getByTestId('grad-tco-gg4-skips')).toHaveTextContent('S2 NIFTY VRP_NON_POSITIVE (10)')
    })
  })
})
