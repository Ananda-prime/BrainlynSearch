import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../lib/api';
import { useAuth } from '../context/AuthContext';

function validateStandardImage(file, spec) {
  return new Promise((resolve, reject) => {
    if (!file) return reject(`Please choose a ${spec.label} image.`);
    if (!['image/png', 'image/jpeg', 'image/webp'].includes((file.type || '').toLowerCase())) {
      return reject(`Only PNG, JPG, or WebP images are allowed for ${spec.label}.`);
    }
    if (file.size > spec.max_bytes) {
      return reject(`${spec.label} exceeds ${spec.max_kb} KB (standard ${spec.recommended}).`);
    }
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      const w = img.naturalWidth || img.width;
      const h = img.naturalHeight || img.height;
      URL.revokeObjectURL(url);
      if (w < spec.min_width || w > spec.max_width || h < spec.min_height || h > spec.max_height) {
        return reject(
          `Invalid ${spec.label} dimensions: ${w} × ${h} px. Standard size required: ${spec.recommended} ` +
            `(accepted ${spec.min_width}–${spec.max_width} × ${spec.min_height}–${spec.max_height} px).`
        );
      }
      const ratio = h ? w / h : 0;
      if (ratio < spec.min_ratio || ratio > spec.max_ratio) {
        return reject(
          `Invalid ${spec.label} aspect ratio (${ratio.toFixed(2)}:1). Required ${spec.min_ratio.toFixed(1)}:1 to ${spec.max_ratio.toFixed(1)}:1.`
        );
      }
      resolve({ w, h });
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      reject(`Unable to read ${spec.label} image.`);
    };
    img.src = url;
  });
}

export default function ReportSettingsPage() {
  const { isOrgAdmin } = useAuth();
  const [cfg, setCfg] = useState(null);
  const [form, setForm] = useState({
    brand_name: '',
    brand_subtitle: '',
    footer_text: '',
    show_powered_by: false,
    signatory_name: '',
    signatory_title: '',
    attestation_text: '',
    enable_signature: true,
  });
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState(null);

  const applyConfig = (data) => {
    setCfg(data);
    const b = data?.branding || {};
    setForm({
      brand_name: b.brand_name || '',
      brand_subtitle: b.brand_subtitle || '',
      footer_text: b.footer_text || '',
      show_powered_by: Boolean(b.show_powered_by),
      signatory_name: b.signatory_name || '',
      signatory_title: b.signatory_title || '',
      attestation_text: b.attestation_text || '',
      enable_signature: b.enable_signature !== false,
    });
  };

  const loadSettings = useCallback(async () => {
    setLoading(true);
    try {
      const data = await apiFetch('/api/settings/report-branding');
      applyConfig(data);
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Could not load report settings.' });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadSettings();
  }, [loadSettings]);

  const handleSave = async () => {
    setSaving(true);
    setNotice(null);
    try {
      const data = await apiFetch('/api/settings/report-branding', {
        method: 'PUT',
        body: form,
      });
      applyConfig(data);
      setNotice({ type: 'success', msg: data.message || 'Settings saved.' });
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Failed to save settings.' });
    } finally {
      setSaving(false);
    }
  };

  const handleUpload = async (assetType, e) => {
    const input = e.target;
    const file = input.files?.[0];
    if (!file) return;
    setNotice(null);
    try {
      const spec = cfg?.specs?.[assetType];
      if (spec) await validateStandardImage(file, spec);
      const fd = new FormData();
      fd.append('asset_type', assetType);
      fd.append('file', file);
      const data = await apiFetch('/api/settings/report-branding/upload', {
        method: 'POST',
        body: fd,
      });
      applyConfig(data);
      setNotice({ type: 'success', msg: data.message || 'Uploaded successfully.' });
    } catch (err) {
      setNotice({ type: 'error', msg: typeof err === 'string' ? err : err.message || 'Upload failed.' });
    } finally {
      input.value = '';
    }
  };

  const handleDelete = async (assetType) => {
    setNotice(null);
    try {
      const data = await apiFetch(`/api/settings/report-branding/asset/${assetType}`, { method: 'DELETE' });
      applyConfig(data);
      setNotice({ type: 'success', msg: data.message || 'Removed.' });
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Delete failed.' });
    }
  };

  if (loading) {
    return <div className="wd-card" style={{ textAlign: 'center', padding: '2.5rem' }}>Loading Report Settings...</div>;
  }

  if (!cfg?.enabled || !cfg?.can_edit_signature) {
    return (
      <div className="wd-card" style={{ textAlign: 'center', padding: '2.5rem' }}>
        <h3 style={{ marginTop: 0 }}>Report Branding &amp; Digital Signature</h3>
        <p style={{ color: 'var(--text-secondary)' }}>
          Available for purchased <strong>Professional</strong> (Digital Signature) and <strong>Enterprise</strong> (Logo + Digital Signature) accounts.
        </p>
      </div>
    );
  }

  const b = cfg.branding || {};
  const canLogo = Boolean(cfg.can_edit_logo);
  const logoSpec = cfg.specs?.logo;
  const sigSpec = cfg.specs?.signature;

  return (
    <div style={{ maxWidth: 1080, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '1rem' }}>
        <div>
          <h2 style={{ margin: 0, fontSize: '1.55rem', fontWeight: 800 }}>Report Branding &amp; Digital Signature</h2>
          <p style={{ margin: '0.3rem 0 0', fontSize: '0.88rem', color: 'var(--text-secondary)' }}>
            Standard-size uploads enforced automatically for crisp Web &amp; PDF reports.
          </p>
        </div>
        <button type="button" className="wd-btn-primary" onClick={handleSave} disabled={saving}>
          {saving ? 'Saving...' : 'Save Settings'}
        </button>
      </div>

      {notice && <div className={`wd-notice ${notice.type}`}>{notice.msg}</div>}

      {canLogo && (
        <div className="wd-card">
          <h3 style={{ margin: '0 0 0.9rem', fontSize: '1.05rem', fontWeight: 700 }}>
            Company Logo &amp; White-Label Header (Enterprise)
          </h3>
          <div style={{ display: 'grid', gridTemplateColumns: 'minmax(220px, 270px) 1fr', gap: '1.25rem' }}>
            <div style={{ border: '1.5px dashed var(--border)', borderRadius: 12, padding: '1rem', textAlign: 'center' }}>
              <div style={{ minHeight: 64, background: '#fff', borderRadius: 8, display: 'flex', alignItems: 'center', justifyContent: 'center', marginBottom: 8, padding: 8 }}>
                {b.has_logo && b.logo_data_url ? (
                  <img src={b.logo_data_url} alt="Logo" style={{ maxHeight: 50, maxWidth: 190, objectFit: 'contain' }} />
                ) : (
                  <span style={{ fontSize: '0.78rem', color: '#94a3b8' }}>No logo uploaded</span>
                )}
              </div>
              <label className="wd-btn-primary" style={{ padding: '0.45rem 0.9rem', fontSize: '0.8rem', cursor: 'pointer' }}>
                {b.has_logo ? 'Replace Logo' : 'Upload Logo'}
                <input type="file" accept="image/png,image/jpeg,image/webp" hidden onChange={(e) => handleUpload('logo', e)} />
              </label>
              {b.has_logo && (
                <button type="button" className="wd-btn-secondary" style={{ marginLeft: 8, color: '#dc2626' }} onClick={() => handleDelete('logo')}>
                  Remove
                </button>
              )}
              {logoSpec && (
                <div style={{ marginTop: 8, fontSize: '0.72rem', color: 'var(--text-secondary)' }}>
                  <strong>Standard:</strong> {logoSpec.recommended} ({logoSpec.min_width}–{logoSpec.max_width} × {logoSpec.min_height}–{logoSpec.max_height} px, ≤ {logoSpec.max_kb} KB)
                </div>
              )}
            </div>

            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
              <input className="wd-input" placeholder="Company / Brand Display Name" value={form.brand_name} onChange={(e) => setForm({ ...form, brand_name: e.target.value })} />
              <input className="wd-input" placeholder="Report Subtitle / Tagline" value={form.brand_subtitle} onChange={(e) => setForm({ ...form, brand_subtitle: e.target.value })} />
              <input className="wd-input" placeholder="Custom Footer / Confidentiality Notice" value={form.footer_text} onChange={(e) => setForm({ ...form, footer_text: e.target.value })} />
              <label style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
                <input type="checkbox" checked={form.show_powered_by} onChange={(e) => setForm({ ...form, show_powered_by: e.target.checked })} />
                Show subtle &ldquo;Verification Engine powered by Watch Dog AI&rdquo; in footer
              </label>
            </div>
          </div>
        </div>
      )}

      {!isOrgAdmin && (
      <div className="wd-card">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.9rem' }}>
          <h3 style={{ margin: 0, fontSize: '1.05rem', fontWeight: 700 }}>Digital Signature &amp; Self-Attestation</h3>
          <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: '0.84rem', fontWeight: 600 }}>
            <input type="checkbox" checked={form.enable_signature} onChange={(e) => setForm({ ...form, enable_signature: e.target.checked })} />
            Include on Reports
          </label>
        </div>

        <div style={{ display: 'grid', gridTemplateColumns: 'minmax(220px, 270px) 1fr', gap: '1.25rem' }}>
          <div style={{ border: '1.5px dashed var(--border)', borderRadius: 12, padding: '1rem', textAlign: 'center' }}>
            <div style={{ minHeight: 64, background: '#fff', borderRadius: 8, display: 'flex', alignItems: 'center', justifyContent: 'center', marginBottom: 8, padding: 8 }}>
              {b.has_signature && b.signature_data_url ? (
                <img src={b.signature_data_url} alt="Signature" style={{ maxHeight: 52, maxWidth: 200, objectFit: 'contain' }} />
              ) : (
                <span style={{ fontSize: '0.78rem', color: '#94a3b8' }}>No signature uploaded</span>
              )}
            </div>
            <label className="wd-btn-primary" style={{ padding: '0.45rem 0.9rem', fontSize: '0.8rem', cursor: 'pointer' }}>
              {b.has_signature ? 'Replace Signature' : 'Upload Signature'}
              <input type="file" accept="image/png,image/jpeg,image/webp" hidden onChange={(e) => handleUpload('signature', e)} />
            </label>
            {b.has_signature && (
              <button type="button" className="wd-btn-secondary" style={{ marginLeft: 8, color: '#dc2626' }} onClick={() => handleDelete('signature')}>
                Remove
              </button>
            )}
            {sigSpec && (
              <div style={{ marginTop: 8, fontSize: '0.72rem', color: 'var(--text-secondary)' }}>
                <strong>Standard:</strong> {sigSpec.recommended} ({sigSpec.min_width}–{sigSpec.max_width} × {sigSpec.min_height}–{sigSpec.max_height} px, ≤ {sigSpec.max_kb} KB)
              </div>
            )}
          </div>

          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '0.75rem' }}>
              <input className="wd-input" placeholder="Authorized Signatory Name" value={form.signatory_name} onChange={(e) => setForm({ ...form, signatory_name: e.target.value })} />
              <input className="wd-input" placeholder="Designation / Bar Council or Reg. ID" value={form.signatory_title} onChange={(e) => setForm({ ...form, signatory_title: e.target.value })} />
            </div>
            <textarea className="wd-input" rows={2} placeholder="Attestation Statement" value={form.attestation_text} onChange={(e) => setForm({ ...form, attestation_text: e.target.value })} />
          </div>
        </div>
      </div>
      )}
    </div>
  );
}

