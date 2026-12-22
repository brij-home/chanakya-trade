import { describe, it, expect } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import {
  resolveExchangeFast,
  loadUniverseData,
  getCachedUniverseData,
  getCachedInstrument,
  loadMetricEncyclopedia,
  getCachedMetricEncyclopedia,
} from '../renderer/src/data/dataLoaders'
import Message from '../renderer/src/components/Chat/Message'

describe('Phase 4 bundle split & lazy data loaders', () => {
  it('resolveExchangeFast resolves major Indian asset classes synchronously', () => {
    expect(resolveExchangeFast('CRUDEOIL')).toBe('MCX')
    expect(resolveExchangeFast('MCX:GOLD')).toBe('MCX')
    expect(resolveExchangeFast('USDINR')).toBe('CDS')
    expect(resolveExchangeFast('SENSEX')).toBe('BSE')
    expect(resolveExchangeFast('BSE:BANKEX')).toBe('BSE')
    expect(resolveExchangeFast('BTCUSD')).toBe('CRYPTO')
    expect(resolveExchangeFast('RELIANCE')).toBe('NSE')
  })

  it('loadUniverseData caches module singleton and unlocks getCachedInstrument', async () => {
    const first = await loadUniverseData()
    const second = await loadUniverseData()
    expect(first).toBe(second)
    expect(getCachedUniverseData()).toBe(first)
    expect(getCachedInstrument('NIFTY')?.symbol).toBeTruthy()
  })

  it('loadMetricEncyclopedia caches dictionary singleton', async () => {
    const first = await loadMetricEncyclopedia()
    const second = await loadMetricEncyclopedia()
    expect(first).toBe(second)
    expect(getCachedMetricEncyclopedia()).toBe(first)
    expect(first.gex?.title).toBeTruthy()
  })

  it('Message renders lazy ErrorCard immediately and lazy markdown card via Suspense', async () => {
    const { rerender } = render(<Message message={{ id: 'e1', role: 'error', text: 'Feed unavailable' }} />)
    expect(screen.getByText(/Feed unavailable/)).toBeTruthy()

    rerender(
      <Message
        message={{
          id: 'm1',
          role: 'assistant',
          cardType: 'markdown',
          text: 'Hello',
          data: { text: 'Lazy card rendered cleanly' },
        }}
      />
    )
    await waitFor(() => {
      expect(screen.getByText(/Lazy card rendered cleanly/)).toBeTruthy()
    })
  })
})
