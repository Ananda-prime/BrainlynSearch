import React, { useCallback, useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { apiFetch } from '../lib/api';
import { formatRoleLabel, useAuth } from '../context/AuthContext';

const STATUS_STYLE = {
  queued: { label: 'Queued (Unassigned)', bg: 'rgba(245,158,11,0.14)', color: '#b45309' },
  assigned: { label: 'Assigned to Advocates', bg: 'rgba(37,99,235,0.12)', color: '#2563eb' },
  in_progress: { label: 'Verification In Progress', bg: 'rgba(14,165,233,0.14)', color: '#0284c7' },
  pending_qa_review: { label: 'Ready for Final QA Sign-Off', bg: 'rgba(124,58,237,0.14)', color: '#7c3aed' },
  delivered: { label: 'Verified & Delivered', bg: 'rgba(16,185,129,0.14)', color: '#059669' },
  submitted: { label: 'Submitted', bg: 'rgba(124,58,237,0.14)', color: '#7c3aed' },
  rework_requested: { label: 'Rework Requested', bg: 'rgba(239,68,68,0.14)', color: '#dc2626' },
  approved: { label: 'Approved', bg: 'rgba(16,185,129,0.14)', color: '#059669' },
};

export default function AdvocateManagementPage() {
  const { isSuperAdmin } = useAuth();
  const navigate = useNavigate();

  const [tab, setTab] = useState('team'); // 'team' | 'requests'
  const [statusFilter, setStatusFilter] = useState('all');
  const [requests, setRequests] = useState([]);
  const [kpis, setKpis] = useState({});
  const [advocates, setAdvocates] = useState([]);
  const [loading, setLoading] = useState(true);
  const [notice, setNotice] = useState(null);
  const [expandedReqId, setExpandedReqId] = useState(null);

  // Add advocate modal
  const [showAddModal, setShowAddModal] = useState(false);
  const [newAdv, setNewAdv] = useState({
    full_name: '',
    email: '',
    password: '',
    role: 'qc_advocate_user',
    phone: '',
    max_daily_capacity: 150,
  });
  const [savingAdv, setSavingAdv] = useState(false);

  // QA Approve & Dispatch modal
  const [dispatchReq, setDispatchReq] = useState(null);
  const [qaNotes, setQaNotes] = useState('');
  const [dispatching, setDispatching] = useState(false);

  // Reassign state per task
  const [reassignMap, setReassignMap] = useState({});

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const [reqRes, advRes] = await Promise.all([
        apiFetch(`/api/qc/admin/requests${statusFilter !== 'all' ? `?status=${encodeURIComponent(statusFilter)}` : ''}`),
        apiFetch('/api/qc/advocates'),
      ]);
      setRequests(reqRes?.requests || []);
      setKpis(reqRes?.kpis || {});
      setAdvocates(advRes?.advocates || []);
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Failed to load Advocate Management data.' });
    } finally {
      setLoading(false);
    }
  }, [statusFilter]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  const handleCreateAdvocate = async (e) => {
    e.preventDefault();
    setNotice(null);
    setSavingAdv(true);
    try {
      await apiFetch('/api/qc/advocates', { method: 'POST', body: newAdv });
      setNotice({ type: 'success', msg: `Created ${formatRoleLabel(newAdv.role)} account for ${newAdv.email}.` });
      setShowAddModal(false);
      setNewAdv({ full_name: '', email: '', password: '', role: 'qc_advocate_user', phone: '', max_daily_capacity: 150 });
      await loadAll();
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Could not create advocate account.' });
    } finally {
      setSavingAdv(false);
    }
  };

  const handleToggleAvailability = async (adv) => {
    setNotice(null);
    try {
      await apiFetch(`/api/qc/advocates/${adv.id}`, {
        method: 'PUT',
        body: { is_available: !adv.is_available },
      });
      setNotice({
        type: 'success',
        msg: `${adv.full_name || adv.email} marked as ${!adv.is_available ? 'Available' : 'On Leave / Unavailable'}.`,
      });
      await loadAll();
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Failed to update availability.' });
    }
  };

  const handleDeleteAdvocate = async (adv) => {
    if (!window.confirm(`Delete advocate ${adv.email}?`)) return;
    setNotice(null);
    try {
      await apiFetch(`/api/qc/advocates/${adv.id}`, { method: 'DELETE' });
      setNotice({ type: 'success', msg: `Deleted ${adv.email}.` });
      await loadAll();
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Could not delete advocate.' });
    }
  };

  const handleAutoSplit = async (reqId) => {
    setNotice(null);
    try {
      const res = await apiFetch(`/api/qc/admin/requests/${reqId}/auto-split`, { method: 'POST', body: {} });
      setNotice({
        type: 'success',
        msg: `Auto-split ${res.total_assigned} case(s) across ${res.slices?.length || 0} available advocate(s).`,
      });
      await loadAll();
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Auto-split failed. Ensure at least one QC Advocate User is available.' });
    }
  };

  const handleReassignTask = async (taskId) => {
    const targetId = Number(reassignMap[taskId]);
    if (!targetId) return;
    setNotice(null);
    try {
      await apiFetch(`/api/qc/admin/tasks/${taskId}/reassign`, {
        method: 'POST',
        body: { target_advocate_id: targetId, reason: 'Admin workload rebalance' },
      });
      setNotice({ type: 'success', msg: `Task slice #${taskId} reassigned successfully.` });
      await loadAll();
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Failed to reassign task slice.' });
    }
  };

  const handleRequestRework = async (taskId) => {
    const notes = window.prompt('Enter rework instructions for the advocate:');
    if (!notes || !notes.trim()) return;
    setNotice(null);
    try {
      await apiFetch(`/api/qc/admin/tasks/${taskId}/rework`, {
        method: 'POST',
        body: { rework_notes: notes.trim() },
      });
      setNotice({ type: 'success', msg: `Rework requested on slice #${taskId}.` });
      await loadAll();
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Could not request rework.' });
    }
  };

  const handleApproveDispatch = async (e) => {
    e.preventDefault();
    if (!dispatchReq) return;
    setDispatching(true);
    setNotice(null);
    try {
      const res = await apiFetch(`/api/qc/admin/requests/${dispatchReq.id}/approve-dispatch`, {
        method: 'POST',
        body: { admin_qa_notes: qaNotes.trim() || null },
      });
      setNotice({
        type: 'success',
        msg: `Verified report for ${res.request_code} approved and dispatched to customer!`,
      });
      setDispatchReq(null);
      setQaNotes('');
      await loadAll();
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Failed to approve & dispatch report.' });
    } finally {
      setDispatching(false);
    }
  };

  const openVerifiedReportPreview = async (reqId) => {
    try {
      const res = await apiFetch(`/api/qc/requests/${reqId}/report`);
      if (res?.report) {
        sessionStorage.setItem('wd_react_report_payload', JSON.stringify(res.report));
        navigate('/report');
      }
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Could not load report preview.' });
    }
  };

  const qcUsers = advocates.filter((a) => a.role === 'qc_advocate_user' && a.is_approved);

  return (
    <div style={{ maxWidth: 1240, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '1rem' }}>
        <div>
          <h2 style={{ margin: 0, fontSize: '1.55rem', fontWeight: 800 }}>Legal Advocate Management &amp; QC Monitor</h2>
          <p style={{ margin: '0.25rem 0 0', fontSize: '0.86rem', color: 'var(--text-secondary)' }}>
            Internal Watch Dog AI Legal Team — auto-split customer case lists, monitor advocate progress, and dispatch verified reports.
          </p>
        </div>
        <div style={{ display: 'flex', gap: '0.6rem', flexWrap: 'wrap' }}>
          <button type="button" className="wd-btn-secondary" onClick={loadAll}>
            ↻ Refresh
          </button>
          {isSuperAdmin && (
            <button type="button" className="wd-btn-primary" onClick={() => setShowAddModal(true)}>
              + Add Advocate
            </button>
          )}
        </div>
      </div>

      {notice && <div className={`wd-notice ${notice.type}`}>{notice.msg}</div>}

      {/* KPI Cards */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '0.85rem' }}>
        <div className="wd-card" style={{ padding: '1rem 1.2rem' }}>
          <div style={{ fontSize: '0.72rem', fontWeight: 700, color: 'var(--text-secondary)' }}>TOTAL QC REQUESTS</div>
          <div style={{ fontSize: '1.5rem', fontWeight: 800, color: '#2563eb' }}>{kpis.total_requests || 0}</div>
        </div>
        <div className="wd-card" style={{ padding: '1rem 1.2rem' }}>
          <div style={{ fontSize: '0.72rem', fontWeight: 700, color: 'var(--text-secondary)' }}>ACTIVE IN PROGRESS</div>
          <div style={{ fontSize: '1.5rem', fontWeight: 800, color: '#0284c7' }}>{kpis.active_requests || 0}</div>
        </div>
        <div className="wd-card" style={{ padding: '1rem 1.2rem' }}>
          <div style={{ fontSize: '0.72rem', fontWeight: 700, color: 'var(--text-secondary)' }}>READY FOR QA SIGN-OFF</div>
          <div style={{ fontSize: '1.5rem', fontWeight: 800, color: '#7c3aed' }}>{kpis.pending_qa || 0}</div>
        </div>
        <div className="wd-card" style={{ padding: '1rem 1.2rem' }}>
          <div style={{ fontSize: '0.72rem', fontWeight: 700, color: 'var(--text-secondary)' }}>DELIVERED REPORTS</div>
          <div style={{ fontSize: '1.5rem', fontWeight: 800, color: '#059669' }}>{kpis.delivered_requests || 0}</div>
        </div>
        <div className="wd-card" style={{ padding: '1rem 1.2rem' }}>
          <div style={{ fontSize: '0.72rem', fontWeight: 700, color: 'var(--text-secondary)' }}>CASES VERIFIED</div>
          <div style={{ fontSize: '1.5rem', fontWeight: 800 }}>
            {kpis.completed_cases || 0} <span style={{ fontSize: '0.9rem', color: 'var(--text-secondary)' }}>/ {kpis.total_cases || 0}</span>
          </div>
        </div>
      </div>

      {/* Tabs */}
      <div style={{ display: 'flex', gap: '0.5rem', borderBottom: '1px solid var(--border)', paddingBottom: '0.5rem' }}>
        <button
          type="button"
          className={tab === 'team' ? 'wd-btn-primary' : 'wd-btn-secondary'}
          style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}
          onClick={() => setTab('team')}
        >
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <path d="M12 3v18" /><path d="M5 7h14" /><path d="M3 13l2-6 2 6a2 2 0 0 1-4 0z" /><path d="M17 13l2-6 2 6a2 2 0 0 1-4 0z" /><path d="M8 21h8" />
          </svg>
          <span>Legal Advocate Team ({advocates.length})</span>
        </button>
        <button
          type="button"
          className={tab === 'requests' ? 'wd-btn-primary' : 'wd-btn-secondary'}
          style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}
          onClick={() => setTab('requests')}
        >
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2" /><rect x="8" y="2" width="8" height="4" rx="1" ry="1" /><line x1="8" y1="11" x2="16" y2="11" /><line x1="8" y1="15" x2="13" y2="15" />
          </svg>
          <span>Verification Requests &amp; Task Splits ({requests.length})</span>
        </button>
      </div>

      {/* TAB 1: VERIFICATION REQUESTS */}
      {tab === 'requests' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
          <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
            {['all', 'queued', 'assigned', 'in_progress', 'pending_qa_review', 'delivered'].map((st) => (
              <button
                key={st}
                type="button"
                className={statusFilter === st ? 'wd-btn-primary' : 'wd-btn-secondary'}
                style={{ fontSize: '0.78rem', padding: '0.4rem 0.75rem' }}
                onClick={() => setStatusFilter(st)}
              >
                {st === 'all' ? 'All' : STATUS_STYLE[st]?.label || st}
              </button>
            ))}
          </div>

          {loading ? (
            <div className="wd-card" style={{ textAlign: 'center', padding: '2rem', color: 'var(--text-secondary)' }}>
              Loading verification requests...
            </div>
          ) : requests.length === 0 ? (
            <div className="wd-card" style={{ textAlign: 'center', padding: '2rem', color: 'var(--text-secondary)' }}>
              No legal verification requests found in this view.
            </div>
          ) : (
            requests.map((r) => {
              const st = STATUS_STYLE[r.status] || { label: r.status, bg: '#f1f5f9', color: '#475569' };
              const pct = r.total_cases > 0 ? Math.round((r.completed_cases / r.total_cases) * 100) : 0;
              const isOpen = expandedReqId === r.id;

              return (
                <div key={r.id} className="wd-card" style={{ display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: '0.75rem' }}>
                    <div>
                      <div style={{ display: 'flex', alignItems: 'center', gap: '0.6rem', flexWrap: 'wrap' }}>
                        <strong style={{ fontFamily: 'JetBrains Mono, monospace', fontSize: '0.95rem' }}>{r.request_code}</strong>
                        <span style={{ fontSize: '0.72rem', fontWeight: 800, padding: '0.18rem 0.55rem', borderRadius: 999, background: st.bg, color: st.color }}>
                          {st.label}
                        </span>
                        <span style={{ fontSize: '0.76rem', color: 'var(--text-secondary)' }}>
                          {r.source_type === 'batch_screener' ? 'Batch Roster' : 'Single Search'}
                        </span>
                      </div>
                      <div style={{ marginTop: 4, fontSize: '0.92rem', fontWeight: 700 }}>
                        Query: {r.search_query || 'Batch'} {r.state_name ? `(${r.state_name}${r.district_name ? `, ${r.district_name}` : ''})` : ''}
                      </div>
                      <div style={{ fontSize: '0.8rem', color: 'var(--text-secondary)' }}>
                        Customer: <strong>{r.customer_name || r.customer_email}</strong> ({r.customer_org_name || 'Individual'}) • Submitted{' '}
                        {r.created_at ? new Date(r.created_at).toLocaleString('en-IN') : '—'}
                      </div>
                    </div>

                    <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
                      {r.status === 'queued' && (
                        <button type="button" className="wd-btn-primary" onClick={() => handleAutoSplit(r.id)}>
                          ⚡ Auto-Split Across Advocates
                        </button>
                      )}
                      {r.status === 'pending_qa_review' && (
                        <button
                          type="button"
                          className="wd-btn-primary"
                          style={{ background: '#059669' }}
                          onClick={() => {
                            setDispatchReq(r);
                            setQaNotes('');
                          }}
                        >
                          ✓ Approve &amp; Send to Customer
                        </button>
                      )}
                      <button type="button" className="wd-btn-secondary" onClick={() => openVerifiedReportPreview(r.id)}>
                        Preview Report
                      </button>
                      <button type="button" className="wd-btn-secondary" onClick={() => setExpandedReqId(isOpen ? null : r.id)}>
                        {isOpen ? 'Hide Slices ▲' : `View Slices (${r.tasks?.length || 0}) ▼`}
                      </button>
                    </div>
                  </div>

                  {/* Progress bar + summary */}
                  <div>
                    <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '0.78rem', fontWeight: 700, marginBottom: 4 }}>
                      <span>
                        Progress: {r.completed_cases} / {r.total_cases} cases ({pct}%)
                      </span>
                      <span>
                        <span style={{ color: '#dc2626' }}>Confirmed: {r.confirmed_count}</span> •{' '}
                        <span style={{ color: '#059669' }}>False Positive: {r.false_positive_count}</span> •{' '}
                        <span style={{ color: '#d97706' }}>Inconclusive: {r.inconclusive_count}</span>
                      </span>
                    </div>
                    <div style={{ height: 8, borderRadius: 999, background: 'var(--bg-subtle)', overflow: 'hidden' }}>
                      <div style={{ width: `${pct}%`, height: '100%', background: pct === 100 ? '#10b981' : '#2563eb', transition: 'width 0.3s' }} />
                    </div>
                  </div>

                  {/* Expandable Advocate Slices */}
                  {isOpen && (
                    <div style={{ borderTop: '1px solid var(--border)', paddingTop: '0.75rem', overflowX: 'auto' }}>
                      {!r.tasks || r.tasks.length === 0 ? (
                        <div style={{ fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
                          Not split yet. Add active QC Advocate Users and click <strong>Auto-Split Across Advocates</strong>.
                        </div>
                      ) : (
                        <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8rem' }}>
                          <thead>
                            <tr style={{ borderBottom: '1px solid var(--border)', textAlign: 'left', color: 'var(--text-secondary)' }}>
                              <th style={{ padding: '0.5rem' }}>Slice</th>
                              <th style={{ padding: '0.5rem' }}>Assigned Advocate</th>
                              <th style={{ padding: '0.5rem' }}>Progress</th>
                              <th style={{ padding: '0.5rem' }}>Status</th>
                              <th style={{ padding: '0.5rem' }}>Actions</th>
                            </tr>
                          </thead>
                          <tbody>
                            {r.tasks.map((t) => {
                              const tst = STATUS_STYLE[t.status] || { label: t.status, bg: '#f1f5f9', color: '#475569' };
                              return (
                                <tr key={t.id} style={{ borderBottom: '1px solid var(--border)' }}>
                                  <td style={{ padding: '0.5rem', fontWeight: 700 }}>#{t.slice_index}</td>
                                  <td style={{ padding: '0.5rem' }}>
                                    <div style={{ fontWeight: 700 }}>{t.advocate_name}</div>
                                    <div style={{ fontSize: '0.74rem', color: 'var(--text-secondary)' }}>{t.advocate_email}</div>
                                  </td>
                                  <td style={{ padding: '0.5rem', fontWeight: 700 }}>
                                    {t.completed_count} / {t.assigned_count}
                                  </td>
                                  <td style={{ padding: '0.5rem' }}>
                                    <span style={{ fontSize: '0.7rem', fontWeight: 800, padding: '0.15rem 0.45rem', borderRadius: 999, background: tst.bg, color: tst.color }}>
                                      {tst.label}
                                    </span>
                                  </td>
                                  <td style={{ padding: '0.5rem', display: 'flex', gap: '0.4rem', alignItems: 'center', flexWrap: 'wrap' }}>
                                    {r.status !== 'delivered' && qcUsers.length > 1 && (
                                      <>
                                        <select
                                          className="wd-input"
                                          style={{ width: 170, padding: '0.25rem 0.4rem', fontSize: '0.76rem' }}
                                          value={reassignMap[t.id] || ''}
                                          onChange={(e) => setReassignMap((m) => ({ ...m, [t.id]: e.target.value }))}
                                        >
                                          <option value="">Reassign to...</option>
                                          {qcUsers
                                            .filter((u) => u.id !== t.advocate_user_id)
                                            .map((u) => (
                                              <option key={u.id} value={u.id}>
                                                {u.full_name || u.email} ({u.pending_cases} pending)
                                              </option>
                                            ))}
                                        </select>
                                        <button
                                          type="button"
                                          className="wd-btn-secondary"
                                          style={{ padding: '0.25rem 0.55rem', fontSize: '0.74rem' }}
                                          disabled={!reassignMap[t.id]}
                                          onClick={() => handleReassignTask(t.id)}
                                        >
                                          Move
                                        </button>
                                      </>
                                    )}
                                    {t.status === 'submitted' && r.status !== 'delivered' && (
                                      <button
                                        type="button"
                                        className="wd-btn-secondary"
                                        style={{ padding: '0.25rem 0.55rem', fontSize: '0.74rem', color: '#dc2626', borderColor: '#fca5a5' }}
                                        onClick={() => handleRequestRework(t.id)}
                                      >
                                        Request Rework
                                      </button>
                                    )}
                                  </td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      )}
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      )}

      {/* TAB 2: LEGAL ADVOCATE TEAM */}
      {tab === 'team' && (
        <div className="wd-card" style={{ overflowX: 'auto' }}>
          {advocates.length === 0 ? (
            <div style={{ textAlign: 'center', padding: '2rem', color: 'var(--text-secondary)' }}>
              No internal Legal QC Advocates added yet. Click <strong>+ Add Advocate</strong> to create your legal team.
            </div>
          ) : (
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.83rem' }}>
              <thead>
                <tr style={{ borderBottom: '1px solid var(--border)', textAlign: 'left', color: 'var(--text-secondary)' }}>
                  <th style={{ padding: '0.6rem' }}>Advocate</th>
                  <th style={{ padding: '0.6rem' }}>Role</th>
                  <th style={{ padding: '0.6rem' }}>Availability</th>
                  <th style={{ padding: '0.6rem' }}>Active Slices</th>
                  <th style={{ padding: '0.6rem' }}>Pending Cases</th>
                  <th style={{ padding: '0.6rem' }}>Verified Cases</th>
                  <th style={{ padding: '0.6rem' }}>Actions</th>
                </tr>
              </thead>
              <tbody>
                {advocates.map((adv) => (
                  <tr key={adv.id} style={{ borderBottom: '1px solid var(--border)' }}>
                    <td style={{ padding: '0.65rem 0.6rem' }}>
                      <div style={{ fontWeight: 700 }}>{adv.full_name || '—'}</div>
                      <div style={{ fontSize: '0.76rem', color: 'var(--text-secondary)' }}>{adv.email}</div>
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem' }}>
                      <span
                        style={{
                          fontSize: '0.72rem',
                          fontWeight: 800,
                          padding: '0.18rem 0.55rem',
                          borderRadius: 999,
                          background: adv.role === 'qc_advocate_admin' ? 'rgba(124,58,237,0.14)' : 'rgba(16,185,129,0.14)',
                          color: adv.role === 'qc_advocate_admin' ? '#7c3aed' : '#059669',
                        }}
                      >
                        {formatRoleLabel(adv.role)}
                      </span>
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem' }}>
                      <button
                        type="button"
                        className="wd-btn-secondary"
                        style={{
                          padding: '0.22rem 0.6rem',
                          fontSize: '0.74rem',
                          borderColor: adv.is_available ? '#10b981' : '#f59e0b',
                          color: adv.is_available ? '#059669' : '#b45309',
                        }}
                        onClick={() => handleToggleAvailability(adv)}
                      >
                        {adv.is_available ? '● Available' : '○ On Leave'}
                      </button>
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem', fontWeight: 700 }}>{adv.active_tasks || 0}</td>
                    <td style={{ padding: '0.65rem 0.6rem', fontWeight: 700, color: (adv.pending_cases || 0) > 0 ? '#d97706' : 'inherit' }}>
                      {adv.pending_cases || 0}
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem', fontWeight: 700, color: '#059669' }}>
                      {adv.completed_cases || 0}
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem' }}>
                      {isSuperAdmin && (
                        <button
                          type="button"
                          className="wd-btn-secondary"
                          style={{ padding: '0.25rem 0.6rem', fontSize: '0.75rem', color: '#dc2626', borderColor: '#fca5a5' }}
                          onClick={() => handleDeleteAdvocate(adv)}
                        >
                          Remove
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}

      {/* Add Advocate Modal (Super Admin Only) */}
      {showAddModal && (
        <div
          style={{
            position: 'fixed',
            inset: 0,
            background: 'rgba(15, 23, 42, 0.6)',
            zIndex: 1000,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: '1rem',
          }}
        >
          <form
            className="wd-card"
            onSubmit={handleCreateAdvocate}
            style={{ width: '100%', maxWidth: 480, display: 'flex', flexDirection: 'column', gap: '0.85rem' }}
          >
            <h3 style={{ margin: 0, fontSize: '1.15rem', fontWeight: 800 }}>Add Internal Legal QC Advocate</h3>
            <p style={{ margin: 0, fontSize: '0.8rem', color: 'var(--text-secondary)' }}>
              Accounts created here belong strictly to the Watch Dog AI Super Admin Legal QC team.
            </p>
            <input
              type="text"
              className="wd-input"
              placeholder="Full Name *"
              required
              value={newAdv.full_name}
              onChange={(e) => setNewAdv({ ...newAdv, full_name: e.target.value })}
            />
            <input
              type="email"
              className="wd-input"
              placeholder="Email Address *"
              required
              value={newAdv.email}
              onChange={(e) => setNewAdv({ ...newAdv, email: e.target.value })}
            />
            <input
              type="password"
              className="wd-input"
              placeholder="Initial Password (min 6 chars) *"
              required
              minLength={6}
              value={newAdv.password}
              onChange={(e) => setNewAdv({ ...newAdv, password: e.target.value })}
            />
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '0.75rem' }}>
              <div>
                <label style={{ display: 'block', fontSize: '0.74rem', fontWeight: 700, color: 'var(--text-secondary)', marginBottom: 4 }}>
                  Advocate Role *
                </label>
                <select
                  className="wd-input"
                  value={newAdv.role}
                  onChange={(e) => setNewAdv({ ...newAdv, role: e.target.value })}
                >
                  <option value="qc_advocate_user">QC Advocate User (Verifier)</option>
                  <option value="qc_advocate_admin">QC Advocate Admin (Team Head)</option>
                </select>
              </div>
              <div>
                <label style={{ display: 'block', fontSize: '0.74rem', fontWeight: 700, color: 'var(--text-secondary)', marginBottom: 4 }}>
                  Daily Case Capacity (cases/day)
                </label>
                <input
                  type="number"
                  className="wd-input"
                  min={10}
                  max={5000}
                  placeholder="e.g. 150"
                  value={newAdv.max_daily_capacity}
                  onChange={(e) => setNewAdv({ ...newAdv, max_daily_capacity: Number(e.target.value) })}
                />
              </div>
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.6rem', marginTop: '0.25rem' }}>
              <button type="button" className="wd-btn-secondary" onClick={() => setShowAddModal(false)} disabled={savingAdv}>
                Cancel
              </button>
              <button type="submit" className="wd-btn-primary" disabled={savingAdv}>
                {savingAdv ? 'Creating...' : 'Create Advocate Account'}
              </button>
            </div>
          </form>
        </div>
      )}

      {/* Approve & Dispatch Modal */}
      {dispatchReq && (
        <div
          style={{
            position: 'fixed',
            inset: 0,
            background: 'rgba(15, 23, 42, 0.6)',
            zIndex: 1000,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: '1rem',
          }}
        >
          <form
            className="wd-card"
            onSubmit={handleApproveDispatch}
            style={{ width: '100%', maxWidth: 500, display: 'flex', flexDirection: 'column', gap: '0.85rem' }}
          >
            <h3 style={{ margin: 0, fontSize: '1.15rem', fontWeight: 800 }}>
              Final QA Sign-Off — {dispatchReq.request_code}
            </h3>
            <div style={{ fontSize: '0.84rem', padding: '0.75rem', borderRadius: 10, background: 'var(--bg-subtle)' }}>
              <div><strong>Customer:</strong> {dispatchReq.customer_email}</div>
              <div style={{ marginTop: 4 }}>
                <strong>Summary:</strong> {dispatchReq.total_cases} Checked •{' '}
                <span style={{ color: '#dc2626', fontWeight: 700 }}>{dispatchReq.confirmed_count} Confirmed</span> •{' '}
                <span style={{ color: '#059669', fontWeight: 700 }}>{dispatchReq.false_positive_count} False Positives</span> •{' '}
                <span style={{ color: '#d97706', fontWeight: 700 }}>{dispatchReq.inconclusive_count} Inconclusive</span>
              </div>
            </div>
            <textarea
              className="wd-input"
              rows={3}
              placeholder="Optional Legal QC Head sign-off notes to include on the verified report..."
              value={qaNotes}
              onChange={(e) => setQaNotes(e.target.value)}
            />
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.6rem' }}>
              <button type="button" className="wd-btn-secondary" onClick={() => setDispatchReq(null)} disabled={dispatching}>
                Cancel
              </button>
              <button type="submit" className="wd-btn-primary" style={{ background: '#059669' }} disabled={dispatching}>
                {dispatching ? 'Dispatching...' : '✓ Approve & Send Verified Report'}
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}

