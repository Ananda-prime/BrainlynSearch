import React, { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { apiFetch } from '../lib/api';

export default function ReportViewerPage() {
  const navigate = useNavigate();
  const [report, setReport] = useState(null);
  const [branding, setBranding] = useState(null);

  useEffect(() => {
    try {
      const raw = sessionStorage.getItem('wd_react_report_payload');
      if (raw) setReport(JSON.parse(raw));
    } catch {
      setReport(null);
    }
    apiFetch('/api/settings/report-branding')
      .then((res) => setBranding(res))
      .catch(() => setBranding(null));
  }, []);

  if (!report) {
    return (
      <div className="wd-card" style={{ maxWidth: 680, margin: '2rem auto', textAlign: 'center', padding: '2.5rem' }}>
        <h3 style={{ marginTop: 0 }}>No Active Report Data</h3>
        <p style={{ color: 'var(--text-secondary)' }}>
          Run an Interactive Search and click <strong>Generate Executive Report</strong> to view your branded report.
        </p>
        <button type="button" className="wd-btn-primary" onClick={() => navigate('/app')}>
          Go to Interactive Search
        </button>
      </div>
    );
  }

  const b = branding?.branding || {};
  const isWhiteLabel = Boolean(branding?.is_enterprise_whitelabel);
  const showSig = Boolean(branding?.enabled && b.enable_signature && (b.has_signature || b.signatory_name));
  const isQcVerified = report.verificationMode === 'qc_verified';
  const isUnverifiedOwnRisk = report.verificationMode === 'unverified_own_risk';

  const VERDICT_BADGE = {
    confirmed_match: { label: 'CONFIRMED MATCH', bg: '#fee2e2', color: '#b91c1c' },
    false_positive: { label: 'FALSE POSITIVE (RULED OUT)', bg: '#dcfce7', color: '#15803d' },
    inconclusive: { label: 'INCONCLUSIVE', bg: '#fef3c7', color: '#b45309' },
    pending: { label: 'PENDING', bg: '#f1f5f9', color: '#475569' },
  };

  return (
    <div style={{ maxWidth: 1040, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.75rem' }}>
        <button type="button" className="wd-btn-secondary" onClick={() => navigate('/app')}>
          ← Back to Search
        </button>
        <button type="button" className="wd-btn-primary" onClick={() => window.print()}>
          Print / Save PDF
        </button>
      </div>

      <div className="wd-card" style={{ padding: '2rem', background: '#ffffff', color: '#0f172a' }}>
        {/* Header: Enterprise White-Label or Watch Dog AI */}
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', paddingBottom: '1rem', borderBottom: '2px solid #e2e8f0', gap: '1rem', flexWrap: 'wrap' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
            {isWhiteLabel && b.has_logo && b.logo_data_url ? (
              <img src={b.logo_data_url} alt={b.brand_name || 'Company Logo'} style={{ maxHeight: 44, maxWidth: 170, objectFit: 'contain' }} />
            ) : (
              <img src="/assets/watchdog-icon.png" alt="Watch Dog AI" style={{ width: 40, height: 40, objectFit: 'contain' }} />
            )}
            <div>
              <div style={{ fontSize: '1.2rem', fontWeight: 800 }}>
                {isWhiteLabel ? (b.brand_name || branding.organization_name || 'Enterprise Verification') : (
                  <>WATCH DOG <span style={{ color: '#2563eb' }}>AI</span></>
                )}
              </div>
              <div style={{ fontSize: '0.68rem', fontWeight: 700, letterSpacing: '0.9px', color: '#64748b', textTransform: 'uppercase' }}>
                {isWhiteLabel ? (b.brand_subtitle || 'Verification & Due Diligence Report') : 'PERSON & GLOBAL CHECK'}
              </div>
            </div>
          </div>
          <div style={{ textAlign: 'right', fontSize: '0.78rem', color: '#475569' }}>
            <div style={{ fontWeight: 800, color: isQcVerified ? '#059669' : '#1e3a8a' }}>
              {isQcVerified ? 'LEGAL QC VERIFIED REPORT' : 'EXECUTIVE VERIFICATION REPORT'}
            </div>
            <div>Report ID: <code>{report.reportId}</code></div>
            <div>Generated: {new Date(report.generatedAt).toLocaleString('en-IN')}</div>
          </div>
        </div>

        {isUnverifiedOwnRisk && (
          <div
            style={{
              margin: '1rem 0 0',
              padding: '0.85rem 1rem',
              borderRadius: 10,
              background: '#fffbeb',
              border: '1.5px solid #f59e0b',
              color: '#92400e',
              fontSize: '0.82rem',
              lineHeight: 1.5,
            }}
          >
            <strong>⚠️ UNVERIFIED — POTENTIAL NAME MATCHES ONLY (DOWNLOADED AT USER&apos;S OWN RISK):</strong>{' '}
            These records were matched by name similarity alone and have not been cross-verified by our Legal Advocate Team. Common names may belong
            to different individuals. Do not take adverse action without independent verification.
          </div>
        )}

        {isQcVerified && (
          <div
            style={{
              margin: '1rem 0 0',
              padding: '0.9rem 1.1rem',
              borderRadius: 10,
              background: '#ecfdf5',
              border: '1.5px solid #10b981',
              color: '#065f46',
              fontSize: '0.84rem',
            }}
          >
            <div style={{ fontWeight: 800, marginBottom: 6 }}>
              ✓ CROSS-VERIFIED BY WATCH DOG AI LEGAL ADVOCATE QC TEAM
            </div>
            <div style={{ display: 'flex', gap: '1.25rem', flexWrap: 'wrap', fontWeight: 700 }}>
              <span>Total Screened: {report.summary?.total ?? report.courts.length}</span>
              <span style={{ color: '#b91c1c' }}>Confirmed Matches: {report.summary?.confirmed ?? 0}</span>
              <span style={{ color: '#15803d' }}>False Positives Ruled Out: {report.summary?.false_positive ?? 0}</span>
              <span style={{ color: '#b45309' }}>Inconclusive: {report.summary?.inconclusive ?? 0}</span>
            </div>
            {report.adminQaNotes && (
              <div style={{ marginTop: 6, fontSize: '0.8rem', color: '#047857' }}>
                <strong>Legal QC Head Notes:</strong> {report.adminQaNotes}
              </div>
            )}
          </div>
        )}

        {/* Subject & 4-Source Summary */}
        <div style={{ margin: '1.25rem 0', padding: '1rem', borderRadius: 10, background: '#f8fafc', border: '1px solid #e2e8f0' }}>
          <div style={{ fontSize: '0.76rem', color: '#64748b', fontWeight: 700 }}>VERIFIED SUBJECT</div>
          <div style={{ fontSize: '1.2rem', fontWeight: 800, marginTop: 2 }}>
            {report.query} {report.state ? `(${report.state})` : ''}
          </div>
          <div style={{ display: 'flex', gap: '1.25rem', flexWrap: 'wrap', marginTop: 10, fontSize: '0.84rem', fontWeight: 600 }}>
            <span>Indian Courts: <strong>{report.totalCourts}</strong></span>
            <span>Global AML/PEP: <strong>{report.aml.length}</strong></span>
            <span>MCA Corporate: <strong>{report.mca.length}</strong></span>
            <span>Defaulters/Tribunals: <strong>{report.defaulters.length + report.tribunals.length}</strong></span>
          </div>
        </div>

        {/* Court Records Table */}
        <h3 style={{ fontSize: '1rem', margin: '1.25rem 0 0.65rem', color: '#1e3a8a' }}>1. Indian Court Litigation Records</h3>
        {report.courts.length === 0 ? (
          <p style={{ fontSize: '0.86rem', color: '#64748b' }}>No adverse Indian court records matched.</p>
        ) : (
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8rem', marginBottom: '1rem' }}>
            <thead>
              <tr style={{ background: '#eff6ff', textAlign: 'left' }}>
                <th style={{ padding: '0.5rem', border: '1px solid #cbd5e1' }}>#</th>
                <th style={{ padding: '0.5rem', border: '1px solid #cbd5e1' }}>Party / Subject</th>
                <th style={{ padding: '0.5rem', border: '1px solid #cbd5e1' }}>CNR / Case No</th>
                <th style={{ padding: '0.5rem', border: '1px solid #cbd5e1' }}>Court</th>
                <th style={{ padding: '0.5rem', border: '1px solid #cbd5e1' }}>Status</th>
                {isQcVerified && (
                  <>
                    <th style={{ padding: '0.5rem', border: '1px solid #cbd5e1' }}>Legal QC Verdict</th>
                    <th style={{ padding: '0.5rem', border: '1px solid #cbd5e1' }}>Advocate Remarks</th>
                  </>
                )}
              </tr>
            </thead>
            <tbody>
              {report.courts.slice(0, 200).map((rec, i) => {
                const vb = VERDICT_BADGE[rec.verdict] || VERDICT_BADGE.pending;
                return (
                  <tr key={i}>
                    <td style={{ padding: '0.45rem', border: '1px solid #e2e8f0' }}>{i + 1}</td>
                    <td style={{ padding: '0.45rem', border: '1px solid #e2e8f0', fontWeight: 600 }}>{rec.party_name || rec.name || 'N/A'}</td>
                    <td style={{ padding: '0.45rem', border: '1px solid #e2e8f0', fontFamily: 'monospace' }}>{rec.cnr_number || rec.cnr || rec.case_number || '—'}</td>
                    <td style={{ padding: '0.45rem', border: '1px solid #e2e8f0' }}>{rec.court_name || rec.establishment || '—'}</td>
                    <td style={{ padding: '0.45rem', border: '1px solid #e2e8f0' }}>{rec.status || rec.case_status || 'Pending'}</td>
                    {isQcVerified && (
                      <>
                        <td style={{ padding: '0.45rem', border: '1px solid #e2e8f0' }}>
                          <span style={{ display: 'inline-block', padding: '0.15rem 0.45rem', borderRadius: 6, fontWeight: 800, fontSize: '0.7rem', background: vb.bg, color: vb.color }}>
                            {vb.label}
                          </span>
                        </td>
                        <td style={{ padding: '0.45rem', border: '1px solid #e2e8f0', fontSize: '0.76rem' }}>
                          {rec.advocate_remarks || rec.verification_basis || '—'}
                        </td>
                      </>
                    )}
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}

        {/* Digital Signature & Attestation Footer */}
        <div style={{ marginTop: '1.5rem', paddingTop: '1.1rem', borderTop: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'flex-end', flexWrap: 'wrap', gap: '1rem' }}>
          <div style={{ maxWidth: 520, fontSize: '0.74rem', color: '#64748b', lineHeight: 1.5 }}>
            <strong>Disclaimer:</strong> Compiled from Indian judicial records, global Sanctions/AML/PEP watchlists, MCA registries, and RBI defaulter disclosures.
            {isWhiteLabel && b.footer_text ? ` ${b.footer_text}` : ''}
            {isWhiteLabel && b.show_powered_by ? ' Verification Engine powered by Watch Dog AI.' : ''}
          </div>
          <div style={{ textAlign: 'right' }}>
            {showSig ? (
              <>
                <div style={{ fontSize: '0.7rem', fontWeight: 800, color: '#1e3a8a', textTransform: 'uppercase' }}>
                  Digitally Signed &amp; Attested
                </div>
                {b.has_signature && b.signature_data_url && (
                  <img src={b.signature_data_url} alt="Digital Signature" style={{ maxHeight: 50, maxWidth: 180, objectFit: 'contain', display: 'block', margin: '6px 0 4px auto' }} />
                )}
                <div style={{ fontSize: '0.84rem', fontWeight: 700 }}>{b.signatory_name || 'Authorized Signatory'}</div>
                {b.signatory_title && <div style={{ fontSize: '0.73rem', color: '#64748b' }}>{b.signatory_title}</div>}
              </>
            ) : (
              <>
                <div style={{ fontSize: '0.72rem', fontWeight: 800, color: '#1e3a8a' }}>WATCH DOG AI VERIFIED</div>
                <div style={{ fontSize: '0.78rem', fontWeight: 600 }}>Verification &amp; Compliance Desk</div>
              </>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

