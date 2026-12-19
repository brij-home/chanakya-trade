import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup, act } from '@testing-library/react'
import SystemHealthPill from '../renderer/src/components/Common/SystemHealthPill'
import OpsDrawer from '../renderer/src/components/Common/OpsDrawer'
import OpsDeckView from '../renderer/src/components/Views/OpsDeckView'
import { useChatStore } from '../renderer/src/store/chatStore'

describe('OpsDeck & System Health Hub UI Tests', () => {
  beforeEach(() => {
    useChatStore.setState({ port: 8765, sidecarError: null })
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('SystemHealthPill renders nominal state when healthy', async () => {
    global.fetch = vi.fn().mockImplementation(() =>
      Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            overall_status: 'HEALTHY',
            incident_counts: { P0: 0, P1: 0, P2: 0, P3: 0 },
            circuit_breaker: { state: 'CLOSED', remaining_cooldown_seconds: 0 },
          }),
      })
    )

    const onOpenDrawer = vi.fn()
    const onOpenOpsDeck = vi.fn()

    render(
      <SystemHealthPill onOpenDrawer={onOpenDrawer} onOpenOpsDeck={onOpenOpsDeck} />
    )

    await waitFor(() => {
      expect(screen.getByText('NOMINAL')).toBeInTheDocument()
    })

    fireEvent.click(screen.getByText('NOMINAL'))
    expect(onOpenDrawer).toHaveBeenCalledTimes(1)
  })

  it('SystemHealthPill renders critical state and countdown when circuit breaker is tripped', async () => {
    global.fetch = vi.fn().mockImplementation(() =>
      Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            overall_status: 'CRITICAL',
            incident_counts: { P0: 1, P1: 0, P2: 0, P3: 0 },
            circuit_breaker: { state: 'OPEN', remaining_cooldown_seconds: 45 },
          }),
      })
    )

    render(
      <SystemHealthPill onOpenDrawer={vi.fn()} onOpenOpsDeck={vi.fn()} />
    )

    await waitFor(() => {
      expect(screen.getByText(/BREAKER/i)).toBeInTheDocument()
    })
  })

  it('SystemHealthPill displays TBT 50-depth slot count and failover badge when present', async () => {
    global.fetch = vi.fn().mockImplementation(() =>
      Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            overall_status: 'CRITICAL',
            incident_counts: { P0: 1, P1: 0, P2: 0, P3: 0 },
            circuit_breaker: { state: 'OPEN', remaining_cooldown_seconds: 30 },
            tbt: { active_total: 6, max_slots: 15 },
            broker_failover: {
              primary_data_broker: 'fyers',
              execution_broker: 'fyers',
              flattrade_standby_ready: true,
              failover_active: true,
              active_depth_tier: '5-DEPTH',
            },
          }),
      })
    )

    render(<SystemHealthPill onOpenDrawer={vi.fn()} onOpenOpsDeck={vi.fn()} />)

    await waitFor(() => {
      expect(screen.getByText(/BREAKER/i)).toBeInTheDocument()
      expect(screen.getByText('FAILOVER:FT')).toBeInTheDocument()
    })
  })

  it('OpsDrawer renders circuit breaker controls and active incidents when open', async () => {
    global.fetch = vi.fn().mockImplementation(() =>
      Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            overall_status: 'CRITICAL',
            incident_counts: { P0: 1, P1: 1, P2: 0, P3: 0 },
            circuit_breaker: {
              state: 'OPEN',
              remaining_cooldown_seconds: 30,
              last_trip_reason: 'Fyers REST Rate Limit Exceeded: 429',
            },
            websocket: { total_subscribed: 250, max_capacity: 5000, utilization_pct: 5.0 },
            incidents: [
              {
                priority: 'P0',
                component: 'FYERS_API',
                event_type: 'CIRCUIT_TRIP',
                reason: 'Fyers REST Rate Limit Exceeded: 429',
                action_taken: 'Trip to OPEN mode',
                timestamp: new Date().toISOString(),
              },
            ],
          }),
      })
    )

    const onClose = vi.fn()
    const onOpenOpsDeck = vi.fn()

    render(
      <OpsDrawer isOpen={true} onClose={onClose} onOpenOpsDeck={onOpenOpsDeck} />
    )

    await waitFor(() => {
      expect(screen.getByText('OpsDeck & Health Hub')).toBeInTheDocument()
      expect(screen.getAllByText(/CRITICAL/i).length).toBeGreaterThan(0)
      expect(screen.getAllByText(/Fyers REST Rate Limit Exceeded/i).length).toBeGreaterThan(0)
    })

    const wsBtn = screen.getByText('Workspace ↗')
    fireEvent.click(wsBtn)
    expect(onClose).toHaveBeenCalled()
    expect(onOpenOpsDeck).toHaveBeenCalled()
  })

  it('OpsDeckView renders full institutional dashboard with tabs', async () => {
    global.fetch = vi.fn().mockImplementation(() =>
      Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            overall_status: 'HEALTHY',
            incident_counts: { P0: 0, P1: 0, P2: 2, P3: 5 },
            circuit_breaker: { state: 'CLOSED', remaining_cooldown_seconds: 0 },
            websocket: { total_subscribed: 150, max_capacity: 5000, utilization_pct: 3.0, core_count: 96, dynamic_count: 54 },
            memory: { process_rss_mb: 450, system_ram_pct: 55 },
            storage: { ssd_free_gb: 80, total_size_mb: 120, tiers: { business: { size_mb: 20, wal_mb: 2 } } },
            incidents: [
              {
                priority: 'P2',
                component: 'MARKET_QUOTES',
                event_type: 'LATENCY',
                reason: 'Quote fetch latency slightly elevated (620ms)',
                action_taken: 'Logged to SLO buffer',
                timestamp: new Date().toISOString(),
              },
            ],
            provider_health: {
              overall_health: 'HEALTHY',
              providers: {
                fyers: {
                  health: 'HEALTHY',
                  total_requests: 120,
                  age_seconds: 4,
                  error_count: 0,
                  error_rate_pct: 0,
                },
              },
            },
            brokers: {
              fyers: { authenticated: true, configured: true, role: 'Data & Execution' },
              zerodha: { authenticated: false, configured: true, role: 'Execution' },
            },
            slo_report: {
              journeys: {
                quote_fetch: { description: 'Live Quote Fetch', availability_pct: 99.8, p95_latency_ms: 450, status: 'OK' },
              },
            },
            telemetry_summary: { recommendations: ['All indicators nominal.'] },
          }),
      })
    )

    render(<OpsDeckView />)

    await waitFor(() => {
      expect(screen.getByText('OpsDeck & System Health Terminal')).toBeInTheDocument()
      expect(screen.getByText(/HEALTHY/i)).toBeInTheDocument()
      expect(screen.getByTestId('tab-incidents')).toBeInTheDocument()
    })

    const feedsTab = screen.getByTestId('tab-feeds')
    await act(async () => {
      fireEvent.click(feedsTab)
    })

    await waitFor(() => {
      expect(screen.getByRole('heading', { name: /Data Providers & Freshness Health/i })).toBeInTheDocument()
      expect(screen.getByRole('heading', { name: /Broker Integrations & Session Status/i })).toBeInTheDocument()
      expect(screen.getAllByText(/fyers/i).length).toBeGreaterThan(0)
    })

    const storageTab = screen.getByTestId('tab-maintenance')
    await act(async () => {
      fireEvent.click(storageTab)
    })

    await waitFor(() => {
      expect(screen.getByRole('heading', { name: /Disk Storage Allocations/i })).toBeInTheDocument()
      expect(screen.getByText(/Purge Ephemeral Cache/i)).toBeInTheDocument()
      expect(screen.getByText(/Sync Fundamentals/i)).toBeInTheDocument()
      expect(screen.getByRole('button', { name: /Reconcile Legacy WS/i })).toBeInTheDocument()
    })

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Reconcile Legacy WS/i }))
    })
    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        expect.stringContaining('/api/maintenance/reconcile-subscriptions'),
        expect.objectContaining({ method: 'POST' })
      )
    })
  })

  it('OpsDeckView incident matrix enables error text selection and copy actions', async () => {
    Object.assign(navigator, {
      clipboard: {
        writeText: vi.fn().mockResolvedValue(),
      },
    })

    global.fetch = vi.fn().mockImplementation(() =>
      Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            overall_status: 'HEALTHY',
            incident_counts: { P0: 0, P1: 0, P2: 1, P3: 0 },
            incidents: [
              {
                priority: 'P2',
                component: 'MARKET_QUOTES',
                incident_id: 'inc-999',
                event_type: 'LATENCY',
                reason: 'Critical timeout on quote gateway',
                action_taken: 'Rerouted to backup socket',
                timestamp: new Date().toISOString(),
                details: {
                  traceback: 'Traceback (most recent call last):\n  File "quotes.py", line 42',
                },
              },
            ],
          }),
      })
    )

    render(<OpsDeckView />)

    await waitFor(() => {
      const errorMsg = screen.getByText('Critical timeout on quote gateway')
      expect(errorMsg).toBeInTheDocument()
      expect(errorMsg.className).toContain('select-text')
      expect(screen.getByText('[inc-999]')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: /Copy Error/i })).toBeInTheDocument()
    })

    const copyBtn = screen.getByRole('button', { name: /Copy Error/i })
    await act(async () => {
      fireEvent.click(copyBtn)
    })
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
      expect.stringContaining('Critical timeout on quote gateway')
    )
  })

  it('OpsDeckView renders institutional Dual Gateway matrix with Fyers and Flattrade telemetry', async () => {
    global.fetch = vi.fn().mockImplementation(() =>
      Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            overall_status: 'HEALTHY',
            rate_gate: {
              plan: 'PRIME',
              requests_last_min: 42,
              max_per_min: 500,
              utilization_pct: 8.4,
              daily_data_requests: 1200,
              daily_tx_requests: 34,
              aimd_scale_data: 1.0,
              quotes_chunk_size: 1000,
              daily_budget_remaining: 480000,
            },
            websocket: { total_subscribed: 680, max_capacity: 5000, utilization_pct: 13.6, core_count: 247, dynamic_count: 130 },
            tbt: { active_total: 12, free_slots: 3 },
            circuit_breaker: {
              state: 'CLOSED',
              planes: {
                DATA_QUOTES: { state: 'CLOSED' },
                DATA_CHAIN: { state: 'CLOSED' },
                SCREENERS: { state: 'CLOSED' },
                EXECUTION: { state: 'CLOSED' },
              },
            },
            fyers_capabilities: {
              plan: 'PRIME',
              quotes_v2_ready: true,
              screeners_v3_ready: true,
              futures_chain_ready: true,
              ws_arbiter: {
                active_count: 3,
                max_connections: 5,
                order_socket_paused: true,
                multiplex_depth_supported: true,
              },
            },
            flattrade: {
              configured: true,
              authenticated: true,
              role: 'execution',
              user_id: 'FZ59464',
              token_date: '2026-12-01',
              rate_gate: {
                plan: 'PI_CONNECT',
                max_per_sec: 8,
                requests_last_min: 15,
                utilization_pct: 5.0,
                status: 'NOMINAL',
              },
              websocket: {
                connected: true,
                subscriptions_count: 82,
                state: 'STREAMING',
              },
            },
            brokers: {
              fyers: { authenticated: true, configured: true, role: 'both' },
              flattrade: { authenticated: true, configured: true, role: 'execution' },
              zerodha: { authenticated: false, configured: true, role: 'data' },
            },
            slo_report: { journeys: {} },
            provider_health: { overall_health: 'HEALTHY', providers: {} },
            incidents: [],
          }),
      })
    )

    render(<OpsDeckView />)

    await waitFor(() => {
      expect(screen.getByText(/Standby:/i)).toBeInTheDocument()
    })

    // Expand the collapsible 5-card Vitals grid to inspect deep gateway metrics
    const expandBtn = screen.getByTestId('toggle-ops-vitals')
    fireEvent.click(expandBtn)

    await waitFor(() => {
      expect(screen.getByText(/Flattrade Feed:/i)).toBeInTheDocument()
      expect(screen.getByTestId('cb-planes-strip')).toBeInTheDocument()
      expect(screen.getByTestId('fyers-ws-arbiter-badge')).toHaveTextContent('3/5 WS • ORD:PAUSED • MUX')
      expect(screen.getByTestId('fyers-capabilities-strip')).toHaveTextContent('Q2:ON')
    })

    const feedsTab = screen.getByTestId('tab-feeds')
    await act(async () => {
      fireEvent.click(feedsTab)
    })

    await waitFor(() => {
      expect(screen.getByText(/PRIMARY GATEWAY/i)).toBeInTheDocument()
      expect(screen.getByText(/HOT STANDBY GATEWAY/i)).toBeInTheDocument()
      expect(screen.getByText('FZ59464')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: /Set Exec/i })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: /Set Data/i })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: /Set Both/i })).toBeInTheDocument()
      expect(screen.getAllByText(/REST Rate Governor/i).length).toBeGreaterThanOrEqual(1)
      expect(screen.getByRole('button', { name: /Inspect/i })).toBeInTheDocument()
      expect(screen.getByTestId('btn-fyers-exec')).toBeInTheDocument()
      expect(screen.getByTestId('btn-fyers-data')).toBeInTheDocument()
      expect(screen.getByTestId('btn-fyers-both')).toBeInTheDocument()
    })
  })

  it('OpsDeckView renders Quant & Qualification Radar inside a scrollable container', async () => {
    global.fetch = vi.fn().mockImplementation((url) => {
      const urlStr = String(url || '')
      if (urlStr.includes('/skills/quant/readiness')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              status: 'ok',
              data: {
                execution_safety: { trading_mode: 'PAPER', live_orders_blocked: true },
                discovery_policy: { profile: 'FNO_ONLY', fno_only: true },
                broker_and_feed: { fyers_token: { fresh_since_0630_ist: true } },
                open_gaps: [],
              },
            }),
        })
      }
      return Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            overall_status: 'HEALTHY',
            circuit_breaker: { state: 'CLOSED' },
            incidents: [],
            brokers: { fyers: { authenticated: true, role: 'both' } },
          }),
      })
    })

    render(<OpsDeckView />)

    const quantTab = await screen.findByTestId('tab-quant-radar')
    await act(async () => {
      fireEvent.click(quantTab)
    })

    await waitFor(() => {
      const heading = screen.getByText(/Quant Engine & Qualification Radar/i)
      expect(heading).toBeInTheDocument()
      // Verify QuantRadarPanel lives inside the overflow-y-auto scroll container
      expect(heading.closest('.overflow-y-auto')).not.toBeNull()
    })
  })

  it('OpsDeckView, OpsDrawer, and SystemHealthPill display structured DEGRADED diagnostics and jump to failing tab', async () => {
    const degradedPayload = {
      overall_status: 'DEGRADED',
      overall_status_reasons: ['Provider health DEGRADED [fyers: 2 consecutive errors]'],
      status_diagnostics: [
        {
          code: 'PROVIDER_DEGRADED',
          severity: 'DEGRADED',
          title: 'Provider health DEGRADED [fyers: 2 consecutive errors]',
          detail: 'fyers: 2 consecutive errors',
          target_tab: 'feeds',
        },
      ],
      provider_health: {
        overall_health: 'DEGRADED',
        providers: {
          fyers: {
            health: 'DEGRADED',
            total_requests: 12,
            age_seconds: 15,
            error_count: 2,
            stale_count: 0,
            consecutive_errors: 2,
          },
        },
      },
      circuit_breaker: { state: 'CLOSED' },
      incidents: [],
      brokers: { fyers: { authenticated: true, role: 'both' } },
    }

    global.fetch = vi.fn().mockImplementation(() =>
      Promise.resolve({
        ok: true,
        json: () => Promise.resolve(degradedPayload),
      })
    )

    const { unmount } = render(<SystemHealthPill onOpenDrawer={vi.fn()} onOpenOpsDeck={vi.fn()} />)
    await waitFor(() => {
      expect(screen.getByText('DEGRADED • FEED')).toBeInTheDocument()
    })
    unmount()

    const { unmount: unmountDrawer } = render(
      <OpsDrawer isOpen={true} onClose={vi.fn()} onOpenOpsDeck={vi.fn()} />
    )
    await waitFor(() => {
      expect(screen.getByTestId('drawer-status-reasons')).toHaveTextContent(
        /Provider health DEGRADED \[fyers: 2 consecutive errors\]/i
      )
    })
    unmountDrawer()

    render(<OpsDeckView />)

    const reasonBtn = await screen.findByTestId('ops-status-reason')
    expect(reasonBtn).toHaveTextContent(/Provider health DEGRADED \[fyers: 2 consecutive errors\]/i)

    await act(async () => {
      fireEvent.click(reasonBtn)
    })

    await waitFor(() => {
      expect(screen.getByRole('heading', { name: /Data Providers & Freshness Health/i })).toBeInTheDocument()
      expect(screen.getByText(/2 consecutive error\(s\)/i)).toBeInTheDocument()
    })
  })

  it('OpsDeckView defaults to Today (IST) scope and toggles Current Session / All Logs', async () => {
    const fetchUrls = []
    global.fetch = vi.fn().mockImplementation((url) => {
      fetchUrls.push(String(url))
      return Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve({
            overall_status: 'HEALTHY',
            incident_counts: { P0: 0, P1: 0, P2: 0, P3: 0 },
            incidents: [],
            telemetry_summary: {},
          }),
      })
    })

    render(<OpsDeckView />)

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Today \(IST\)/i })).toBeInTheDocument()
      expect(fetchUrls.some((u) => u.includes('/api/system/health-hub?limit=150&since_today=true'))).toBe(true)
    })

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Current Session/i }))
    })
    await waitFor(() => {
      expect(fetchUrls.some((u) => u.includes('/api/system/health-hub?limit=150&since_boot=true'))).toBe(true)
    })

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /All Logs/i }))
    })
    await waitFor(() => {
      expect(
        fetchUrls.some(
          (u) =>
            u.endsWith('/api/system/health-hub?limit=150') &&
            !u.includes('since_today') &&
            !u.includes('since_boot')
        )
      ).toBe(true)
    })
  })
})
