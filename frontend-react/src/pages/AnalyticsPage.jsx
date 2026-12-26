import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../lib/api';
import { useAuth } from '../context/AuthContext';

export default function AnalyticsPage() {
  const { isAdmin, user } = useAuth();
  const [usage, setUsage] = useState(null);
  const [logs, setLogs] = useState([]);
  const [billing, setBilling] = useState(null);
  const [billingMonth, setBillingMonth] = useState(() => new Date().toISOString().slice(0, 7));
  const [loading, setLoading] = useState(true);
  const [notice, setNotice] = useState(null);
  const [sendingInv, setSendingInv] = useState(false);

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const [uRes, lRes] = await Promise.all([
        apiFetch('/api/stats/usage').catch(() => null),
        apiFetch(`/api/stats/audit_logs?scope=${isAdmin ? 'admin' : 'user'}&metric_type=all`).catch(() => null),
      ]);
      setUsage(uRes);
      setLogs(lRes?.logs || lRes?.data || []);

      if (isAdmin) {
        const bRes = await apiFetch(
          `/api/admin/billing/report?entity_type=organization&billing_month=${encodeURIComponent(billingMonth)}`
        ).catch(() => null);
        setBilling(bRes);
      }
    } finally {
      setLoading(false);
    }
  }, [isAdmin, billingMonth]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  const handleSendInvoice = async () => {
    if (!billing) return;
    setSendingInv(true);
    setNotice(null);
    try {
      const res = await apiFetch('/api/admin/billing-report/send-email', {
        method: 'POST',
        body: {
          recipient_email: billing?.recipient_email || user?.email,
          billing_month: billingMonth,
          entity_name: billing?.entity_name || user?.organization_name || 'Watch Dog AI Client',
          total_searches: billing?.total_searches || 0,
          total_amount_inr: billing?.total_amount_inr || 0,
        },
      });
      setNotice({ type: 'success', msg: res?.message || 'Invoice sent via billing@watchdogai.in.' });
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Could not send invoice email.' });
    } finally {
      setSendingInv(false);
    }
  };

  const kpi = usage?.user_stats || usage?.admin_stats || usage || {};

  return (
    <div style={{ maxWidth: 1180, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '1rem' }}>
        <div>
          <h2 style={{ margin: 0, fontSize: '1.55rem', fontWeight: 800 }}>Analytics &amp; Billing</h2>
          <p style={{ margin: '0.25rem 0 0', fontSize: '0.86rem', color: 'var(--text-secondary)' }}>
            Real-time verification usage metrics, audit logs, and GST billing summary.
          </p>
        </div>
        <button type="button" className="wd-btn-secondary" onClick={loadAll}>
          Refresh Data
        </button>
      </div>

      {notice && <div className={`wd-notice ${notice.type}`}>{notice.msg}</div>}

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(210px, 1fr))', gap: '1rem' }}>
        {[
          { label: 'Total Searches', value: kpi.total_searches ?? kpi.searches ?? 0, color: '#2563eb' },
          { label: 'Reports Generated', value: kpi.total_reports ?? kpi.reports_generated ?? 0, color: '#059669' },
          { label: 'PDF Downloads', value: kpi.total_downloads ?? kpi.downloads ?? 0, color: '#7c3aed' },
          { label: 'Active Scope', value: isAdmin ? 'Admin Console' : 'My Workspace', color: '#0f172a' },
        ].map((item) => (
          <div key={item.label} className="wd-card" style={{ padding: '1.2rem 1.35rem' }}>
            <div style={{ fontSize: '0.76rem', fontWeight: 700, textTransform: 'uppercase', color: 'var(--text-secondary)' }}>
              {item.label}
            </div>
            <div style={{ fontSize: '1.65rem', fontWeight: 800, marginTop: 6, color: item.color }}>
              {loading ? '—' : item.value}
            </div>
          </div>
        ))}
      </div>

      {isAdmin && (
        <div className="wd-card">
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem', marginBottom: '1rem' }}>
            <div>
              <h3 style={{ margin: 0, fontSize: '1.05rem', fontWeight: 700 }}>Monthly Billing &amp; GST Invoice</h3>
              <p style={{ margin: '0.2rem 0 0', fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
                Issued from <code>billing@watchdogai.in</code>
              </p>
            </div>
            <div style={{ display: 'flex', gap: '0.6rem', alignItems: 'center' }}>
              <input
                type="month"
                className="wd-input"
                style={{ width: 165 }}
                value={billingMonth}
                onChange={(e) => setBillingMonth(e.target.value)}
              />
              <button type="button" className="wd-btn-primary" onClick={handleSendInvoice} disabled={sendingInv || !billing}>
                {sendingInv ? 'Sending...' : 'Send Invoice'}
              </button>
            </div>
          </div>

          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '0.85rem' }}>
            <div style={{ padding: '0.85rem', borderRadius: 10, background: 'var(--bg-subtle)', border: '1px solid var(--border)' }}>
              <div style={{ fontSize: '0.74rem', color: 'var(--text-secondary)' }}>Billable Searches</div>
              <div style={{ fontSize: '1.25rem', fontWeight: 800 }}>{billing?.total_searches ?? 0}</div>
            </div>
            <div style={{ padding: '0.85rem', borderRadius: 10, background: 'var(--bg-subtle)', border: '1px solid var(--border)' }}>
              <div style={{ fontSize: '0.74rem', color: 'var(--text-secondary)' }}>Reports / Downloads</div>
              <div style={{ fontSize: '1.25rem', fontWeight: 800 }}>{billing?.total_reports ?? 0}</div>
            </div>
            <div style={{ padding: '0.85rem', borderRadius: 10, background: 'var(--bg-subtle)', border: '1px solid var(--border)' }}>
              <div style={{ fontSize: '0.74rem', color: 'var(--text-secondary)' }}>Estimated Total (INR)</div>
              <div style={{ fontSize: '1.25rem', fontWeight: 800 }}>₹{billing?.total_amount_inr ?? 0}</div>
            </div>
          </div>
        </div>
      )}

      <div className="wd-card">
        <h3 style={{ margin: '0 0 0.9rem', fontSize: '1.05rem', fontWeight: 700 }}>Recent Verification Audit Log</h3>
        {loading ? (
          <div style={{ padding: '1.5rem', textAlign: 'center', color: 'var(--text-secondary)' }}>Loading audit logs...</div>
        ) : logs.length === 0 ? (
          <div style={{ padding: '1.5rem', textAlign: 'center', color: 'var(--text-secondary)' }}>No recent audit events recorded.</div>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.83rem' }}>
              <thead>
                <tr style={{ borderBottom: '1px solid var(--border)', textAlign: 'left', color: 'var(--text-secondary)' }}>
                  <th style={{ padding: '0.6rem' }}>Timestamp</th>
                  <th style={{ padding: '0.6rem' }}>User</th>
                  <th style={{ padding: '0.6rem' }}>Action / Query</th>
                  <th style={{ padding: '0.6rem' }}>Matches</th>
                </tr>
              </thead>
              <tbody>
                {logs.slice(0, 40).map((row, idx) => (
                  <tr key={row.id || idx} style={{ borderBottom: '1px solid var(--border)' }}>
                    <td style={{ padding: '0.65rem 0.6rem', whiteSpace: 'nowrap', color: 'var(--text-secondary)' }}>
                      {row.timestamp || row.created_at || '—'}
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem', fontWeight: 600 }}>{row.user_email || row.email || '—'}</td>
                    <td style={{ padding: '0.65rem 0.6rem' }}>{row.query_text || row.query || row.event_type || 'Search'}</td>
                    <td style={{ padding: '0.65rem 0.6rem', fontWeight: 700 }}>{row.result_count ?? row.matches ?? '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}

