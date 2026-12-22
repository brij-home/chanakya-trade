import { create } from 'zustand'
import { getCachedMetricEncyclopedia, loadMetricEncyclopedia } from '../data/dataLoaders'

const FALLBACK_METRIC_META = (key) => ({
  title: key.replace(/_/g, ' ').toUpperCase(),
  category: 'Market Metric',
  explanation: 'Institutional indicator used for financial and quantitative analysis.',
  institutionalGuide: 'Analyze in confluence with price action and risk parameters.',
})

export const useInspectorStore = create((set, get) => ({
  isOpen: false,
  activeMetric: null,
  contextData: null,

  openInspector: (metricKeyOrConfig, contextData = null) => {
    if (typeof metricKeyOrConfig === 'string') {
      const cached = getCachedMetricEncyclopedia()
      const predefined = cached?.[metricKeyOrConfig] || FALLBACK_METRIC_META(metricKeyOrConfig)
      set({
        isOpen: true,
        activeMetric: { key: metricKeyOrConfig, ...predefined },
        contextData,
      })
      if (!cached) {
        loadMetricEncyclopedia()
          .then((dict) => {
            const cur = get()
            if (cur.isOpen && cur.activeMetric?.key === metricKeyOrConfig && dict?.[metricKeyOrConfig]) {
              set({ activeMetric: { key: metricKeyOrConfig, ...dict[metricKeyOrConfig] } })
            }
          })
          .catch(() => {})
      }
    } else {
      set({
        isOpen: true,
        activeMetric: metricKeyOrConfig,
        contextData,
      })
    }
  },

  closeInspector: () => set({ isOpen: false, activeMetric: null, contextData: null }),
}))
