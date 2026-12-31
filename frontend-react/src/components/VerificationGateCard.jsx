import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { apiFetch } from '../lib/api';

/**
 * Bottom-of-results Verification Gate:
 * "Potential Name Match — Verification Required"
 *   - YES: Submit matched case list to Legal Advocate QC Team (+ service mail + auto-split)
 *   - NO:  Acknowledge risk disclaimer & open unverified report at own risk
 */
export default function VerificationGateCard({
  sourceType = 'single_search',
  searchQuery = '',
  stateName = '',
  districtName = '',
  similarityThreshold = 85,
  cases = [],
  onProceedOwnRisk,
}) {
  const navigate = useNavigate();
  const [modalMode, setModalMode] = useState(null); // null | 'yes' | 'no'
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [submittedInfo, setSubmittedInfo] = useState(null);

  // Optional identity clues for Legal Team
  const [fatherName, setFatherName] = useState('');
  const [age, setAge] = useState('');
  const [address, setAddress] = useState('');
  const [notes, setNotes] = useState('');

  // Own-risk disclaimer checkbox
  const [riskAccepted, setRiskAccepted] = useState(false);

  if (!cases || cases.length === 0) return null;

  const handleConfirmLegalVerification = async (e) => {
    e.preventDefault();
    setError('');
    setSubmitting(true);
    try {
      const res = await apiFetch('/api/qc/requests', {
        method: 'POST',
        body: {
          source_type: sourceType,
          search_query: searchQuery,
          state_name: stateName || null,
          district_name: districtName || null,
          similarity_threshold: similarityThreshold,
          clues: {
            father_name: fatherName.trim() || undefined,
            age: age.trim() || undefined,
            address: address.trim() || undefined,
            notes: notes.trim() || undefined,
          },
          cases,
        },
      });
      setSubmittedInfo(res);
      setModalMode(null);
    } catch (err) {
      setError(err.message || 'Could not submit verification request. Please try again.');
    } finally {
      setSubmitting(false);
    }
  };

  const handleConfirmOwnRisk = async () => {
    if (!riskAccepted) {
      setError('Please check the acknowledgment box before proceeding.');
      return;
    }
    setError('');
    setSubmitting(true);
    try {
      await apiFetch('/api/qc/own-risk-disclaimer', {
        method: 'POST',
        body: {
          source_type: sourceType,
          search_query: searchQuery,
          matched_count: cases.length,
        },
      });
      setModalMode(null);
      if (typeof onProceedOwnRisk === 'function') {
        onProceedOwnRisk();
      }
    } catch (err) {
      setError(err.message || 'Could not log disclaimer. Please try again.');
    } finally {
      setSubmitting(false);
    }
  };

  if (submittedInfo) {
    return (
      <div
        className="wd-card"
        style={{
          border: '1.5px solid #10b981',
          background: 'rgba(16, 185, 129, 0.06)',
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: '1rem',
        }}
      >
        <div>
          <div style={{ fontSize: '0.74rem', fontWeight: 800, color: '#059669', letterSpacing: '0.8px' }}>
            SUBMITTED TO LEGAL VERIFICATION TEAM
          </div>
          <h3 style={{ margin: '0.25rem 0 0.35rem', fontSize: '1.1rem', fontWeight: 800 }}>
            Request {submittedInfo.request_code} Received ({submittedInfo.total_cases} case{submittedInfo.total_cases === 1 ? '' : 's'})
          </h3>
          <p style={{ margin: 0, fontSize: '0.86rem', color: 'var(--text-secondary)', maxWidth: 680 }}>
            {submittedInfo.message || 'Our legal team will cross-verify these records and share the verified report shortly.'}
            {submittedInfo.assigned_slices?.length > 0 && (
              <> Automatically split across <strong>{submittedInfo.assigned_slices.length}</strong> advocate(s) for faster turnaround.</>
            )}
          </p>
        </div>
        <button type="button" className="wd-btn-primary" onClick={() => navigate('/verifications')}>
          Track Verification Status →
        </button>
      </div>
    );
  }

  return (
    <>
      <div
        className="wd-card"
        style={{
          border: '1.5px solid #f59e0b',
          background: 'linear-gradient(135deg, rgba(245,158,11,0.08) 0%, rgba(37,99,235,0.04) 100%)',
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: '1rem',
        }}
      >
        <div style={{ maxWidth: 660 }}>
          <div
            style={{
              display: 'inline-block',
              fontSize: '0.72rem',
              fontWeight: 800,
              letterSpacing: '0.8px',
              padding: '0.2rem 0.6rem',
              borderRadius: 999,
              background: 'rgba(245, 158, 11, 0.18)',
              color: '#b45309',
              marginBottom: '0.45rem',
            }}
          >
            ⚠️ POTENTIAL NAME MATCH — VERIFICATION REQUIRED
          </div>
          <h3 style={{ margin: '0 0 0.35rem', fontSize: '1.08rem', fontWeight: 800 }}>
            Do you want our Legal Advocate Team to verify these {cases.length} potential match{cases.length === 1 ? '' : 'es'}?
          </h3>
          <p style={{ margin: 0, fontSize: '0.84rem', color: 'var(--text-secondary)', lineHeight: 1.5 }}>
            Common names in Indian court records frequently match different individuals. Click <strong>Yes</strong> to send this case list to our
            Advocate QC Team for cross-verification, or click <strong>No</strong> to download the unverified report at your own risk.
          </p>
        </div>

        <div style={{ display: 'flex', gap: '0.65rem', flexWrap: 'wrap', alignItems: 'center' }}>
          <button
            type="button"
            className="wd-btn-primary"
            style={{ background: '#059669' }}
            onClick={() => {
              setError('');
              setModalMode('yes');
            }}
          >
            ✓ Yes — Verify with Legal Team
          </button>
          <button
            type="button"
            className="wd-btn-secondary"
            style={{ borderColor: '#f59e0b', color: '#b45309' }}
            onClick={() => {
              setError('');
              setRiskAccepted(false);
              setModalMode('no');
            }}
          >
            No — Report at Own Risk
          </button>
        </div>
      </div>

      {/* Modal: YES — Submit to Legal Team */}
      {modalMode === 'yes' && (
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
            onSubmit={handleConfirmLegalVerification}
            style={{ width: '100%', maxWidth: 540, display: 'flex', flexDirection: 'column', gap: '0.9rem' }}
          >
            <div>
              <div style={{ fontSize: '0.72rem', fontWeight: 800, color: '#059669', letterSpacing: '0.8px' }}>
                LEGAL ADVOCATE QC VERIFICATION
              </div>
              <h3 style={{ margin: '0.2rem 0 0.25rem', fontSize: '1.15rem', fontWeight: 800 }}>
                Submit {cases.length} Record{cases.length === 1 ? '' : 's'} for Legal Cross-Verification
              </h3>
              <p style={{ margin: 0, fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
                Optionally share any known identity details below to help our advocates verify faster and rule out false positives.
              </p>
            </div>

            {error && <div className="wd-notice error">{error}</div>}

            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '0.75rem' }}>
              <div>
                <label style={{ display: 'block', fontSize: '0.76rem', fontWeight: 700, marginBottom: 4 }}>
                  Father&apos;s / Spouse&apos;s Name (optional)
                </label>
                <input
                  type="text"
                  className="wd-input"
                  placeholder="e.g. Subramaniam"
                  value={fatherName}
                  onChange={(e) => setFatherName(e.target.value)}
                />
              </div>
              <div>
                <label style={{ display: 'block', fontSize: '0.76rem', fontWeight: 700, marginBottom: 4 }}>
                  Age / DOB (optional)
                </label>
                <input
                  type="text"
                  className="wd-input"
                  placeholder="e.g. 42 or 1984"
                  value={age}
                  onChange={(e) => setAge(e.target.value)}
                />
              </div>
            </div>

            <div>
              <label style={{ display: 'block', fontSize: '0.76rem', fontWeight: 700, marginBottom: 4 }}>
                Known Address / Locality (optional)
              </label>
              <input
                type="text"
                className="wd-input"
                placeholder="e.g. Adyar, Chennai - 600020"
                value={address}
                onChange={(e) => setAddress(e.target.value)}
              />
            </div>

            <div>
              <label style={{ display: 'block', fontSize: '0.76rem', fontWeight: 700, marginBottom: 4 }}>
                Notes for Legal Team (optional)
              </label>
              <textarea
                className="wd-input"
                rows={2}
                placeholder="Any extra context (employer, urgency, specific case concerns)..."
                value={notes}
                onChange={(e) => setNotes(e.target.value)}
              />
            </div>

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.65rem', marginTop: '0.25rem' }}>
              <button type="button" className="wd-btn-secondary" onClick={() => setModalMode(null)} disabled={submitting}>
                Cancel
              </button>
              <button type="submit" className="wd-btn-primary" style={{ background: '#059669' }} disabled={submitting}>
                {submitting ? 'Submitting...' : 'Confirm & Send to Legal Team'}
              </button>
            </div>
          </form>
        </div>
      )}

      {/* Modal: NO — Own Risk Disclaimer */}
      {modalMode === 'no' && (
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
          <div className="wd-card" style={{ width: '100%', maxWidth: 500, display: 'flex', flexDirection: 'column', gap: '0.9rem' }}>
            <div>
              <div style={{ fontSize: '0.72rem', fontWeight: 800, color: '#b45309', letterSpacing: '0.8px' }}>
                UNVERIFIED REPORT — OWN RISK ACKNOWLEDGMENT
              </div>
              <h3 style={{ margin: '0.2rem 0 0.25rem', fontSize: '1.12rem', fontWeight: 800 }}>
                Proceed Without Legal Verification?
              </h3>
              <p style={{ margin: 0, fontSize: '0.83rem', color: 'var(--text-secondary)', lineHeight: 1.5 }}>
                The {cases.length} matched court record(s) are based on name similarity only and have <strong>not</strong> been verified to belong to the
                specific individual searched. The report will be marked <strong>UNVERIFIED — POTENTIAL NAME MATCHES ONLY</strong>.
              </p>
            </div>

            {error && <div className="wd-notice error">{error}</div>}

            <label
              style={{
                display: 'flex',
                alignItems: 'flex-start',
                gap: '0.6rem',
                padding: '0.75rem',
                borderRadius: 10,
                background: 'rgba(245, 158, 11, 0.08)',
                border: '1px solid rgba(245, 158, 11, 0.35)',
                fontSize: '0.82rem',
                cursor: 'pointer',
              }}
            >
              <input
                type="checkbox"
                checked={riskAccepted}
                onChange={(e) => setRiskAccepted(e.target.checked)}
                style={{ marginTop: 3 }}
              />
              <span>
                I understand these are unverified potential name matches that may belong to other individuals, and I accept full responsibility for
                downloading and using this report at my own risk.
              </span>
            </label>

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.65rem' }}>
              <button type="button" className="wd-btn-secondary" onClick={() => setModalMode(null)} disabled={submitting}>
                Cancel
              </button>
              <button
                type="button"
                className="wd-btn-primary"
                style={{ background: '#d97706' }}
                disabled={submitting || !riskAccepted}
                onClick={handleConfirmOwnRisk}
              >
                {submitting ? 'Preparing...' : 'Acknowledge & Get Report'}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}

