import React from 'react'
import { render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import AlphaEdgeCard from '../AlphaEdgeCard'

describe('AlphaEdgeCard', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders honest DEGRADED/OK statuses and read-only snapshot metrics', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (url) => {
      const s = String(url)
      if (s.includes('/vol-core')) {
        return {
          ok: true,
          json: async () => ({
            status: 'ok',
            data: {
              status: 'DEGRADED',
              cash_reserve_pct: 12.5,
              assets: [
                { symbol: 'NIFTYBEES', target_weight_pct: 45.0, realized_vol_20d_pct: 8.3 },
                { symbol: 'GOLDBEES', target_weight_pct: 25.0, realized_vol_20d_pct: 17.4 },
              ],
              historical_summary: { vm_sharpe: 1.53, vm_max_dd_pct: -12.7 },
              data_warnings: ['DATA_GAP: JUNIORBEES Dec 2026 gap'],
            },
          }),
        }
      }
      if (s.includes('/delivery-panic')) {
        return {
          ok: true,
          json: async () => ({
            status: 'ok',
            data: {
              status: 'OK',
              latest_session_date: '2027-01-01',
              high_confluence: [],
              panic_bounces: [
                { symbol: 'KMEW', bucket: 'DELIVERY_PANIC_BOUNCE', ret_1d_pct: -6.4, delivery_z: 2.7, delivery_pct: 61.0 },
              ],
              low_delivery_veto_map: { PETRONET: -4.77, EICHERMOT: -2.62 },
            },
          }),
        }
      }
      return {
        ok: true,
        json: async () => ({
          status: 'ok',
          data: {
            status: 'OK',
            latest_session_date: '2027-01-01',
            fno_universe_scanned: 230,
            high_confluence: [],
            triggers: [
              { symbol: 'CUPID', bucket: 'UPTREND_PANIC_TRIGGER', flush_z3: -2.57, sl_ref: 158.6, low_delivery_churn_caution: true },
            ],
            watch_list: [],
          },
        }),
      }
    })

    render(<AlphaEdgeCard />)

    await waitFor(() => {
      expect(screen.getByText('DEGRADED')).toBeTruthy()
      expect(screen.getByText('NIFTYBEES')).toBeTruthy()
      expect(screen.getByText('KMEW')).toBeTruthy()
      expect(screen.getByText(/veto map: 2/i)).toBeTruthy()
      expect(screen.getByText(/scanned: 230/i)).toBeTruthy()
      expect(screen.getByText(/CUPID/)).toBeTruthy()
      expect(screen.getByText(/DATA_GAP: JUNIORBEES/i)).toBeTruthy()
    })
  })
})
