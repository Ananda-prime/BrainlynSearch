import React, { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { apiFetch } from '../lib/api';
import VerificationGateCard from '../components/VerificationGateCard';

export default function SearchPage() {
  const navigate = useNavigate();
  const [name, setName] = useState('');
  const [stateVal, setStateVal] = useState('');
  const [district, setDistrict] = useState('');
  const [courtType, setCourtType] = useState('all');
  const [cnr, setCnr] = useState('');
  const [regDate, setRegDate] = useState('');
  const [threshold, setThreshold] = useState(85);
  const [states, setStates] = useState([]);
  const [districts, setDistricts] = useState([]);

  const [searching, setSearching] = useState(false);
  const [error, setError] = useState('');
  const [courtRes, setCourtRes] = useState(null);
  const [amlRes, setAmlRes] = useState(null);
  const [mcaRes, setMcaRes] = useState(null);
  const [dtRes, setDtRes] = useState(null);
  const [selectedIdxs, setSelectedIdxs] = useState(new Set());

  useEffect(() => {
    apiFetch('/api/locations/states')
      .then((res) => setStates(res?.states || res || []))
      .catch(() => {});
  }, []);

  useEffect(() => {
    setDistrict('');
    if (!stateVal) {
      setDistricts([]);
      return;
    }
    apiFetch(`/api/locations/districts?state=${encodeURIComponent(stateVal)}`)
      .then((res) => setDistricts(res?.districts || res || []))
      .catch(() => setDistricts([]));
  }, [stateVal]);

  const handleSearch = async (e) => {
    e.preventDefault();
    if (!name.trim() && !cnr.trim()) {
      setError('Please enter a party name or CNR number.');
      return;
    }
    setError('');
    setSearching(true);
    setSelectedIdxs(new Set());
    try {
      const q = name.trim();
      const [courts, aml, mca, dt] = await Promise.all([
        apiFetch('/search', {
          method: 'POST',
          body: {
            name: q,
            cnr: cnr.trim() || null,
            state: stateVal || null,
            district: district || null,
            registration_date: regDate.trim() || null,
            court_type: courtType,
            threshold: threshold / 100,
            page: 1,
            size: 25,
          },
        }),
        q ? apiFetch('/api/aml/screen', { method: 'POST', body: { name: q } }).catch(() => null) : Promise.resolve(null),
        q ? apiFetch('/api/mca/screen', { method: 'POST', body: { name: q } }).catch(() => null) : Promise.resolve(null),
        q
          ? apiFetch('/api/defaulters-tribunals/screen', { method: 'POST', body: { name: q } }).catch(() => null)
          : Promise.resolve(null),
      ]);
      setCourtRes(courts);
      setAmlRes(aml);
      setMcaRes(mca);
      setDtRes(dt);
    } catch (err) {
      setError(err.message || 'Search failed. Please try again.');
    } finally {
      setSearching(false);
    }
  };

  const records = courtRes?.results || courtRes?.records || [];

  const toggleSelect = (idx) => {
    setSelectedIdxs((prev) => {
      const next = new Set(prev);
      if (next.has(idx)) next.delete(idx);
      else next.add(idx);
      return next;
    });
  };

  const openExecutiveReport = (verificationMode = 'unverified_own_risk') => {
    const picked = selectedIdxs.size > 0 ? records.filter((_, i) => selectedIdxs.has(i)) : records;
    const payload = {
      query: name.trim() || cnr.trim(),
      state: stateVal,
      district: district,
      verificationMode,
      generatedAt: new Date().toISOString(),
      reportId: `RPT-${new Date().toISOString().slice(0, 10).replace(/-/g, '')}-${Math.random().toString(36).slice(2, 8).toUpperCase()}`,
      courts: picked,
      totalCourts: courtRes?.total ?? picked.length,
      aml: amlRes?.matches || [],
      mca: mcaRes?.matches || [],
      defaulters: dtRes?.defaulters || [],
      tribunals: dtRes?.tribunals || [],
    };
    sessionStorage.setItem('wd_react_report_payload', JSON.stringify(payload));
    navigate('/report');
  };

  return (
    <div style={{ maxWidth: 1180, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div
        style={{
          background: 'linear-gradient(135deg, #1e3a8a 0%, #2563eb 100%)',
          borderRadius: 18,
          padding: '1.5rem 1.8rem',
          color: '#ffffff',
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: '1rem',
        }}
      >
        <div>
          <div style={{ fontSize: '0.74rem', fontWeight: 700, letterSpacing: '1px', opacity: 0.85 }}>
            QUAD-SOURCE VERIFICATION ENGINE
          </div>
          <h2 style={{ margin: '0.25rem 0', fontSize: '1.5rem', fontWeight: 800 }}>
            Interactive Legal &amp; Compliance Search
          </h2>
          <p style={{ margin: 0, fontSize: '0.86rem', opacity: 0.9 }}>
            Search 86M+ Indian Court records, Global Sanctions/AML/PEP, MCA Corporate &amp; RBI Defaulters in one query.
          </p>
        </div>
      </div>

      <form className="wd-card" onSubmit={handleSearch} style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
        {error && <div className="wd-notice error">{error}</div>}

        <div style={{ display: 'grid', gridTemplateColumns: '2fr 1fr 1fr 1fr', gap: '0.75rem' }}>
          <input
            type="text"
            className="wd-input"
            placeholder="Party / Company Name *"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
          <select className="wd-input" value={stateVal} onChange={(e) => setStateVal(e.target.value)}>
            <option value="">All States</option>
            {states.map((s) => (
              <option key={s} value={s}>{s}</option>
            ))}
          </select>
          <select className="wd-input" value={district} onChange={(e) => setDistrict(e.target.value)} disabled={!stateVal}>
            <option value="">All Districts</option>
            {districts.map((d) => (
              <option key={d} value={d}>{d}</option>
            ))}
          </select>
          <select className="wd-input" value={courtType} onChange={(e) => setCourtType(e.target.value)}>
            <option value="all">All Courts</option>
            <option value="supreme">Supreme Court</option>
            <option value="high">High Courts</option>
            <option value="district">District Courts</option>
          </select>
        </div>

        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1.4fr auto', gap: '0.75rem', alignItems: 'center' }}>
          <input
            type="text"
            className="wd-input"
            placeholder="Registration Year / Range (e.g. 2021, 2018-2023)"
            value={regDate}
            onChange={(e) => setRegDate(e.target.value)}
          />
          <input
            type="text"
            className="wd-input"
            placeholder="CNR Number (optional)"
            value={cnr}
            onChange={(e) => setCnr(e.target.value)}
          />
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.6rem', fontSize: '0.82rem', fontWeight: 600 }}>
            <span style={{ whiteSpace: 'nowrap' }}>Threshold: {threshold}%</span>
            <input
              type="range"
              min={70}
              max={100}
              value={threshold}
              onChange={(e) => setThreshold(Number(e.target.value))}
              style={{ flex: 1, accentColor: '#2563eb' }}
            />
          </div>
          <button type="submit" className="wd-btn-primary" disabled={searching}>
            {searching ? 'Searching...' : 'Search Now'}
          </button>
        </div>
      </form>

      {courtRes && (
        <>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: '0.85rem' }}>
            <div className="wd-card" style={{ padding: '1rem 1.2rem' }}>
              <div style={{ fontSize: '0.74rem', color: 'var(--text-secondary)', fontWeight: 700 }}>INDIAN COURTS</div>
              <div style={{ fontSize: '1.5rem', fontWeight: 800, color: '#2563eb' }}>{courtRes.total ?? records.length}</div>
            </div>
            <div className="wd-card" style={{ padding: '1rem 1.2rem' }}>
              <div style={{ fontSize: '0.74rem', color: 'var(--text-secondary)', fontWeight: 700 }}>GLOBAL AML / PEP</div>
              <div style={{ fontSize: '1.5rem', fontWeight: 800, color: '#dc2626' }}>{amlRes?.matches?.length ?? 0}</div>
            </div>
            <div className="wd-card" style={{ padding: '1rem 1.2rem' }}>
              <div style={{ fontSize: '0.74rem', color: 'var(--text-secondary)', fontWeight: 700 }}>MCA CORPORATE</div>
              <div style={{ fontSize: '1.5rem', fontWeight: 800, color: '#7c3aed' }}>{mcaRes?.matches?.length ?? 0}</div>
            </div>
            <div className="wd-card" style={{ padding: '1rem 1.2rem' }}>
              <div style={{ fontSize: '0.74rem', color: 'var(--text-secondary)', fontWeight: 700 }}>DEFAULTERS &amp; TRIBUNALS</div>
              <div style={{ fontSize: '1.5rem', fontWeight: 800, color: '#d97706' }}>
                {(dtRes?.defaulters?.length ?? 0) + (dtRes?.tribunals?.length ?? 0)}
              </div>
            </div>
          </div>

          {records.length > 0 && (
            <VerificationGateCard
              sourceType="single_search"
              searchQuery={name.trim() || cnr.trim()}
              stateName={stateVal}
              districtName={district}
              similarityThreshold={threshold}
              cases={selectedIdxs.size > 0 ? records.filter((_, i) => selectedIdxs.has(i)) : records}
              onProceedOwnRisk={() => openExecutiveReport('unverified_own_risk')}
            />
          )}

          <div className="wd-card">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem', marginBottom: '1rem' }}>
              <div>
                <h3 style={{ margin: 0, fontSize: '1.05rem', fontWeight: 700 }}>
                  Matched Court Records ({records.length} shown of {courtRes.total ?? records.length})
                </h3>
                <p style={{ margin: '0.2rem 0 0', fontSize: '0.8rem', color: 'var(--text-secondary)' }}>
                  Select specific rows or use the Verification Gate below to verify with our Legal Team or download at your own risk.
                </p>
              </div>
              {records.length === 0 && (
                <button type="button" className="wd-btn-primary" onClick={() => openExecutiveReport('clear')}>
                  Generate Clear Report →
                </button>
              )}
            </div>

            {records.length === 0 ? (
              <div style={{ padding: '1.5rem', textAlign: 'center', color: 'var(--text-secondary)' }}>
                No court records matched for this query.
              </div>
            ) : (
              <div style={{ overflowX: 'auto' }}>
                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.83rem' }}>
                  <thead>
                    <tr style={{ borderBottom: '1px solid var(--border)', textAlign: 'left', color: 'var(--text-secondary)' }}>
                      <th style={{ padding: '0.6rem', width: 32 }} />
                      <th style={{ padding: '0.6rem' }}>Party / Subject</th>
                      <th style={{ padding: '0.6rem' }}>CNR / Case No</th>
                      <th style={{ padding: '0.6rem' }}>Court &amp; State</th>
                      <th style={{ padding: '0.6rem' }}>Match Score</th>
                      <th style={{ padding: '0.6rem' }}>Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {records.map((rec, idx) => (
                      <tr key={rec.cnr_number || rec.cnr || idx} style={{ borderBottom: '1px solid var(--border)' }}>
                        <td style={{ padding: '0.65rem 0.6rem' }}>
                          <input type="checkbox" checked={selectedIdxs.has(idx)} onChange={() => toggleSelect(idx)} />
                        </td>
                        <td style={{ padding: '0.65rem 0.6rem', fontWeight: 600 }}>
                          {rec.party_name || rec.name || rec.petitioner || 'N/A'}
                        </td>
                        <td style={{ padding: '0.65rem 0.6rem', fontFamily: 'JetBrains Mono, monospace', fontSize: '0.78rem' }}>
                          {rec.cnr_number || rec.cnr || rec.case_number || '—'}
                        </td>
                        <td style={{ padding: '0.65rem 0.6rem' }}>
                          {rec.court_name || rec.establishment || '—'} {rec.state_name || rec.state ? `(${rec.state_name || rec.state})` : ''}
                        </td>
                        <td style={{ padding: '0.65rem 0.6rem', fontWeight: 700, color: '#2563eb' }}>
                          {rec.confidence != null ? `${Math.round(rec.confidence)}%` : rec.similarity != null ? `${Math.round(rec.similarity)}%` : `${threshold}%+`}
                        </td>
                        <td style={{ padding: '0.65rem 0.6rem', fontWeight: 600 }}>
                          {rec.status || rec.case_status || 'Pending'}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}

