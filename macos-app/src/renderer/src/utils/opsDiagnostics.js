/**
 * Normalize /api/system/health-hub degradation and critical causes into
 * consistent UI diagnostic entries across SystemHealthPill, OpsDrawer,
 * and OpsDeckView.
 */
export function normalizeStatusDiagnostics(data, fetchError = null) {
  const rawDiag = Array.isArray(data?.status_diagnostics) ? data.status_diagnostics : []
  if (rawDiag.length > 0) {
    return rawDiag.map((item, idx) => ({
      code: item.code || `DIAG_${idx}`,
      severity: item.severity || data?.overall_status || 'DEGRADED',
      title: item.title || 'Operational degradation detected',
      detail: item.detail || '',
      target_tab: item.target_tab || 'incidents',
    }))
  }

  const rawReasons = Array.isArray(data?.overall_status_reasons) ? data.overall_status_reasons : []
  if (rawReasons.length > 0) {
    return rawReasons.map((reason, idx) => {
      const lower = String(reason || '').toLowerCase()
      const targetTab = lower.includes('rate gate')
        ? 'capacity'
        : lower.includes('provider') || lower.includes('breaker') || lower.includes('slo')
          ? 'feeds'
          : 'incidents'
      return {
        code: `REASON_${idx}`,
        severity: data?.overall_status || 'DEGRADED',
        title: String(reason),
        detail: '',
        target_tab: targetTab,
      }
    })
  }

  if (fetchError) {
    return [
      {
        code: 'HEALTH_HUB_UNREACHABLE',
        severity: 'DEGRADED',
        title: fetchError,
        detail: 'Check sidecar connectivity or reload the workspace',
        target_tab: 'incidents',
      },
    ]
  }

  const overall = data?.overall_status
  if (overall === 'DEGRADED' || overall === 'CRITICAL') {
    return [
      {
        code: 'UNREPORTED_CAUSE',
        severity: overall,
        title: `Status is ${overall} (reload sidecar or inspect Incidents & Gateways for details)`,
        detail: '',
        target_tab: 'incidents',
      },
    ]
  }

  return []
}

/**
 * Short 1-word category tag for compact navbar badges when DEGRADED without P1 count.
 */
export function getCompactDegradedTag(diagnostics = []) {
  if (!Array.isArray(diagnostics) || diagnostics.length === 0) return ''
  const code = String(diagnostics[0]?.code || '')
  if (code.includes('BREAKER')) return 'BREAKER'
  if (code.includes('PROVIDER')) return 'FEED'
  if (code.includes('SLO')) return 'SLO'
  if (code.includes('RATE')) return 'RATE'
  if (code.includes('P1') || code.includes('P0')) return 'INC'
  return ''
}
