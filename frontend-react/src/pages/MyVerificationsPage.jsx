import React, { useCallback, useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { apiFetch } from '../lib/api';

const CUSTOMER_STATUS = {
  queued: { label: 'Queued for Legal Team', bg: 'rgba(245,158,11,0.14)', color: '#b45309' },
  assigned: { label: 'Assigned to Legal Advocates', bg: 'rgba(37,99,235,0.12)', color: '#2563eb' },
  in_progress: { label: 'Under Legal Verification', bg: 'rgba(14,165,233,0.14)', color: '#0284c7' },
  pending_qa_review: { label: 'Final Legal QA Review', bg: 'rgba(124,58,237,0.14)', color: '#7c3aed' },
  delivered: { label: 'Verified Report Ready', bg: 'rgba(16,185,129,0.14)', color: '#059669' },
};

export default function MyVerificationsPage() {
  const navigate = useNavigate();
  const [requests, setRequests] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const loadRequests = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const res = await apiFetch('/api/qc/my-requests');
      setRequests(res?.requests || []);
    } catch (err) {
      setError(err.message || 'Could not load your verification requests.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadRequests();
  }, [loadRequests]);

  const openVerifiedReport = async (reqId) => {
    setError('');
    try {
      const res = await apiFetch(`/api/qc/requests/${reqId}/report`);
      if (res?.report) {
        sessionStorage.setItem('wd_react_report_payload', JSON.stringify(res.report));
        navigate('/report');
      }
    } catch (err) {
      setError(err.message || 'Could not open verified report.');
    }
  };

  return (
    <div style={{ maxWidth: 1120, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '1rem' }}>
        <div>
          <h2 style={{ margin: 0, fontSize: '1.55rem', fontWeight: 800 }}>My Legal Verification Requests</h2>
          <p style={{ margin: '0.25rem 0 0', fontSize: '0.86rem', color: 'var(--text-secondary)' }}>
            Track court record lists submitted to our Advocate QC Team and download your verified legal reports once ready.
          </p>
        </div>
        <button type="button" className="wd-btn-secondary" onClick={loadRequests}>
          ↻ Refresh Status
        </button>
      </div>

      {error && <div className="wd-notice error">{error}</div>}

      {loading ? (
        <div className="wd-card" style={{ textAlign: 'center', padding: '2rem', color: 'var(--text-secondary)' }}>
          Loading your verification requests...
        </div>
      ) : requests.length === 0 ? (
        <div className="wd-card" style={{ textAlign: 'center', padding: '2.5rem' }}>
          <h3 style={{ marginTop: 0 }}>No Legal Verification Requests Yet</h3>
          <p style={{ color: 'var(--text-secondary)', fontSize: '0.88rem' }}>
            When you run a search and click <strong>Yes — Verify with Legal Team</strong>, your request will appear here with live progress.
          </p>
          <button type="button" className="wd-btn-primary" onClick={() => navigate('/app')}>
            Go to Interactive Search
          </button>
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.9rem' }}>
          {requests.map((r) => {
            const st = CUSTOMER_STATUS[r.status] || { label: r.status, bg: '#f1f5f9', color: '#475569' };
            const pct = r.total_cases > 0 ? Math.round((r.completed_cases / r.total_cases) * 100) : 0;
            return (
              <div key={r.id} className="wd-card" style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem' }}>
                  <div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.6rem', flexWrap: 'wrap' }}>
                      <strong style={{ fontFamily: 'JetBrains Mono, monospace' }}>{r.request_code}</strong>
                      <span style={{ fontSize: '0.72rem', fontWeight: 800, padding: '0.18rem 0.55rem', borderRadius: 999, background: st.bg, color: st.color }}>
                        {st.label}
                      </span>
                    </div>
                    <div style={{ marginTop: 4, fontSize: '0.95rem', fontWeight: 700 }}>
                      {r.search_query || 'Batch Verification'} {r.state_name ? `(${r.state_name})` : ''}
                    </div>
                    <div style={{ fontSize: '0.78rem', color: 'var(--text-secondary)' }}>
                      Submitted: {r.created_at ? new Date(r.created_at).toLocaleString('en-IN') : '—'} • {r.total_cases} potential record(s)
                    </div>
                  </div>

                  {r.status === 'delivered' ? (
                    <button
                      type="button"
                      className="wd-btn-primary"
                      style={{ background: '#059669' }}
                      onClick={() => openVerifiedReport(r.id)}
                    >
                      ✓ View / Download Verified Report
                    </button>
                  ) : (
                    <span style={{ fontSize: '0.8rem', fontWeight: 700, color: 'var(--text-secondary)' }}>
                      Legal team verifying ({pct}%)...
                    </span>
                  )}
                </div>

                <div style={{ height: 7, borderRadius: 999, background: 'var(--bg-subtle)', overflow: 'hidden' }}>
                  <div style={{ width: `${pct}%`, height: '100%', background: r.status === 'delivered' ? '#10b981' : '#2563eb' }} />
                </div>

                {r.status === 'delivered' && (
                  <div style={{ display: 'flex', gap: '1.25rem', flexWrap: 'wrap', fontSize: '0.82rem', fontWeight: 700 }}>
                    <span style={{ color: '#dc2626' }}>Confirmed Matches: {r.confirmed_count}</span>
                    <span style={{ color: '#059669' }}>False Positives Ruled Out: {r.false_positive_count}</span>
                    <span style={{ color: '#d97706' }}>Inconclusive: {r.inconclusive_count}</span>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

