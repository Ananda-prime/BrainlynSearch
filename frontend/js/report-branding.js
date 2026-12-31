/**
 * Watch Dog AI — Report Branding & Digital Signature Settings UI
 * - Professional (purchased law_professional): Digital Signature & Attestation
 * - Enterprise (purchased org_admin / super_admin): Digital Signature + Company Logo White-Label
 * - Enforces strict standard image dimensions, aspect ratio, format, and file size before upload.
 */
(function () {
    'use strict';

    const DEFAULT_SPECS = {
        signature: {
            label: 'Digital Signature',
            recommended: '400 × 150 px',
            min_width: 200,
            max_width: 800,
            min_height: 80,
            max_height: 300,
            min_ratio: 1.6,
            max_ratio: 5.5,
            max_kb: 300,
            max_bytes: 300 * 1024,
        },
        logo: {
            label: 'Company Logo',
            recommended: '240 × 80 px',
            min_width: 120,
            max_width: 600,
            min_height: 40,
            max_height: 200,
            min_ratio: 1.0,
            max_ratio: 5.0,
            max_kb: 500,
            max_bytes: 500 * 1024,
        },
    };

    let _state = null;

    function _authHeaders() {
        const token =
            localStorage.getItem('access_token') ||
            sessionStorage.getItem('access_token') ||
            localStorage.getItem('token') ||
            sessionStorage.getItem('token') ||
            '';
        return token ? { Authorization: `Bearer ${token}` } : {};
    }

    function _esc(s) {
        return String(s || '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
    }

    function _showNotice(msg, type) {
        const box = document.getElementById('brandingNoticeBar');
        if (!box) return;
        const isErr = type === 'error';
        box.style.display = 'flex';
        box.style.background = isErr ? 'rgba(239,68,68,0.12)' : 'rgba(16,185,129,0.12)';
        box.style.border = isErr ? '1px solid rgba(239,68,68,0.35)' : '1px solid rgba(16,185,129,0.35)';
        box.style.color = isErr ? '#dc2626' : '#059669';
        box.innerHTML = `<span style="font-weight:700;">${isErr ? 'Validation Error:' : 'Saved:'}</span>&nbsp;<span>${_esc(msg)}</span>`;
        if (!isErr) {
            clearTimeout(box._timer);
            box._timer = setTimeout(() => {
                box.style.display = 'none';
            }, 4500);
        }
    }

    function _hideNotice() {
        const box = document.getElementById('brandingNoticeBar');
        if (box) box.style.display = 'none';
    }

    function _validateImageClient(file, assetType) {
        return new Promise((resolve, reject) => {
            const spec = (_state && _state.specs && _state.specs[assetType]) || DEFAULT_SPECS[assetType];
            const label = spec.label;

            if (!file) {
                reject(`Please select a ${label} image file.`);
                return;
            }
            const allowedTypes = ['image/png', 'image/jpeg', 'image/webp'];
            if (!allowedTypes.includes((file.type || '').toLowerCase())) {
                reject(`Unsupported file type. Only PNG, JPG, or WebP images are allowed for ${label}.`);
                return;
            }
            if (file.size > spec.max_bytes) {
                const kb = (file.size / 1024).toFixed(1);
                reject(`${label} is too large (${kb} KB). Maximum allowed size is ${spec.max_kb} KB (standard ${spec.recommended}).`);
                return;
            }

            const url = URL.createObjectURL(file);
            const img = new Image();
            img.onload = function () {
                const w = img.naturalWidth || img.width;
                const h = img.naturalHeight || img.height;
                URL.revokeObjectURL(url);

                if (w < spec.min_width || w > spec.max_width || h < spec.min_height || h > spec.max_height) {
                    reject(
                        `Invalid ${label} dimensions: ${w} × ${h} px. Standard size required: ${spec.recommended} ` +
                        `(accepted width ${spec.min_width}–${spec.max_width} px, height ${spec.min_height}–${spec.max_height} px).`
                    );
                    return;
                }
                const ratio = h ? w / h : 0;
                if (ratio < spec.min_ratio || ratio > spec.max_ratio) {
                    reject(
                        `Invalid ${label} aspect ratio (${ratio.toFixed(2)}:1 for ${w} × ${h} px). ` +
                        `Upload a standard horizontal ${label} (${spec.recommended}, ratio ${spec.min_ratio.toFixed(1)}:1 to ${spec.max_ratio.toFixed(1)}:1).`
                    );
                    return;
                }
                resolve({ width: w, height: h });
            };
            img.onerror = function () {
                URL.revokeObjectURL(url);
                reject(`Could not read ${label} image. Please upload a valid PNG, JPG, or WebP file.`);
            };
            img.src = url;
        });
    }

    function _updateLivePreview() {
        const b = (_state && _state.branding) || {};
        const canLogo = !!(_state && _state.can_edit_logo);

        const brandName = canLogo
            ? ((document.getElementById('brandingBrandName') || {}).value || '').trim()
            : '';
        const brandSubtitle = canLogo
            ? ((document.getElementById('brandingBrandSubtitle') || {}).value || '').trim()
            : '';
        const footerText = canLogo
            ? ((document.getElementById('brandingFooterText') || {}).value || '').trim()
            : '';
        const showPoweredBy = canLogo
            ? !!((document.getElementById('brandingShowPoweredBy') || {}).checked)
            : true;

        const sigName = ((document.getElementById('brandingSignatoryName') || {}).value || '').trim();
        const sigTitle = ((document.getElementById('brandingSignatoryTitle') || {}).value || '').trim();
        const sigAttest = ((document.getElementById('brandingAttestationText') || {}).value || '').trim();
        const enableSig = !!((document.getElementById('brandingEnableSignature') || {}).checked);

        const prevLogo = document.getElementById('brandingPreviewLogo');
        const prevTitle = document.getElementById('brandingPreviewTitle');
        const prevSub = document.getElementById('brandingPreviewSubtitle');
        const prevSigBox = document.getElementById('brandingPreviewSigBox');
        const prevFooter = document.getElementById('brandingPreviewFooter');

        if (prevLogo) {
            if (canLogo && b.has_logo && b.logo_data_url) {
                prevLogo.innerHTML = `<img src="${b.logo_data_url}" alt="Company Logo" style="max-height:38px; max-width:150px; object-fit:contain; display:block;">`;
            } else {
                prevLogo.innerHTML = `<img src="/assets/watchdog-icon.png" alt="Watch Dog AI" style="height:32px; width:32px; object-fit:contain;">`;
            }
        }
        if (prevTitle) {
            if (canLogo && (brandName || b.has_logo)) {
                prevTitle.innerHTML = _esc(brandName || (_state && _state.organization_name) || 'YOUR COMPANY');
            } else {
                prevTitle.innerHTML = `WATCH DOG <span style="color:#2563eb;">AI</span>`;
            }
        }
        if (prevSub) {
            if (canLogo && (brandSubtitle || brandName || b.has_logo)) {
                prevSub.textContent = brandSubtitle || 'Verification & Due Diligence Report';
            } else {
                prevSub.textContent = 'PERSON & GLOBAL CHECK';
            }
        }

        if (prevSigBox) {
            if (enableSig && (b.has_signature || sigName || sigTitle)) {
                prevSigBox.style.display = 'block';
                prevSigBox.innerHTML = `
                    <div style="font-size:10px; font-weight:700; text-transform:uppercase; letter-spacing:0.6px; color:#1e3a8a; margin-bottom:6px;">Digitally Signed &amp; Attested</div>
                    <div style="font-size:10.5px; color:#475569; margin-bottom:8px; line-height:1.45;">${_esc(sigAttest || 'I hereby certify that this verification report has been reviewed and attested.')}</div>
                    <div style="display:flex; align-items:flex-end; justify-content:space-between; gap:12px; flex-wrap:wrap;">
                        <div>
                            ${b.has_signature && b.signature_data_url
                                ? `<img src="${b.signature_data_url}" alt="Digital Signature" style="max-height:46px; max-width:160px; object-fit:contain; display:block; margin-bottom:4px;">`
                                : `<div style="font-size:10px; color:#94a3b8; font-style:italic; margin-bottom:4px;">[Upload standard 400 × 150 px signature]</div>`}
                            <div style="font-size:11.5px; font-weight:700; color:#0f172a;">${_esc(sigName || 'Authorized Signatory')}</div>
                            ${sigTitle ? `<div style="font-size:10px; color:#64748b;">${_esc(sigTitle)}</div>` : ''}
                        </div>
                        <div style="text-align:right; font-size:9.5px; color:#64748b;">
                            <div>Report ID: RPT-SAMPLE-001</div>
                            <div>Signed: ${new Date().toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: 'numeric' })}</div>
                        </div>
                    </div>
                `;
            } else {
                prevSigBox.style.display = 'none';
            }
        }

        if (prevFooter) {
            if (canLogo && (brandName || b.has_logo || footerText)) {
                const parts = [];
                if (footerText) parts.push(_esc(footerText));
                if (showPoweredBy) parts.push('Verification Engine powered by Watch Dog AI');
                prevFooter.textContent = parts.length ? parts.join('  •  ') : `${brandName || 'Enterprise'} — Confidential Verification Report`;
            } else {
                prevFooter.textContent = 'WATCH DOG AI — Person & Global Check • Confidential Report';
            }
        }
    }

    function _renderPanel() {
        const container = document.getElementById('brandingSettingsContent');
        if (!container) return;

        if (!_state || !_state.enabled || !_state.can_edit_signature) {
            container.innerHTML = `
                <div class="bento-card" style="padding:2.5rem; text-align:center;">
                    <div style="font-size:1.1rem; font-weight:700; color:var(--text-primary); margin-bottom:0.5rem;">
                        Report Branding &amp; Digital Signature
                    </div>
                    <p style="font-size:0.9rem; color:var(--text-secondary); max-width:520px; margin:0 auto 1rem;">
                        Self-attested Digital Signatures are included with the <strong>Professional</strong> plan, and full
                        Company Logo White-Label Reports are included with the <strong>Enterprise</strong> plan.
                    </p>
                </div>
            `;
            return;
        }

        const b = _state.branding || {};
        const _curRole = String(_state.role || window.currentUserRole || (window.currentUserProfile && window.currentUserProfile.role) || '').toLowerCase().trim();
        const isLawProf = (_curRole === 'law_professional' || _curRole === 'individual');
        const isOrgAdmin = (_curRole === 'org_admin');
        const isSuperAdmin = (_curRole === 'super_admin');
        const canLogo = isSuperAdmin || isOrgAdmin || (!!_state.can_edit_logo && !isLawProf);
        const canSignature = isSuperAdmin || isLawProf;
        const sigSpec = (_state.specs && _state.specs.signature) || DEFAULT_SPECS.signature;
        const logoSpec = (_state.specs && _state.specs.logo) || DEFAULT_SPECS.logo;

        const tierBadge = isOrgAdmin
            ? `<span style="font-size:0.74rem; font-weight:700; padding:0.25rem 0.7rem; border-radius:999px; background:rgba(37,99,235,0.12); color:#1d4ed8; border:1px solid rgba(37,99,235,0.28);">Enterprise • Company Logo &amp; White-Label</span>`
            : isLawProf
                ? `<span style="font-size:0.74rem; font-weight:700; padding:0.25rem 0.7rem; border-radius:999px; background:rgba(16,185,129,0.12); color:#059669; border:1px solid rgba(16,185,129,0.28);">Law Professional • Self-Attested Digital Sign</span>`
                : `<span style="font-size:0.74rem; font-weight:700; padding:0.25rem 0.7rem; border-radius:999px; background:rgba(37,99,235,0.12); color:#1d4ed8; border:1px solid rgba(37,99,235,0.28);">Super Admin • White-Label &amp; Digital Sign</span>`;

        const logoCardHtml = canLogo
            ? `
            <div class="bento-card" style="padding:1.5rem; margin-bottom:1.25rem;">
                <div style="display:flex; align-items:center; justify-content:space-between; gap:1rem; flex-wrap:wrap; margin-bottom:1rem;">
                    <div>
                        <h3 style="margin:0 0 0.25rem; font-size:1.05rem; font-weight:700; color:var(--text-primary);">Company Logo &amp; White-Label Header</h3>
                        <p style="margin:0; font-size:0.83rem; color:var(--text-secondary);">Replaces Watch Dog AI branding on all Web Reports, PDF downloads, team reports, and Partner API PDFs.</p>
                    </div>
                    <span style="font-size:0.72rem; font-weight:700; padding:0.2rem 0.6rem; border-radius:999px; background:rgba(37,99,235,0.1); color:#2563eb;">ENTERPRISE</span>
                </div>

                <div style="display:grid; grid-template-columns:minmax(220px, 280px) 1fr; gap:1.25rem; align-items:start;">
                    <div>
                        <div style="border:1.5px dashed var(--border-color); border-radius:12px; padding:1rem; text-align:center; background:var(--bg-secondary);">
                            <div id="brandingLogoThumb" style="min-height:66px; display:flex; align-items:center; justify-content:center; margin-bottom:0.75rem; background:#ffffff; border-radius:8px; padding:0.5rem; border:1px solid rgba(148,163,184,0.25);">
                                ${b.has_logo && b.logo_data_url
                                    ? `<img src="${b.logo_data_url}" alt="Company Logo" style="max-height:52px; max-width:200px; object-fit:contain;">`
                                    : `<span style="font-size:0.78rem; color:#94a3b8;">No logo uploaded yet</span>`}
                            </div>
                            ${b.logo_dimensions ? `<div style="font-size:0.74rem; color:#059669; font-weight:600; margin-bottom:0.6rem;">Uploaded: ${_esc(b.logo_dimensions)}</div>` : ''}
                            <input type="file" id="brandingLogoInput" accept="image/png,image/jpeg,image/webp" style="display:none;" onchange="window._wdUploadBrandingAsset('logo', this)">
                            <div style="display:flex; gap:0.5rem; justify-content:center; flex-wrap:wrap;">
                                <button type="button" class="btn-primary" style="padding:0.48rem 0.95rem; font-size:0.8rem;" onclick="document.getElementById('brandingLogoInput').click()">
                                    ${b.has_logo ? 'Replace Logo' : 'Upload Logo'}
                                </button>
                                ${b.has_logo ? `<button type="button" class="btn-secondary" style="padding:0.48rem 0.85rem; font-size:0.8rem; color:#dc2626;" onclick="window._wdDeleteBrandingAsset('logo')">Remove</button>` : ''}
                            </div>
                            <div style="margin-top:0.65rem; font-size:0.73rem; color:var(--text-secondary); line-height:1.45;">
                                <strong>Standard size only:</strong> ${logoSpec.recommended}<br>
                                Accepted: ${logoSpec.min_width}–${logoSpec.max_width} × ${logoSpec.min_height}–${logoSpec.max_height} px • PNG/JPG/WebP • Max ${logoSpec.max_kb} KB
                            </div>
                        </div>
                    </div>

                    <div style="display:flex; flex-direction:column; gap:0.85rem;">
                        <div>
                            <label style="display:block; font-size:0.8rem; font-weight:600; color:var(--text-secondary); margin-bottom:0.35rem;">Company / Brand Display Name</label>
                            <input type="text" id="brandingBrandName" class="dev-input" value="${_esc(b.brand_name)}" placeholder="e.g. Acme Legal &amp; Compliance" maxlength="100" oninput="window._wdRefreshBrandingPreview()">
                        </div>
                        <div>
                            <label style="display:block; font-size:0.8rem; font-weight:600; color:var(--text-secondary); margin-bottom:0.35rem;">Report Subtitle / Tagline</label>
                            <input type="text" id="brandingBrandSubtitle" class="dev-input" value="${_esc(b.brand_subtitle)}" placeholder="e.g. Corporate Background &amp; Litigation Verification" maxlength="140" oninput="window._wdRefreshBrandingPreview()">
                        </div>
                        <div>
                            <label style="display:block; font-size:0.8rem; font-weight:600; color:var(--text-secondary); margin-bottom:0.35rem;">Custom Report Footer / Confidentiality Notice</label>
                            <input type="text" id="brandingFooterText" class="dev-input" value="${_esc(b.footer_text)}" placeholder="e.g. Acme Compliance Pvt. Ltd. • Confidential Due Diligence Report" maxlength="240" oninput="window._wdRefreshBrandingPreview()">
                        </div>
                        <label style="display:flex; align-items:center; gap:0.55rem; font-size:0.82rem; color:var(--text-secondary); cursor:pointer;">
                            <input type="checkbox" id="brandingShowPoweredBy" ${b.show_powered_by ? 'checked' : ''} onchange="window._wdRefreshBrandingPreview()">
                            <span>Show subtle &ldquo;Verification Engine powered by Watch Dog AI&rdquo; in report footer</span>
                        </label>
                    </div>
                </div>
            </div>
            `
            : '';

        const sigCardHtml = canSignature
            ? `
            <div class="bento-card" style="padding:1.5rem; margin-bottom:1.25rem;">
                <div style="display:flex; align-items:center; justify-content:space-between; gap:1rem; flex-wrap:wrap; margin-bottom:1rem;">
                    <div>
                        <h3 style="margin:0 0 0.25rem; font-size:1.05rem; font-weight:700; color:var(--text-primary);">Digital Signature &amp; Self-Attestation</h3>
                        <p style="margin:0; font-size:0.83rem; color:var(--text-secondary);">Embedded at the bottom of your web reports and encrypted PDF downloads with report ID &amp; timestamp.</p>
                    </div>
                    <label style="display:flex; align-items:center; gap:0.5rem; font-size:0.83rem; font-weight:600; color:var(--text-primary); cursor:pointer;">
                        <input type="checkbox" id="brandingEnableSignature" ${b.enable_signature !== false ? 'checked' : ''} onchange="window._wdRefreshBrandingPreview()">
                        <span>Include on Reports</span>
                    </label>
                </div>

                <div style="display:grid; grid-template-columns:minmax(220px, 280px) 1fr; gap:1.25rem; align-items:start;">
                    <div>
                        <div style="border:1.5px dashed var(--border-color); border-radius:12px; padding:1rem; text-align:center; background:var(--bg-secondary);">
                            <div id="brandingSigThumb" style="min-height:66px; display:flex; align-items:center; justify-content:center; margin-bottom:0.75rem; background:#ffffff; border-radius:8px; padding:0.5rem; border:1px solid rgba(148,163,184,0.25);">
                                ${b.has_signature && b.signature_data_url
                                    ? `<img src="${b.signature_data_url}" alt="Digital Signature" style="max-height:54px; max-width:210px; object-fit:contain;">`
                                    : `<span style="font-size:0.78rem; color:#94a3b8;">No signature uploaded yet</span>`}
                            </div>
                            ${b.signature_dimensions ? `<div style="font-size:0.74rem; color:#059669; font-weight:600; margin-bottom:0.6rem;">Uploaded: ${_esc(b.signature_dimensions)}</div>` : ''}
                            <input type="file" id="brandingSigInput" accept="image/png,image/jpeg,image/webp" style="display:none;" onchange="window._wdUploadBrandingAsset('signature', this)">
                            <div style="display:flex; gap:0.5rem; justify-content:center; flex-wrap:wrap;">
                                <button type="button" class="btn-primary" style="padding:0.48rem 0.95rem; font-size:0.8rem;" onclick="document.getElementById('brandingSigInput').click()">
                                    ${b.has_signature ? 'Replace Signature' : 'Upload Signature'}
                                </button>
                                ${b.has_signature ? `<button type="button" class="btn-secondary" style="padding:0.48rem 0.85rem; font-size:0.8rem; color:#dc2626;" onclick="window._wdDeleteBrandingAsset('signature')">Remove</button>` : ''}
                            </div>
                            <div style="margin-top:0.65rem; font-size:0.73rem; color:var(--text-secondary); line-height:1.45;">
                                <strong>Standard size only:</strong> ${sigSpec.recommended}<br>
                                Accepted: ${sigSpec.min_width}–${sigSpec.max_width} × ${sigSpec.min_height}–${sigSpec.max_height} px • Landscape PNG/JPG/WebP • Max ${sigSpec.max_kb} KB
                            </div>
                        </div>
                    </div>

                    <div style="display:flex; flex-direction:column; gap:0.85rem;">
                        <div style="display:grid; grid-template-columns:1fr 1fr; gap:0.85rem;">
                            <div>
                                <label style="display:block; font-size:0.8rem; font-weight:600; color:var(--text-secondary); margin-bottom:0.35rem;">Authorized Signatory Name</label>
                                <input type="text" id="brandingSignatoryName" class="dev-input" value="${_esc(b.signatory_name)}" placeholder="e.g. Adv. Rajesh Khanna" maxlength="100" oninput="window._wdRefreshBrandingPreview()">
                            </div>
                            <div>
                                <label style="display:block; font-size:0.8rem; font-weight:600; color:var(--text-secondary); margin-bottom:0.35rem;">Designation / Bar Council or Reg. ID</label>
                                <input type="text" id="brandingSignatoryTitle" class="dev-input" value="${_esc(b.signatory_title)}" placeholder="e.g. Senior Partner • TN/1234/2018" maxlength="140" oninput="window._wdRefreshBrandingPreview()">
                            </div>
                        </div>
                        <div>
                            <label style="display:block; font-size:0.8rem; font-weight:600; color:var(--text-secondary); margin-bottom:0.35rem;">Attestation Statement</label>
                            <textarea id="brandingAttestationText" class="dev-input" rows="2" maxlength="320" style="resize:vertical; font-family:inherit;" oninput="window._wdRefreshBrandingPreview()">${_esc(b.attestation_text)}</textarea>
                        </div>
                    </div>
                </div>
            </div>`
            : '';

        container.innerHTML = `
            <div style="display:flex; align-items:center; justify-content:space-between; gap:1rem; flex-wrap:wrap; margin-bottom:1.25rem;">
                <div>
                    <div style="display:flex; align-items:center; gap:0.75rem; flex-wrap:wrap;">
                        <h2 style="margin:0; font-size:1.55rem; font-weight:800; color:var(--text-primary);">${isOrgAdmin ? 'Company Logo &amp; White-Label Settings' : isLawProf ? 'Digital Signature &amp; Self-Attestation' : 'Report Branding &amp; Digital Signature'}</h2>
                        ${tierBadge}
                    </div>
                    <p style="margin:0.35rem 0 0; font-size:0.88rem; color:var(--text-secondary);">
                        ${isOrgAdmin ? 'Configure your company logo and white-label header for organization verification reports.' : isLawProf ? 'Configure your authorized digital signature for self-attested verification reports.' : 'Configure your white-label company logo and authorized digital signature for verification reports.'}
                    </p>
                </div>
                <button type="button" class="btn-primary" id="btnSaveBrandingSettings" onclick="window._wdSaveBrandingText()" style="padding:0.65rem 1.35rem; font-weight:700;">
                    Save Settings
                </button>
            </div>

            <div id="brandingNoticeBar" style="display:none; align-items:center; padding:0.75rem 1rem; border-radius:10px; font-size:0.84rem; margin-bottom:1.1rem;"></div>

            ${logoCardHtml}

            ${sigCardHtml}

            <div class="bento-card" style="padding:1.5rem;">
                <div style="font-size:0.82rem; font-weight:700; text-transform:uppercase; letter-spacing:0.6px; color:var(--text-secondary); margin-bottom:0.85rem;">
                    Live Report Preview
                </div>
                <div style="background:#ffffff; color:#0f172a; border:1px solid #cbd5e1; border-radius:12px; padding:1.25rem 1.4rem; box-shadow:0 4px 16px rgba(15,23,42,0.06);">
                    <div style="display:flex; align-items:center; justify-content:space-between; padding-bottom:0.85rem; border-bottom:2px solid #e2e8f0; gap:1rem;">
                        <div style="display:flex; align-items:center; gap:0.75rem;">
                            <div id="brandingPreviewLogo"></div>
                            <div>
                                <div id="brandingPreviewTitle" style="font-size:1.05rem; font-weight:800; letter-spacing:0.4px; color:#0f172a;"></div>
                                <div id="brandingPreviewSubtitle" style="font-size:0.68rem; font-weight:600; color:#64748b; letter-spacing:0.8px; text-transform:uppercase;"></div>
                            </div>
                        </div>
                        <div style="text-align:right; font-size:0.72rem; color:#475569;">
                            <div style="font-weight:700; color:#1e3a8a;">EXECUTIVE VERIFICATION REPORT</div>
                            <div>Quad-Source Risk Assessment</div>
                        </div>
                    </div>

                    <div style="padding:0.9rem 0; font-size:0.78rem; color:#64748b; border-bottom:1px dashed #e2e8f0;">
                        Subject Summary • Indian Court Records • Global AML/PEP • MCA Corporate • RBI Defaulters &amp; Tribunals
                    </div>

                    <div id="brandingPreviewSigBox" style="margin-top:0.9rem; padding:0.85rem 1rem; background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px;"></div>

                    <div id="brandingPreviewFooter" style="margin-top:0.85rem; padding-top:0.6rem; border-top:1px solid #e2e8f0; font-size:0.7rem; color:#64748b; text-align:center;"></div>
                </div>
            </div>
        `;

        _updateLivePreview();
    }

    async function loadReportBrandingSettings() {
        const container = document.getElementById('brandingSettingsContent');
        if (container) {
            container.innerHTML = `<div style="padding:2.5rem; text-align:center; color:var(--text-secondary);">Loading Report Branding settings...</div>`;
        }
        try {
            const res = await fetch('/api/settings/report-branding', {
                credentials: 'same-origin',
                headers: _authHeaders(),
            });
            if (!res.ok) {
                throw new Error(`HTTP ${res.status}`);
            }
            _state = await res.json();
            _renderPanel();
        } catch (err) {
            if (container) {
                container.innerHTML = `<div style="padding:2rem; text-align:center; color:#dc2626;">Could not load branding settings. Please refresh and try again.</div>`;
            }
        }
    }

    async function saveBrandingText() {
        _hideNotice();
        const btn = document.getElementById('btnSaveBrandingSettings');
        const orig = btn ? btn.innerText : 'Save Settings';
        if (btn) {
            btn.disabled = true;
            btn.innerText = 'Saving...';
        }
        try {
            const payload = {
                brand_name: ((document.getElementById('brandingBrandName') || {}).value || '').trim(),
                brand_subtitle: ((document.getElementById('brandingBrandSubtitle') || {}).value || '').trim(),
                footer_text: ((document.getElementById('brandingFooterText') || {}).value || '').trim(),
                show_powered_by: !!((document.getElementById('brandingShowPoweredBy') || {}).checked),
                signatory_name: ((document.getElementById('brandingSignatoryName') || {}).value || '').trim(),
                signatory_title: ((document.getElementById('brandingSignatoryTitle') || {}).value || '').trim(),
                attestation_text: ((document.getElementById('brandingAttestationText') || {}).value || '').trim(),
                enable_signature: !!((document.getElementById('brandingEnableSignature') || {}).checked),
            };
            const res = await fetch('/api/settings/report-branding', {
                method: 'PUT',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', ..._authHeaders() },
                body: JSON.stringify(payload),
            });
            const data = await res.json();
            if (!res.ok) {
                _showNotice(data.detail || 'Failed to save branding settings.', 'error');
                return;
            }
            _state = data;
            _renderPanel();
            _showNotice(data.message || 'Report branding settings saved.', 'success');
        } catch (err) {
            _showNotice('Network error while saving settings.', 'error');
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.innerText = orig;
            }
        }
    }

    async function uploadBrandingAsset(assetType, inputEl) {
        _hideNotice();
        const file = inputEl && inputEl.files && inputEl.files[0];
        if (!file) return;
        try {
            await _validateImageClient(file, assetType);
        } catch (validationMsg) {
            _showNotice(validationMsg, 'error');
            inputEl.value = '';
            return;
        }

        const fd = new FormData();
        fd.append('asset_type', assetType);
        fd.append('file', file);

        try {
            const res = await fetch('/api/settings/report-branding/upload', {
                method: 'POST',
                credentials: 'same-origin',
                headers: _authHeaders(),
                body: fd,
            });
            const data = await res.json();
            if (!res.ok) {
                _showNotice(data.detail || 'Upload failed.', 'error');
                inputEl.value = '';
                return;
            }
            _state = data;
            _renderPanel();
            _showNotice(data.message || 'Image uploaded successfully.', 'success');
        } catch (err) {
            _showNotice('Network error while uploading image.', 'error');
        } finally {
            if (inputEl) inputEl.value = '';
        }
    }

    async function deleteBrandingAsset(assetType) {
        _hideNotice();
        try {
            const res = await fetch(`/api/settings/report-branding/asset/${encodeURIComponent(assetType)}`, {
                method: 'DELETE',
                credentials: 'same-origin',
                headers: _authHeaders(),
            });
            const data = await res.json();
            if (!res.ok) {
                _showNotice(data.detail || 'Could not remove image.', 'error');
                return;
            }
            _state = data;
            _renderPanel();
            _showNotice(data.message || 'Image removed.', 'success');
        } catch (err) {
            _showNotice('Network error while removing image.', 'error');
        }
    }

    window.loadReportBrandingSettings = loadReportBrandingSettings;
    window._wdSaveBrandingText = saveBrandingText;
    window._wdUploadBrandingAsset = uploadBrandingAsset;
    window._wdDeleteBrandingAsset = deleteBrandingAsset;
    window._wdRefreshBrandingPreview = _updateLivePreview;
})();

