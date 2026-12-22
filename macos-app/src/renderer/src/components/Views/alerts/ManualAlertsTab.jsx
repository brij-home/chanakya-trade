import UnavailableState from '../../Common/UnavailableState'
import { ManualAlertCard, CreateAlertPanel } from './ManualAlertComponents'

/**
 * ManualAlertsTab — Extracted user-defined price alerts tab from AlertsView.
 */
export default function ManualAlertsTab({
  alerts,
  showCreate,
  setShowCreate,
  createAlert,
  creating,
  loading,
  error,
  loadAlerts,
  removeAlert,
  handleAnalyze,
  removing,
}) {
  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between">
        <p className="text-xs text-muted">
          {alerts.length} user-defined price alert{alerts.length === 1 ? '' : 's'} · monitored continuously
        </p>
        <button onClick={() => setShowCreate((v) => !v)} className="btn btn-sm btn-gold">
          + New Alert
        </button>
      </div>

      {showCreate && (
        <CreateAlertPanel onClose={() => setShowCreate(false)} onCreate={createAlert} creating={creating} />
      )}

      {loading ? (
        <UnavailableState title="Loading alerts" reason="Checking your active alerts." size="md" />
      ) : error ? (
        <UnavailableState title="Alerts unavailable" reason={error} onRetry={loadAlerts} size="md" />
      ) : alerts.length === 0 ? (
        <UnavailableState
          title="No active price alerts"
          reason="Create a price alert to monitor a level from your connected market-data feed."
          size="lg"
        />
      ) : (
        <div className="space-y-2">
          {alerts.map((alert) => (
            <ManualAlertCard
              key={alert.id || alert.alert_id || alert.symbol}
              alert={alert}
              onRemove={removeAlert}
              onAnalyze={handleAnalyze}
              removing={removing === alert.id}
            />
          ))}
        </div>
      )}
    </div>
  )
}
