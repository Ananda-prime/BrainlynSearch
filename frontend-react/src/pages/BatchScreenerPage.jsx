import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { apiFetch } from '../lib/api';
import VerificationGateCard from '../components/VerificationGateCard';

export default function BatchScreenerPage() {
  const navigate = useNavigate();
  const [file, setFile] = useState(null);
  const [courtType, setCourtType] = useState('all');
  const [threshold, setThreshold] = useState(90);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState('');
  const [results, setResults] = useState(null);

  const handleRun = async (e) => {
    e.preventDefault();
    if (!file) {
      setError('Please select a CSV or Excel (.xlsx) file.');
      return;
    }
    setError('');
    setRunning(true);
    try {
      const fd = new FormData();
      fd.append('file', file);
      fd.append('court_type', courtType);
      fd.append('threshold', String(threshold / 100));
      const res = await apiFetch('/upload-screener', { method: 'POST', body: fd });
      setResults(res);
    } catch (err) {
      setError(err.message || 'Batch screening failed.');
    } finally {
      setRunning(false);
    }
  };

  const rows = results?.results || results?.data || [];

  // Flatten matched court cases across all batch rows for Legal QC Verification
  const flattenedCases = rows.flatMap((r) => {
    const subj = r.name || r.query || 'Unknown Subject';
    const matches = Array.isArray(r.matches) ? r.matches : [];
    if (matches.length > 0) {
      return matches.map((m) => ({
        ...m,
        subject_name: subj,
      }));
    }
    const cnt = r.match_count ?? r.total_matches ?? 0;
    if (cnt > 0) {
      return [
        {
          subject_name: subj,
          party_name: subj,
          state_name: r.state || '',
          district_name: r.district || '',
          case_status: r.risk_level || 'REVIEW',
          confidence: threshold,
        },
      ];
    }
    return [];
  });

  const openBatchOwnRiskReport = () => {
    const payload = {
      query: file?.name ? `Batch: ${file.name}` : 'Batch Screening Roster',
      state: '',
      verificationMode: 'unverified_own_risk',
      generatedAt: new Date().toISOString(),
      reportId: `RPT-BATCH-${new Date().toISOString().slice(0, 10).replace(/-/g, '')}-${Math.random().toString(36).slice(2, 6).toUpperCase()}`,
      courts: flattenedCases,
      totalCourts: flattenedCases.length,
      aml: [],
      mca: [],
      defaulters: [],
      tribunals: [],
    };
    sessionStorage.setItem('wd_react_report_payload', JSON.stringify(payload));
    navigate('/report');
  };

  return (
    <div style={{ maxWidth: 1120, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div>
        <h2 style={{ margin: 0, fontSize: '1.55rem', fontWeight: 800 }}>Batch Name Screener</h2>
        <p style={{ margin: '0.25rem 0 0', fontSize: '0.86rem', color: 'var(--text-secondary)' }}>
          Upload a CSV or Excel roster to screen multiple individuals or companies simultaneously.
        </p>
      </div>

      <form className="wd-card" onSubmit={handleRun} style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
        {error && <div className="wd-notice error">{error}</div>}
        <div style={{ border: '1.5px dashed var(--border)', borderRadius: 12, padding: '1.5rem', textAlign: 'center', background: 'var(--bg-subtle)' }}>
          <input
            type="file"
            id="batchFileInput"
            accept=".csv,.xlsx,.xls"
            hidden
            onChange={(e) => setFile(e.target.files?.[0] || null)}
          />
          <label htmlFor="batchFileInput" className="wd-btn-secondary" style={{ cursor: 'pointer' }}>
            {file ? `Selected: ${file.name}` : 'Choose CSV / Excel File'}
          </label>
          <p style={{ margin: '0.6rem 0 0', fontSize: '0.78rem', color: 'var(--text-secondary)' }}>
            Include a column named <code>name</code> (optional: <code>state</code>, <code>district</code>).
          </p>
        </div>

        <div style={{ display: 'flex', gap: '0.85rem', alignItems: 'center', flexWrap: 'wrap' }}>
          <select className="wd-input" style={{ width: 190 }} value={courtType} onChange={(e) => setCourtType(e.target.value)}>
            <option value="all">All Courts</option>
            <option value="supreme">Supreme Court</option>
            <option value="high">High Courts</option>
            <option value="district">District Courts</option>
          </select>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', fontSize: '0.82rem', fontWeight: 600 }}>
            <span>Threshold: {threshold}%</span>
            <input type="range" min={70} max={100} value={threshold} onChange={(e) => setThreshold(Number(e.target.value))} />
          </div>
          <button type="submit" className="wd-btn-primary" disabled={running || !file} style={{ marginLeft: 'auto' }}>
            {running ? 'Screening...' : 'Run Batch Screener'}
          </button>
        </div>
      </form>

      {results && flattenedCases.length > 0 && (
        <VerificationGateCard
          sourceType="batch_screener"
          searchQuery={file?.name ? `Batch: ${file.name}` : `Batch (${rows.length} entries)`}
          similarityThreshold={threshold}
          cases={flattenedCases}
          onProceedOwnRisk={openBatchOwnRiskReport}
        />
      )}

      {results && (
        <div className="wd-card">
          <h3 style={{ margin: '0 0 0.9rem', fontSize: '1.05rem', fontWeight: 700 }}>
            Screening Results ({rows.length} entries processed)
          </h3>
          <div style={{ overflowX: 'auto' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.83rem' }}>
              <thead>
                <tr style={{ borderBottom: '1px solid var(--border)', textAlign: 'left', color: 'var(--text-secondary)' }}>
                  <th style={{ padding: '0.6rem' }}>#</th>
                  <th style={{ padding: '0.6rem' }}>Name</th>
                  <th style={{ padding: '0.6rem' }}>Matches</th>
                  <th style={{ padding: '0.6rem' }}>Risk Level</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r, i) => (
                  <tr key={i} style={{ borderBottom: '1px solid var(--border)' }}>
                    <td style={{ padding: '0.6rem' }}>{i + 1}</td>
                    <td style={{ padding: '0.6rem', fontWeight: 600 }}>{r.name || r.query || '—'}</td>
                    <td style={{ padding: '0.6rem', fontWeight: 700 }}>{r.match_count ?? r.total_matches ?? r.matches?.length ?? 0}</td>
                    <td style={{ padding: '0.6rem', fontWeight: 700 }}>{r.risk_level || ((r.match_count || 0) > 0 ? 'REVIEW' : 'CLEAR')}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}

