import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../lib/api';

const BASIS_OPTIONS = [
  { value: '', label: 'Select verification basis...' },
  { value: 'order_pdf_checked', label: 'Order / Judgment PDF Checked' },
  { value: 'party_address_mismatch', label: 'Party Address / District Mismatch' },
  { value: 'father_name_mismatch', label: "Father's / Spouse's Name Mismatch" },
  { value: 'entity_not_individual', label: 'Corporate / Govt Entity (Not Individual)' },
  { value: 'age_mismatch', label: 'Age / DOB Mismatch' },
  { value: 'manual_court_check', label: 'Manual eCourts / Advocate Verification' },
];

export default function QcWorkbenchPage() {
  const [tasks, setTasks] = useState([]);
  const [loading, setLoading] = useState(true);
  const [notice, setNotice] = useState(null);

  const [activeTask, setActiveTask] = useState(null);
  const [items, setItems] = useState([]);
  const [loadingItems, setLoadingItems] = useState(false);
  const [selectedIds, setSelectedIds] = useState(new Set());
  const [bulkVerdict, setBulkVerdict] = useState('false_positive');
  const [bulkBasis, setBulkBasis] = useState('party_address_mismatch');
  const [bulkRemarks, setBulkRemarks] = useState('');
  const [submittingSlice, setSubmittingSlice] = useState(false);

  // Local edits for remarks/basis per item
  const [drafts, setDrafts] = useState({});

  const loadTasks = useCallback(async () => {
    setLoading(true);
    try {
      const res = await apiFetch('/api/qc/workbench/tasks');
      setTasks(res?.tasks || []);
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Could not load assigned verification tasks.' });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadTasks();
  }, [loadTasks]);

  const openTask = async (task) => {
    setActiveTask(task);
    setLoadingItems(true);
    setSelectedIds(new Set());
    setNotice(null);
    try {
      const res = await apiFetch(`/api/qc/workbench/tasks/${task.id}/items`);
      setActiveTask(res?.task || task);
      const list = res?.items || [];
      setItems(list);
      const initDrafts = {};
      list.forEach((it) => {
        initDrafts[it.id] = {
          verdict: it.verdict || 'pending',
          verification_basis: it.verification_basis || '',
          advocate_remarks: it.advocate_remarks || '',
        };
      });
      setDrafts(initDrafts);
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Failed to load case items.' });
    } finally {
      setLoadingItems(false);
    }
  };

  const saveSingleItem = async (itemId, override = {}) => {
    const d = { ...(drafts[itemId] || {}), ...override };
    setDrafts((prev) => ({ ...prev, [itemId]: d }));
    try {
      await apiFetch(`/api/qc/workbench/items/${itemId}`, {
        method: 'PUT',
        body: {
          verdict: d.verdict || 'pending',
          verification_basis: d.verification_basis || null,
          advocate_remarks: d.advocate_remarks || null,
        },
      });
      setItems((prev) =>
        prev.map((it) => (it.id === itemId ? { ...it, ...d } : it))
      );
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Failed to save verdict.' });
    }
  };

  const applyBulkVerdict = async () => {
    if (!activeTask || selectedIds.size === 0) return;
    setNotice(null);
    try {
      const ids = Array.from(selectedIds);
      await apiFetch(`/api/qc/workbench/tasks/${activeTask.id}/bulk-verdict`, {
        method: 'POST',
        body: {
          item_ids: ids,
          verdict: bulkVerdict,
          verification_basis: bulkBasis || null,
          advocate_remarks: bulkRemarks.trim() || null,
        },
      });
      setNotice({ type: 'success', msg: `Updated ${ids.length} selected case(s) to ${bulkVerdict.replace('_', ' ')}.` });
      await openTask(activeTask);
      await loadTasks();
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Bulk update failed.' });
    }
  };

  const handleSubmitSlice = async () => {
    if (!activeTask) return;
    setSubmittingSlice(true);
    setNotice(null);
    try {
      const res = await apiFetch(`/api/qc/workbench/tasks/${activeTask.id}/submit`, { method: 'POST' });
      setNotice({
        type: 'success',
        msg:
          res?.request_progress?.status === 'pending_qa_review'
            ? 'Slice submitted! All slices for this request are now complete and sent to QC Advocate Admin for Final Sign-Off.'
            : 'Slice submitted successfully for QC Admin review!',
      });
      setActiveTask(null);
      await loadTasks();
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Could not submit slice.' });
    } finally {
      setSubmittingSlice(false);
    }
  };

  const toggleAll = () => {
    if (selectedIds.size === items.length) {
      setSelectedIds(new Set());
    } else {
      setSelectedIds(new Set(items.map((i) => i.id)));
    }
  };

  const pendingInActive = items.filter((i) => (drafts[i.id]?.verdict || i.verdict) === 'pending').length;

  return (
    <div style={{ maxWidth: 1240, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '1rem' }}>
        <div>
          <h2 style={{ margin: 0, fontSize: '1.55rem', fontWeight: 800 }}>Legal QC Advocate Workbench</h2>
          <p style={{ margin: '0.25rem 0 0', fontSize: '0.86rem', color: 'var(--text-secondary)' }}>
            Cross-verify your assigned court record slices, mark Confirmed Matches vs. False Positives, and submit for final sign-off.
          </p>
        </div>
        {activeTask ? (
          <button type="button" className="wd-btn-secondary" onClick={() => setActiveTask(null)}>
            ← Back to Assigned Slices
          </button>
        ) : (
          <button type="button" className="wd-btn-secondary" onClick={loadTasks}>
            ↻ Refresh Tasks
          </button>
        )}
      </div>

      {notice && <div className={`wd-notice ${notice.type}`}>{notice.msg}</div>}

      {/* TASK LIST VIEW */}
      {!activeTask && (
        <div className="wd-card" style={{ overflowX: 'auto' }}>
          {loading ? (
            <div style={{ textAlign: 'center', padding: '2rem', color: 'var(--text-secondary)' }}>Loading assigned tasks...</div>
          ) : tasks.length === 0 ? (
            <div style={{ textAlign: 'center', padding: '2rem', color: 'var(--text-secondary)' }}>
              No verification slices assigned to you right now.
            </div>
          ) : (
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.84rem' }}>
              <thead>
                <tr style={{ borderBottom: '1px solid var(--border)', textAlign: 'left', color: 'var(--text-secondary)' }}>
                  <th style={{ padding: '0.6rem' }}>Request Code</th>
                  <th style={{ padding: '0.6rem' }}>Subject / Query</th>
                  <th style={{ padding: '0.6rem' }}>Slice</th>
                  <th style={{ padding: '0.6rem' }}>Progress</th>
                  <th style={{ padding: '0.6rem' }}>Status</th>
                  <th style={{ padding: '0.6rem' }}>Action</th>
                </tr>
              </thead>
              <tbody>
                {tasks.map((t) => (
                  <tr key={t.id} style={{ borderBottom: '1px solid var(--border)' }}>
                    <td style={{ padding: '0.65rem 0.6rem', fontFamily: 'JetBrains Mono, monospace', fontWeight: 700 }}>
                      {t.request_code}
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem' }}>
                      <div style={{ fontWeight: 700 }}>{t.search_query || 'Batch'}</div>
                      <div style={{ fontSize: '0.75rem', color: 'var(--text-secondary)' }}>
                        {t.state_name || 'All States'} • Customer: {t.customer_org_name || t.customer_name}
                      </div>
                      {t.rework_notes && (
                        <div style={{ fontSize: '0.75rem', color: '#dc2626', marginTop: 2, fontWeight: 700 }}>
                          Rework Note: {t.rework_notes}
                        </div>
                      )}
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem', fontWeight: 700 }}>#{t.slice_index}</td>
                    <td style={{ padding: '0.65rem 0.6rem', fontWeight: 700 }}>
                      {t.completed_count} / {t.assigned_count}
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem', fontWeight: 700, textTransform: 'uppercase', fontSize: '0.74rem' }}>
                      {String(t.status || '').replace('_', ' ')}
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem' }}>
                      <button type="button" className="wd-btn-primary" style={{ padding: '0.35rem 0.75rem', fontSize: '0.78rem' }} onClick={() => openTask(t)}>
                        {t.status === 'submitted' || t.status === 'approved' ? 'View Slice' : 'Verify Cases →'}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}

      {/* ACTIVE SLICE VERIFICATION WORKBENCH */}
      {activeTask && (
        <>
          <div className="wd-card" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '1rem' }}>
            <div>
              <div style={{ fontSize: '0.74rem', fontWeight: 800, color: '#2563eb' }}>
                {activeTask.request_code} — SLICE #{activeTask.slice_index}
              </div>
              <h3 style={{ margin: '0.2rem 0', fontSize: '1.1rem', fontWeight: 800 }}>
                {activeTask.search_query || 'Batch'} {activeTask.state_name ? `(${activeTask.state_name})` : ''}
              </h3>
              {activeTask.clues && Object.values(activeTask.clues).some(Boolean) && (
                <div style={{ fontSize: '0.8rem', color: 'var(--text-secondary)', marginTop: 4 }}>
                  <strong>Customer Clues:</strong>{' '}
                  {Object.entries(activeTask.clues)
                    .filter(([, v]) => v)
                    .map(([k, v]) => `${k.replace('_', ' ')}: ${v}`)
                    .join(' • ')}
                </div>
              )}
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
              <span style={{ fontSize: '0.82rem', fontWeight: 700, color: pendingInActive === 0 ? '#059669' : '#d97706' }}>
                {pendingInActive === 0 ? 'All cases verified!' : `${pendingInActive} pending`}
              </span>
              <button
                type="button"
                className="wd-btn-primary"
                style={{ background: '#059669' }}
                disabled={submittingSlice || pendingInActive > 0 || activeTask.status === 'approved'}
                onClick={handleSubmitSlice}
              >
                {submittingSlice ? 'Submitting...' : '✓ Submit Slice for QA Review'}
              </button>
            </div>
          </div>

          {/* Bulk Action Bar */}
          {items.length > 0 && activeTask.status !== 'approved' && (
            <div className="wd-card" style={{ padding: '0.85rem 1rem', display: 'flex', gap: '0.6rem', alignItems: 'center', flexWrap: 'wrap' }}>
              <strong style={{ fontSize: '0.8rem' }}>Bulk Update ({selectedIds.size} selected):</strong>
              <select className="wd-input" style={{ width: 170 }} value={bulkVerdict} onChange={(e) => setBulkVerdict(e.target.value)}>
                <option value="false_positive">False Positive (Ruled Out)</option>
                <option value="confirmed_match">Confirmed Match</option>
                <option value="inconclusive">Inconclusive</option>
              </select>
              <select className="wd-input" style={{ width: 210 }} value={bulkBasis} onChange={(e) => setBulkBasis(e.target.value)}>
                {BASIS_OPTIONS.map((o) => (
                  <option key={o.value} value={o.value}>{o.label}</option>
                ))}
              </select>
              <input
                type="text"
                className="wd-input"
                style={{ flex: 1, minWidth: 180 }}
                placeholder="Bulk remarks (optional)"
                value={bulkRemarks}
                onChange={(e) => setBulkRemarks(e.target.value)}
              />
              <button
                type="button"
                className="wd-btn-secondary"
                disabled={selectedIds.size === 0}
                onClick={applyBulkVerdict}
              >
                Apply to Selected
              </button>
            </div>
          )}

          <div className="wd-card" style={{ overflowX: 'auto' }}>
            {loadingItems ? (
              <div style={{ textAlign: 'center', padding: '2rem', color: 'var(--text-secondary)' }}>Loading case records...</div>
            ) : (
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8rem' }}>
                <thead>
                  <tr style={{ borderBottom: '1px solid var(--border)', textAlign: 'left', color: 'var(--text-secondary)' }}>
                    <th style={{ padding: '0.55rem', width: 28 }}>
                      <input type="checkbox" checked={items.length > 0 && selectedIds.size === items.length} onChange={toggleAll} />
                    </th>
                    <th style={{ padding: '0.55rem' }}>Party / Subject</th>
                    <th style={{ padding: '0.55rem' }}>CNR &amp; Court</th>
                    <th style={{ padding: '0.55rem' }}>Verdict</th>
                    <th style={{ padding: '0.55rem' }}>Basis &amp; Legal Remarks</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((it) => {
                    const d = drafts[it.id] || {
                      verdict: it.verdict || 'pending',
                      verification_basis: it.verification_basis || '',
                      advocate_remarks: it.advocate_remarks || '',
                    };
                    return (
                      <tr key={it.id} style={{ borderBottom: '1px solid var(--border)', verticalAlign: 'top' }}>
                        <td style={{ padding: '0.6rem 0.55rem' }}>
                          <input
                            type="checkbox"
                            checked={selectedIds.has(it.id)}
                            onChange={() =>
                              setSelectedIds((prev) => {
                                const next = new Set(prev);
                                if (next.has(it.id)) next.delete(it.id);
                                else next.add(it.id);
                                return next;
                              })
                            }
                          />
                        </td>
                        <td style={{ padding: '0.6rem 0.55rem' }}>
                          <div style={{ fontWeight: 700 }}>{it.party_name || 'N/A'}</div>
                          <div style={{ fontSize: '0.73rem', color: 'var(--text-secondary)' }}>
                            Searched: {it.subject_name} {it.similarity_score != null ? `• ${Math.round(it.similarity_score)}%` : ''}
                          </div>
                        </td>
                        <td style={{ padding: '0.6rem 0.55rem' }}>
                          <div style={{ fontFamily: 'JetBrains Mono, monospace', fontSize: '0.75rem' }}>{it.cnr || it.case_number || '—'}</div>
                          <div style={{ fontSize: '0.74rem', color: 'var(--text-secondary)' }}>
                            {it.court_name || '—'} {it.state_name ? `(${it.state_name})` : ''}
                          </div>
                        </td>
                        <td style={{ padding: '0.6rem 0.55rem', minWidth: 165 }}>
                          <select
                            className="wd-input"
                            style={{ padding: '0.35rem 0.45rem', fontSize: '0.78rem', fontWeight: 700 }}
                            value={d.verdict}
                            onChange={(e) => saveSingleItem(it.id, { verdict: e.target.value })}
                          >
                            <option value="pending">⏳ Pending</option>
                            <option value="confirmed_match">🔴 Confirmed Match</option>
                            <option value="false_positive">🟢 False Positive (Ruled Out)</option>
                            <option value="inconclusive">🟡 Inconclusive</option>
                          </select>
                        </td>
                        <td style={{ padding: '0.6rem 0.55rem', minWidth: 260 }}>
                          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.35rem' }}>
                            <select
                              className="wd-input"
                              style={{ padding: '0.3rem 0.4rem', fontSize: '0.76rem' }}
                              value={d.verification_basis}
                              onChange={(e) => saveSingleItem(it.id, { verification_basis: e.target.value })}
                            >
                              {BASIS_OPTIONS.map((o) => (
                                <option key={o.value} value={o.value}>{o.label}</option>
                              ))}
                            </select>
                            <div style={{ display: 'flex', gap: '0.35rem' }}>
                              <input
                                type="text"
                                className="wd-input"
                                style={{ padding: '0.3rem 0.45rem', fontSize: '0.76rem', flex: 1 }}
                                placeholder="Advocate verification note..."
                                value={d.advocate_remarks}
                                onChange={(e) =>
                                  setDrafts((prev) => ({
                                    ...prev,
                                    [it.id]: { ...d, advocate_remarks: e.target.value },
                                  }))
                                }
                                onBlur={() => saveSingleItem(it.id)}
                              />
                              <button
                                type="button"
                                className="wd-btn-secondary"
                                style={{ padding: '0.25rem 0.55rem', fontSize: '0.73rem' }}
                                onClick={() => saveSingleItem(it.id)}
                              >
                                Save
                              </button>
                            </div>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
          </div>
        </>
      )}
    </div>
  );
}

