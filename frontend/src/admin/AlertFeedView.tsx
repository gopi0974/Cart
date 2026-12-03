import React, { useState, useEffect } from 'react';
import { ShieldAlert, AlertTriangle, CheckCircle, Clock, Search, X, Check, Eye, Trash2, RotateCcw } from 'lucide-react';
import { AdminAlert } from '../types';
import { api } from '../services/api';

export const AlertFeedView: React.FC = () => {
  const [statusFilter, setStatusFilter] = useState<'ALL' | 'OPEN' | 'RESOLVED'>('OPEN');
  const [alerts, setAlerts] = useState<AdminAlert[]>(() => api.peekCache<AdminAlert[]>('/admin/alerts?status=OPEN') || []);
  const [selectedAlert, setSelectedAlert] = useState<AdminAlert | null>(null);
  const [resolutionNotes, setResolutionNotes] = useState('');
  const [loading, setLoading] = useState(false);
  const [forceRemoveLoading, setForceRemoveLoading] = useState(false);

  const fetchAlerts = async () => {
    try {
      const data = await api.getAdminAlerts(statusFilter === 'ALL' ? undefined : statusFilter);
      setAlerts(data);
    } catch (e) {
      console.error(e);
    }
  };

  useEffect(() => {
    fetchAlerts();
    const interval = setInterval(fetchAlerts, 4000);
    return () => clearInterval(interval);
  }, [statusFilter]);

  const handleResolve = async (action: 'RESOLVED' | 'DISMISSED') => {
    if (!selectedAlert) return;
    setLoading(true);
    try {
      await api.resolveAlert(selectedAlert.id, resolutionNotes || 'Resolved by floor manager.', action);
      setSelectedAlert(null);
      setResolutionNotes('');
      fetchAlerts();
    } catch (e) {
      alert('Failed to update alert');
    } finally {
      setLoading(false);
    }
  };

  const handleForceRemoveFromAlert = async (targetAlert: AdminAlert, reasonInput?: string) => {
    const finalReason = (reasonInput || resolutionNotes).trim();
    if (!finalReason) {
      const promptReason = window.prompt(
        'Mandatory Staff Audit: Please enter reason for force-removing item from cart bill:\n(e.g., Customer returned item to shelf without rescanning barcode)'
      );
      if (!promptReason || !promptReason.trim()) {
        window.alert('Force-remove cancelled: A mandatory audit reason is required.');
        return;
      }
      return executeForceRemove(targetAlert.id, promptReason.trim());
    }
    return executeForceRemove(targetAlert.id, finalReason);
  };

  const executeForceRemove = async (alertId: string, reason: string) => {
    setForceRemoveLoading(true);
    try {
      const res = await api.forceRemoveFromAlert(alertId, reason);
      window.alert(`Success: ${res.message}\nNew cart total: ₹${res.new_total.toFixed(2)}`);
      setSelectedAlert(null);
      setResolutionNotes('');

      fetchAlerts();
    } catch (err: any) {
      alert(err.message || 'Failed to force remove item');
    } finally {
      setForceRemoveLoading(false);
    }
  };

  const isRemovalAlert = (type: string) => {
    return (
      type === 'REMOVAL_WITHOUT_RESCAN' ||
      type === 'ITEM_REMOVAL' ||
      type === 'UNCERTAIN_REMOVAL' ||
      type.includes('REMOV')
    );
  };

  return (
    <div className="space-y-6 animate-fade-in">
      {/* Header & Filter Controls */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 pb-2 border-b border-slate-200 dark:border-slate-800">
        <div>
          <h1 className="text-2xl font-bold font-display text-slate-900 dark:text-white">
            Incident & Alert Triage
          </h1>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-1">
            Real-time theft prevention, unscanned items, mismatches, removal verification, and staff force-removals.
          </p>
        </div>

        {/* Status Filter */}
        <div className="flex bg-slate-100 dark:bg-slate-900 p-1 rounded-2xl border border-slate-200 dark:border-slate-800 text-xs font-semibold">
          {(['OPEN', 'RESOLVED', 'ALL'] as const).map((s) => (
            <button
              key={s}
              onClick={() => setStatusFilter(s)}
              className={`px-3 py-1.5 rounded-xl transition-all ${
                statusFilter === s
                  ? 'bg-white dark:bg-slate-800 text-slate-900 dark:text-white shadow-sm'
                  : 'text-slate-500 hover:text-slate-900 dark:hover:text-white'
              }`}
            >
              {s}
            </button>
          ))}
        </div>
      </div>

      {/* Alert Feed Table / Cards */}
      {alerts.length === 0 ? (
        <div className="bg-white dark:bg-[#131B2E] border border-dashed border-slate-200 dark:border-slate-800 rounded-3xl p-12 text-center text-slate-400 text-xs">
          No {statusFilter.toLowerCase()} alerts found. All shopping sessions operating with high integrity.
        </div>
      ) : (
        <div className="space-y-3">
          {alerts.map((alert) => {
            const removalIncident = isRemovalAlert(alert.alert_type);

            return (
              <div
                key={alert.id}
                className={`bg-white dark:bg-[#131B2E] border rounded-2xl p-4 shadow-sm flex flex-col sm:flex-row sm:items-center justify-between gap-4 transition-all ${
                  alert.status === 'OPEN'
                    ? removalIncident
                      ? 'border-amber-300 dark:border-amber-800/80 bg-amber-500/5'
                      : 'border-red-200 dark:border-red-900/60 shadow-red-500/5'
                    : 'border-slate-200 dark:border-slate-800 opacity-75'
                }`}
              >
                <div className="flex items-start gap-3.5">
                  {/* Severity Badge */}
                  <div
                    className={`p-2.5 rounded-2xl flex-shrink-0 ${
                      removalIncident
                        ? 'bg-amber-100 dark:bg-amber-950/60 text-amber-600'
                        : alert.severity === 'HIGH' || alert.severity === 'CRITICAL'
                        ? 'bg-red-100 dark:bg-red-950/60 text-red-600'
                        : 'bg-amber-100 dark:bg-amber-950/60 text-amber-600'
                    }`}
                  >
                    <AlertTriangle className="w-5 h-5" />
                  </div>

                  <div>
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="font-mono font-bold text-xs bg-slate-100 dark:bg-slate-800 text-slate-800 dark:text-slate-200 px-2 py-0.5 rounded-lg border border-slate-200 dark:border-slate-700">
                        {alert.cart_number}
                      </span>

                      {removalIncident && (
                        <span className="bg-amber-100 dark:bg-amber-950 text-amber-700 dark:text-amber-400 text-[10px] font-bold px-2 py-0.5 rounded-full border border-amber-300 dark:border-amber-800 flex items-center gap-1">
                          <RotateCcw className="w-3 h-3" />
                          REMOVAL ALERT
                        </span>
                      )}

                      {alert.alert_type.includes('UNSCANNED') && (
                        <span className="bg-purple-100 dark:bg-purple-950 text-purple-700 dark:text-purple-300 text-[10px] font-bold px-2 py-0.5 rounded-full border border-purple-300 dark:border-purple-800">
                          UNSCANNED ITEM
                        </span>
                      )}

                      {alert.alert_type.includes('MISMATCH') && (
                        <span className="bg-red-100 dark:bg-red-950 text-red-700 dark:text-red-300 text-[10px] font-bold px-2 py-0.5 rounded-full border border-red-300 dark:border-red-800">
                          MISMATCH
                        </span>
                      )}

                      {alert.alert_type.includes('FACE') && (
                        <span className="bg-blue-100 dark:bg-blue-950 text-blue-700 dark:text-blue-300 text-[10px] font-bold px-2 py-0.5 rounded-full border border-blue-300 dark:border-blue-800">
                          FACE WITHHELD
                        </span>
                      )}

                      {alert.alert_type.includes('LOW_CONFIDENCE') && (
                        <span className="bg-amber-100 dark:bg-amber-950 text-amber-700 dark:text-amber-300 text-[10px] font-bold px-2 py-0.5 rounded-full border border-amber-300 dark:border-amber-800">
                          LOW CONFIDENCE
                        </span>
                      )}

                      <h3 className="font-semibold text-sm text-slate-900 dark:text-white">
                        {alert.message}
                      </h3>
                    </div>

                    <div className="flex flex-wrap items-center gap-3 text-xs text-slate-400 mt-1.5">
                      <span>Type: <strong className="text-slate-600 dark:text-slate-300">{alert.alert_type}</strong></span>
                      <span>•</span>
                      <span>Severity: <strong className={alert.severity === 'HIGH' ? 'text-red-500' : 'text-amber-500'}>{alert.severity}</strong></span>
                      <span>•</span>
                      <span>{new Date(alert.created_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}</span>
                    </div>
                  </div>
                </div>

                {/* Action Buttons */}
                <div className="flex items-center gap-2 self-end sm:self-center flex-wrap">
                  {alert.status === 'OPEN' ? (
                    <>
                      {/* Direct Force Remove button on removal alerts */}
                      {removalIncident && alert.session_id && (
                        <button
                          onClick={() => handleForceRemoveFromAlert(alert)}
                          disabled={forceRemoveLoading}
                          className="bg-red-50 hover:bg-red-100 dark:bg-red-950/50 dark:hover:bg-red-900/50 text-red-600 dark:text-red-400 text-xs font-semibold px-3 py-2 rounded-xl border border-red-200 dark:border-red-900/50 flex items-center gap-1.5 active:scale-95 transition-all"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                          Force Remove
                        </button>
                      )}

                      <button
                        onClick={() => setSelectedAlert(alert)}
                        className="bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-semibold px-4 py-2 rounded-xl shadow-sm flex items-center gap-1.5 active:scale-95 transition-all"
                      >
                        <Check className="w-3.5 h-3.5" />
                        Review & Resolve
                      </button>
                    </>
                  ) : (
                    <span className="text-xs font-medium text-emerald-600 dark:text-emerald-400 flex items-center gap-1">
                      <CheckCircle className="w-4 h-4" />
                      Resolved
                    </span>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* Resolve Incident Dialog Modal */}
      {selectedAlert && (
        <div className="fixed inset-0 z-50 bg-black/60 backdrop-blur-sm flex items-center justify-center p-4 animate-fade-in">
          <div className="bg-white dark:bg-[#131B2E] border border-slate-200 dark:border-slate-800 rounded-3xl w-full max-w-lg p-6 shadow-2xl space-y-4">
            <div className="flex items-center justify-between border-b border-slate-100 dark:border-slate-800 pb-3">
              <div>
                <h3 className="font-bold text-base font-display text-slate-900 dark:text-white flex items-center gap-2">
                  <span>Resolve Incident: {selectedAlert.cart_number}</span>
                  {isRemovalAlert(selectedAlert.alert_type) && (
                    <span className="bg-amber-100 dark:bg-amber-950 text-amber-700 dark:text-amber-400 text-[10px] font-bold px-2 py-0.5 rounded-full">
                      REMOVAL
                    </span>
                  )}
                </h3>
                <p className="text-xs text-slate-400">{selectedAlert.alert_type}</p>
              </div>
              <button
                onClick={() => setSelectedAlert(null)}
                className="p-2 rounded-full hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-500"
              >
                <X className="w-5 h-5" />
              </button>
            </div>

            <div className="space-y-3">
              <div className="p-3 bg-red-50 dark:bg-red-950/30 border border-red-200 dark:border-red-900/40 rounded-2xl text-xs text-red-700 dark:text-red-300">
                {selectedAlert.message}
              </div>

              {selectedAlert.evidence_snapshot_url && (
                <div>
                  <label className="block text-xs font-semibold text-slate-400 uppercase mb-1">
                    Cart Camera Removal Evidence Snapshot
                  </label>
                  <img
                    src={selectedAlert.evidence_snapshot_url}
                    alt="Evidence"
                    className="w-full h-44 object-cover rounded-2xl border border-slate-200 dark:border-slate-700 shadow-sm"
                  />
                </div>
              )}

              <div>
                <label className="block text-xs font-semibold text-slate-600 dark:text-slate-300 mb-1">
                  Staff Resolution Notes / Removal Reason *
                </label>
                <textarea
                  rows={3}
                  value={resolutionNotes}
                  onChange={(e) => setResolutionNotes(e.target.value)}
                  placeholder="e.g. Associate inspected basket and verified item was returned to shelf."
                  className="w-full bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 text-slate-900 dark:text-white text-xs rounded-xl p-3 focus:outline-none focus:ring-2 focus:ring-emerald-500"
                />
              </div>
            </div>

            <div className="flex flex-col sm:flex-row gap-2 pt-2">
              <button
                onClick={() => handleResolve('DISMISSED')}
                disabled={loading || forceRemoveLoading}
                className="flex-1 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 text-slate-700 dark:text-slate-200 text-xs font-semibold py-2.5 rounded-xl transition-all"
              >
                Dismiss
              </button>

              {/* Force Remove button in modal if alert is tied to a session */}
              {selectedAlert.session_id && (
                <button
                  type="button"
                  onClick={() => handleForceRemoveFromAlert(selectedAlert, resolutionNotes)}
                  disabled={loading || forceRemoveLoading}
                  className="flex-1 bg-red-600 hover:bg-red-700 text-white text-xs font-semibold py-2.5 rounded-xl shadow-md shadow-red-600/30 transition-all flex items-center justify-center gap-1.5"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                  {forceRemoveLoading ? 'Removing...' : 'Force Remove Item'}
                </button>
              )}

              <button
                onClick={() => handleResolve('RESOLVED')}
                disabled={loading || forceRemoveLoading}
                className="flex-1 bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-semibold py-2.5 rounded-xl shadow-md shadow-emerald-600/30 transition-all"
              >
                Confirm Resolution
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
