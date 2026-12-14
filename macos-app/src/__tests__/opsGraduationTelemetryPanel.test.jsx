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
})
