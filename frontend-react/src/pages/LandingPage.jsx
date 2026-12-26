import React, { useState } from 'react';
import { Link } from 'react-router-dom';
import { apiFetch } from '../lib/api';

export default function LandingPage() {
  const [query, setQuery] = useState('');
  const [searching, setSearching] = useState(false);
  const [preview, setPreview] = useState(null);
  const [error, setError] = useState('');

  const handlePreviewSearch = async (e) => {
    e.preventDefault();
    if (!query.trim()) return;
    setError('');
    setSearching(true);
    try {
      const res = await apiFetch('/api/public/preview-search', {
        method: 'POST',
        body: { search_type: 'party', query: query.trim() },
      });
      setPreview(res);
    } catch (err) {
      setError(err.message || 'Preview search failed.');
    } finally {
      setSearching(false);
    }
  };

  return (
    <div style={{ minHeight: '100vh', background: '#f4f7fb', color: '#0f172a' }}>
      <header style={{ background: '#ffffff', borderBottom: '1px solid #e2e8f0', padding: '0.9rem 2rem', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <img src="/assets/watchdog-icon.png" alt="Watch Dog AI" style={{ width: 34, height: 34 }} />
          <div>
            <div style={{ fontWeight: 800, fontSize: '1.05rem' }}>WATCH DOG <span style={{ color: '#2563eb' }}>AI</span></div>
            <div style={{ fontSize: '0.58rem', fontWeight: 700, color: '#64748b', letterSpacing: '1px' }}>PERSON &amp; GLOBAL CHECK</div>
          </div>
        </div>
        <div style={{ display: 'flex', gap: '0.75rem' }}>
          <Link to="/login" className="wd-btn-secondary" style={{ textDecoration: 'none' }}>Login</Link>
          <Link to="/app" className="wd-btn-primary" style={{ textDecoration: 'none' }}>Open Workspace</Link>
        </div>
      </header>

      <main style={{ maxWidth: 960, margin: '3rem auto', padding: '0 1.5rem', textAlign: 'center' }}>
        <div style={{ fontSize: '0.78rem', fontWeight: 700, color: '#2563eb', letterSpacing: '1px', textTransform: 'uppercase', marginBottom: 10 }}>
          86M+ COURT RECORDS • GLOBAL AML/PEP • MCA CORPORATE • RBI DEFAULTERS
        </div>
        <h1 style={{ fontSize: '2.4rem', fontWeight: 800, margin: '0 0 0.85rem', lineHeight: 1.15 }}>
          Every Record. Every Connection. One Search.
        </h1>
        <p style={{ fontSize: '1rem', color: '#475569', maxWidth: 640, margin: '0 auto 2rem' }}>
          Instant litigation, sanctions, corporate, and compliance verification powered by Watch Dog AI.
        </p>

        <form onSubmit={handlePreviewSearch} style={{ display: 'flex', gap: '0.65rem', maxWidth: 620, margin: '0 auto' }}>
          <input
            type="text"
            className="wd-input"
            style={{ background: '#ffffff', padding: '0.85rem 1rem', fontSize: '0.95rem' }}
            placeholder="Enter Person or Company Name (e.g. Rajesh Kumar Sharma)"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          <button type="submit" className="wd-btn-primary" disabled={searching} style={{ padding: '0.85rem 1.5rem' }}>
            {searching ? 'Checking...' : 'Check Now'}
          </button>
        </form>

        {error && <div className="wd-notice error" style={{ maxWidth: 620, margin: '1rem auto 0' }}>{error}</div>}

        {preview && (
          <div className="wd-card" style={{ maxWidth: 620, margin: '1.5rem auto 0', textAlign: 'left', background: '#ffffff' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
              <strong>Preview Result ({preview.search_id})</strong>
              <span style={{ fontWeight: 800, color: '#dc2626' }}>Risk: {preview.risk_level}</span>
            </div>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, 1fr)', gap: '0.6rem', textAlign: 'center' }}>
              <div style={{ padding: '0.65rem', background: '#f8fafc', borderRadius: 8 }}>
                <div style={{ fontSize: '0.7rem', color: '#64748b' }}>Courts</div>
                <div style={{ fontSize: '1.2rem', fontWeight: 800 }}>{preview.counts?.courts ?? 0}</div>
              </div>
              <div style={{ padding: '0.65rem', background: '#f8fafc', borderRadius: 8 }}>
                <div style={{ fontSize: '0.7rem', color: '#64748b' }}>AML/PEP</div>
                <div style={{ fontSize: '1.2rem', fontWeight: 800 }}>{preview.counts?.aml_pep ?? 0}</div>
              </div>
              <div style={{ padding: '0.65rem', background: '#f8fafc', borderRadius: 8 }}>
                <div style={{ fontSize: '0.7rem', color: '#64748b' }}>MCA</div>
                <div style={{ fontSize: '1.2rem', fontWeight: 800 }}>{preview.counts?.mca ?? 0}</div>
              </div>
              <div style={{ padding: '0.65rem', background: '#f8fafc', borderRadius: 8 }}>
                <div style={{ fontSize: '0.7rem', color: '#64748b' }}>Defaulters</div>
                <div style={{ fontSize: '1.2rem', fontWeight: 800 }}>{preview.counts?.defaulters_tribunals ?? 0}</div>
              </div>
            </div>
            <div style={{ marginTop: 12, display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <span style={{ fontSize: '0.84rem', color: '#475569' }}>Unlock Full Report: <strong>₹{preview.price_inr || 299}</strong></span>
              <Link to="/login" className="wd-btn-primary" style={{ textDecoration: 'none', padding: '0.45rem 1rem' }}>
                Sign In to Unlock →
              </Link>
            </div>
          </div>
        )}
      </main>
    </div>
  );
}

