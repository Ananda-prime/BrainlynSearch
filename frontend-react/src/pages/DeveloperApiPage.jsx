import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../lib/api';

const SEARCH_RESPONSE_SAMPLE = `{
  "success": true,
  "query": "Rajasekar",
  "total": 42,
  "page": 1,
  "page_size": 20,
  "records": [
    {
      "cnr_number": "TNCH010045212023",
      "case_number": "CS/452/2023",
      "case_type": "Civil Suit",
      "party_name": "Rajasekar S vs State Bank of India",
      "court_name": "City Civil Court, Chennai",
      "state": "Tamil Nadu",
      "district": "Chennai",
      "filing_date": "2023-06-14",
      "status": "Pending",
      "match_score": 0.94
    }
  ],
  "partner": {
    "organization": "Your Enterprise Org",
    "key_name": "Production Key",
    "monthly_quota": 10000,
    "used_count": 128
  }
}`;

const PDF_RESPONSE_SAMPLE = `HTTP/1.1 200 OK
Content-Type: application/pdf
Content-Disposition: attachment; filename="RPT-20261226-A8F31C.pdf"
X-Report-ID: RPT-20261226-A8F31C
X-Risk-Score: 68
X-Risk-Level: HIGH
X-PDF-Protected: true

<Binary PDF Stream — Certified Quad-Source Verification Report>
• Covers Indian Courts (86M+ records), Global Sanctions/AML/PEP, MCA Corporate & RBI Defaulters/Tribunals
• Automatically applies your Enterprise White-Label Logo & Digital Signature (configured in Report Settings)
• Encrypted with AES-256 when "pdf_password" is supplied in the request body`;

function buildSnippet(lang, sampleKey) {
  if (lang === 'python') {
    return `import requests

API_KEY = "${sampleKey}"
HEADERS = {"X-API-Key": API_KEY, "Content-Type": "application/json"}

# 1. Search Indian Courts (86M+ records + Live eCourts)
res = requests.post(
    "https://www.watchdogai.in/api/v1/partner/search",
    headers=HEADERS,
    json={"name": "Rajasekar", "state": "Tamil Nadu", "court_type": "all", "threshold": 0.75, "page": 1, "page_size": 20}
).json()
print("Total Matches:", res.get("total", 0))

# 2. Download Certified Verification Report PDF (optional AES-256 pdf_password)
pdf_res = requests.post(
    "https://www.watchdogai.in/api/v1/partner/report/pdf",
    headers=HEADERS,
    json={"name": "Rajasekar", "state": "Tamil Nadu", "pdf_password": "YOURPASSWORD"}
)
with open("WatchDogAI_Report.pdf", "wb") as f:
    f.write(pdf_res.content)`;
  }

  if (lang === 'node') {
    return `const axios = require('axios');
const fs = require('fs');

const API_KEY = '${sampleKey}';
const headers = { 'X-API-Key': API_KEY, 'Content-Type': 'application/json' };

async function runVerification() {
  // 1. Search Indian Courts (86M+ records + Live eCourts)
  const { data } = await axios.post(
    'https://www.watchdogai.in/api/v1/partner/search',
    { name: 'Rajasekar', state: 'Tamil Nadu', court_type: 'all', threshold: 0.75, page: 1, page_size: 20 },
    { headers }
  );
  console.log('Total Matches:', data.total);

  // 2. Download Certified Verification Report PDF (optional AES-256 pdf_password)
  const pdfRes = await axios.post(
    'https://www.watchdogai.in/api/v1/partner/report/pdf',
    { name: 'Rajasekar', state: 'Tamil Nadu', pdf_password: 'YOURPASSWORD' },
    { headers, responseType: 'arraybuffer' }
  );
  fs.writeFileSync('WatchDogAI_Report.pdf', pdfRes.data);
}

runVerification();`;
  }

  return `# 1. Search Indian Courts (86M+ records + Live eCourts)
curl -X POST https://www.watchdogai.in/api/v1/partner/search \\
  -H "X-API-Key: ${sampleKey}" \\
  -H "Content-Type: application/json" \\
  -d '{"name":"Rajasekar","state":"Tamil Nadu","court_type":"all","threshold":0.75,"page":1,"page_size":20}'

# 2. Download Certified Verification Report PDF (optional AES-256 pdf_password)
curl -X POST https://www.watchdogai.in/api/v1/partner/report/pdf \\
  -H "X-API-Key: ${sampleKey}" \\
  -H "Content-Type: application/json" \\
  -d '{"name":"Rajasekar","state":"Tamil Nadu","pdf_password":"YOURPASSWORD"}' \\
  --output WatchDogAI_Report.pdf`;
}

export default function DeveloperApiPage() {
  const [keys, setKeys] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [lang, setLang] = useState('curl');
  const [respTab, setRespTab] = useState('search');
  const [copied, setCopied] = useState(false);
  const [creating, setCreating] = useState(false);
  const [keyName, setKeyName] = useState('');
  const [newRawKey, setNewRawKey] = useState('');

  const loadKeys = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const res = await apiFetch('/api/v1/developer/keys');
      setKeys(res?.data || []);
    } catch (err) {
      setError(err.message || 'Could not load API keys.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadKeys();
  }, [loadKeys]);

  const activeKeys = keys.filter((k) => k.is_active);
  const sampleKey =
    activeKeys[0]?.key_prefix?.replace('...', 'xxxxxxxxxxxxxxxxxxxx') ||
    'bls_live_9a87d3e218fc84b6188448d3c22';
  const snippet = buildSnippet(lang, sampleKey);

  const handleCreateKey = async (e) => {
    e.preventDefault();
    if (!keyName.trim()) return;
    setCreating(true);
    setError('');
    try {
      const res = await apiFetch('/api/v1/developer/keys', {
        method: 'POST',
        body: { key_name: keyName.trim() },
      });
      setNewRawKey(res?.data?.api_key || '');
      setKeyName('');
      await loadKeys();
    } catch (err) {
      setError(err.message || 'Failed to generate API key.');
    } finally {
      setCreating(false);
    }
  };

  const handleRevoke = async (id) => {
    try {
      await apiFetch(`/api/v1/developer/keys/${id}`, { method: 'DELETE' });
      await loadKeys();
    } catch (err) {
      setError(err.message || 'Failed to revoke key.');
    }
  };

  const handleCopy = () => {
    navigator.clipboard.writeText(snippet);
    setCopied(true);
    setTimeout(() => setCopied(false), 1800);
  };

  return (
    <div style={{ maxWidth: 1080, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '1rem' }}>
        <div>
          <h2 style={{ margin: 0, fontSize: '1.55rem', fontWeight: 800 }}>Partner &amp; Developer API</h2>
          <p style={{ margin: '0.3rem 0 0', fontSize: '0.88rem', color: 'var(--text-secondary)' }}>
            Programmatically query 86M+ court records and download certified verification PDFs.
          </p>
        </div>
        <form onSubmit={handleCreateKey} style={{ display: 'flex', gap: '0.5rem', alignItems: 'center' }}>
          <input
            type="text"
            className="wd-input"
            style={{ width: 220 }}
            placeholder="New key label (e.g. Prod)"
            value={keyName}
            onChange={(e) => setKeyName(e.target.value)}
            required
          />
          <button type="submit" className="wd-btn-primary" disabled={creating}>
            {creating ? 'Creating...' : '+ Generate API Key'}
          </button>
        </form>
      </div>

      {error && <div className="wd-notice error">{error}</div>}
      {newRawKey && (
        <div className="wd-notice success">
          <strong>Save your new secret key now (shown once):</strong>{' '}
          <code style={{ fontFamily: 'JetBrains Mono, monospace', fontWeight: 700 }}>{newRawKey}</code>
        </div>
      )}

      <div className="wd-card">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '1rem' }}>
          <div>
            <h3 style={{ margin: 0, fontSize: '1.05rem', fontWeight: 700 }}>Your Active API Keys ({activeKeys.length})</h3>
            <p style={{ margin: '0.2rem 0 0', fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
              Authenticate via <code>X-API-Key</code> header. Restricted to purchased Enterprise Admin &amp; Super Admin.
            </p>
          </div>
          <button type="button" className="wd-btn-secondary" onClick={loadKeys}>
            Refresh
          </button>
        </div>

        {loading ? (
          <div style={{ padding: '1.5rem', textAlign: 'center', color: 'var(--text-secondary)' }}>Loading API keys...</div>
        ) : keys.length === 0 ? (
          <div style={{ padding: '1.5rem', textAlign: 'center', color: 'var(--text-secondary)' }}>
            No API keys yet. Create your first secret key above.
          </div>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.85rem' }}>
              <thead>
                <tr style={{ borderBottom: '1px solid var(--border)', textAlign: 'left', color: 'var(--text-secondary)' }}>
                  <th style={{ padding: '0.65rem' }}>Key Name</th>
                  <th style={{ padding: '0.65rem' }}>Prefix</th>
                  <th style={{ padding: '0.65rem' }}>Usage</th>
                  <th style={{ padding: '0.65rem' }}>Status</th>
                  <th style={{ padding: '0.65rem', textAlign: 'right' }}>Action</th>
                </tr>
              </thead>
              <tbody>
                {keys.map((k) => (
                  <tr key={k.id} style={{ borderBottom: '1px solid var(--border)' }}>
                    <td style={{ padding: '0.7rem 0.65rem', fontWeight: 600 }}>{k.key_name}</td>
                    <td style={{ padding: '0.7rem 0.65rem', fontFamily: 'JetBrains Mono, monospace' }}>{k.key_prefix}</td>
                    <td style={{ padding: '0.7rem 0.65rem' }}>
                      {k.used_count || 0} / {k.monthly_quota || 10000}
                    </td>
                    <td style={{ padding: '0.7rem 0.65rem' }}>
                      <span style={{ color: k.is_active ? '#059669' : '#dc2626', fontWeight: 700 }}>
                        {k.is_active ? 'Active' : 'Revoked'}
                      </span>
                    </td>
                    <td style={{ padding: '0.7rem 0.65rem', textAlign: 'right' }}>
                      {k.is_active && (
                        <button
                          type="button"
                          className="wd-btn-secondary"
                          style={{ color: '#dc2626' }}
                          onClick={() => handleRevoke(k.id)}
                        >
                          Revoke
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="wd-card">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem', marginBottom: '1rem' }}>
          <div>
            <h3 style={{ margin: 0, fontSize: '1.12rem', fontWeight: 700 }}>Client Integration Quickstart</h3>
            <p style={{ margin: '0.25rem 0 0', fontSize: '0.83rem', color: 'var(--text-secondary)' }}>
              Search Indian court records and download certified verification PDF reports.
            </p>
          </div>
          <div style={{ display: 'flex', gap: '0.45rem', flexWrap: 'wrap' }}>
            {['curl', 'python', 'node'].map((t) => (
              <button
                key={t}
                type="button"
                className={`wd-tab-btn ${lang === t ? 'active' : ''}`}
                onClick={() => setLang(t)}
              >
                {t === 'curl' ? 'cURL' : t === 'python' ? 'Python' : 'Node.js'}
              </button>
            ))}
            <button type="button" className="wd-btn-secondary" onClick={handleCopy}>
              {copied ? 'Copied!' : 'Copy Code'}
            </button>
          </div>
        </div>

        <pre className="wd-code-box" style={{ margin: 0 }}>{snippet}</pre>

        <div
          style={{
            margin: '1.35rem 0 0.9rem',
            paddingTop: '1.15rem',
            borderTop: '1px solid var(--border)',
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
            flexWrap: 'wrap',
            gap: '0.75rem',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.6rem' }}>
            <h4 style={{ margin: 0, fontSize: '0.98rem', fontWeight: 700 }}>Sample API Response</h4>
            <span
              style={{
                fontSize: '0.73rem',
                fontWeight: 700,
                padding: '0.2rem 0.6rem',
                borderRadius: 999,
                background: 'rgba(16,185,129,0.12)',
                color: '#059669',
              }}
            >
              {respTab === 'search' ? '200 OK • application/json' : '200 OK • application/pdf'}
            </span>
          </div>
          <div style={{ display: 'flex', gap: '0.45rem' }}>
            <button
              type="button"
              className={`wd-tab-btn ${respTab === 'search' ? 'active' : ''}`}
              onClick={() => setRespTab('search')}
            >
              Search Response (JSON)
            </button>
            <button
              type="button"
              className={`wd-tab-btn ${respTab === 'pdf' ? 'active' : ''}`}
              onClick={() => setRespTab('pdf')}
            >
              PDF Report Response
            </button>
          </div>
        </div>

        <pre className="wd-code-box" style={{ margin: 0 }}>
          {respTab === 'search' ? SEARCH_RESPONSE_SAMPLE : PDF_RESPONSE_SAMPLE}
        </pre>
      </div>
    </div>
  );
}

