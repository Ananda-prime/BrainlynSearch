/* ═══════════════════════════════════════════════════════════════
   WATCH DOG AI — QC ADVOCATE eCOURTS CNR SEARCH MODULE
   Active ONLY for qc_advocate_user & qc_advocate_admin roles.
   ═══════════════════════════════════════════════════════════════ */

(function () {
    'use strict';

    let _isMounted = false;
    let _isLoading = false;

    function getAuthHeaders() {
        const token =
            localStorage.getItem('access_token') ||
            sessionStorage.getItem('access_token') ||
            localStorage.getItem('token') ||
            sessionStorage.getItem('token');
        return token ? { Authorization: `Bearer ${token}` } : {};
    }

    function escapeHtml(val) {
        if (val === null || val === undefined) return '';
        return String(val)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function formatFileSize(bytes) {
        const n = Number(bytes);
        if (!Number.isFinite(n) || n <= 0) return '—';
        if (n < 1024) return `${n} B`;
        if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
        return `${(n / (1024 * 1024)).toFixed(2)} MB`;
    }

    function injectStyles() {
        if (document.getElementById('qc-cnr-search-styles')) return;
        const style = document.createElement('style');
        style.id = 'qc-cnr-search-styles';
        style.textContent = `
            .qc-cnr-wrap {
                display: flex;
                flex-direction: column;
                gap: 1.25rem;
            }
            .qc-cnr-card {
                background: var(--card-bg, rgba(30, 41, 59, 0.78));
                border: 1px solid var(--border, rgba(255, 255, 255, 0.1));
                border-radius: 18px;
                padding: 1.5rem 1.75rem;
                color: var(--text, #f1f5f9);
                box-shadow: 0 14px 36px rgba(0, 0, 0, 0.28);
            }
            [data-theme="light"] .qc-cnr-card {
                background: #ffffff;
                border-color: #e2e8f0;
                color: #0f172a;
                box-shadow: 0 8px 28px rgba(15, 23, 42, 0.06);
            }
            .qc-cnr-header-row {
                display: flex;
                align-items: center;
                justify-content: space-between;
                flex-wrap: wrap;
                gap: 0.75rem;
                margin-bottom: 1rem;
            }
            .qc-cnr-title {
                font-size: 1.25rem;
                font-weight: 700;
                margin: 0;
                display: flex;
                align-items: center;
                gap: 0.55rem;
                color: var(--text, #f1f5f9);
            }
            [data-theme="light"] .qc-cnr-title {
                color: #0f172a;
            }
            .qc-cnr-subtitle {
                font-size: 0.86rem;
                color: var(--text-muted, #94a3b8);
                margin-top: 0.25rem;
            }
            [data-theme="light"] .qc-cnr-subtitle {
                color: #475569;
            }
            .qc-cnr-form-row {
                display: flex;
                gap: 0.85rem;
                flex-wrap: wrap;
                align-items: stretch;
            }
            .qc-cnr-input-wrap {
                position: relative;
                flex: 1 1 320px;
                display: flex;
                align-items: center;
            }
            .qc-cnr-input {
                width: 100%;
                padding: 0.9rem 4.2rem 0.9rem 1.15rem;
                border-radius: 12px;
                border: 1.5px solid var(--border, rgba(255, 255, 255, 0.14));
                background: rgba(15, 23, 42, 0.55);
                color: #f8fafc;
                font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
                font-size: 1.05rem;
                font-weight: 600;
                letter-spacing: 0.08em;
                text-transform: uppercase;
                transition: border-color 0.2s, box-shadow 0.2s;
            }
            .qc-cnr-input:focus {
                outline: none;
                border-color: var(--primary, #2563eb);
                box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.22);
            }
            [data-theme="light"] .qc-cnr-input {
                background: #f8fafc !important;
                border-color: #cbd5e1 !important;
                color: #0f172a !important;
            }
            [data-theme="light"] .qc-cnr-input:focus {
                border-color: #1e40af !important;
                background: #ffffff !important;
            }
            .qc-cnr-char-count {
                position: absolute;
                right: 0.9rem;
                font-size: 0.76rem;
                font-weight: 700;
                color: var(--text-muted, #94a3b8);
                pointer-events: none;
            }
            .qc-cnr-char-count.valid {
                color: #10b981;
            }
            .qc-cnr-btn {
                display: inline-flex;
                align-items: center;
                justify-content: center;
                gap: 0.5rem;
                padding: 0 1.65rem;
                min-height: 48px;
                border-radius: 12px;
                border: none;
                background: linear-gradient(135deg, #2563eb, #1d4ed8);
                color: #ffffff;
                font-size: 0.95rem;
                font-weight: 700;
                cursor: pointer;
                transition: transform 0.15s ease, box-shadow 0.15s ease, opacity 0.15s ease;
                white-space: nowrap;
            }
            .qc-cnr-btn:hover:not(:disabled) {
                transform: translateY(-1px);
                box-shadow: 0 8px 20px rgba(37, 99, 235, 0.35);
            }
            .qc-cnr-btn:disabled {
                opacity: 0.65;
                cursor: not-allowed;
                transform: none;
            }
            .qc-cnr-options-row {
                display: flex;
                align-items: center;
                justify-content: space-between;
                flex-wrap: wrap;
                gap: 0.75rem;
                margin-top: 0.9rem;
            }
            .qc-cnr-checkbox-label {
                display: inline-flex;
                align-items: center;
                gap: 0.5rem;
                font-size: 0.86rem;
                font-weight: 500;
                color: var(--text-muted, #cbd5e1);
                cursor: pointer;
                user-select: none;
            }
            [data-theme="light"] .qc-cnr-checkbox-label {
                color: #334155;
            }
            .qc-cnr-checkbox-label input[type="checkbox"] {
                width: 16px;
                height: 16px;
                accent-color: #2563eb;
                cursor: pointer;
                padding: 0;
            }
            .qc-cnr-hint {
                font-size: 0.78rem;
                color: var(--text-muted, #94a3b8);
            }
            .qc-cnr-error {
                margin-top: 0.85rem;
                padding: 0.85rem 1rem;
                border-radius: 10px;
                background: rgba(239, 68, 68, 0.14);
                border: 1px solid rgba(239, 68, 68, 0.4);
                color: #fca5a5;
                font-size: 0.88rem;
                font-weight: 500;
            }
            [data-theme="light"] .qc-cnr-error {
                background: #fef2f2;
                border-color: #fecaca;
                color: #b91c1c;
            }
            .qc-cnr-loading {
                display: flex;
                flex-direction: column;
                align-items: center;
                justify-content: center;
                gap: 0.85rem;
                padding: 2.5rem 1.5rem;
                text-align: center;
            }
            .qc-cnr-spinner {
                width: 38px;
                height: 38px;
                border-radius: 50%;
                border: 3.5px solid rgba(37, 99, 235, 0.22);
                border-top-color: #2563eb;
                animation: qcCnrSpin 0.85s linear infinite;
            }
            @keyframes qcCnrSpin {
                to { transform: rotate(360deg); }
            }
            .qc-cnr-badge {
                display: inline-flex;
                align-items: center;
                gap: 0.35rem;
                padding: 0.28rem 0.75rem;
                border-radius: 999px;
                font-size: 0.74rem;
                font-weight: 700;
                letter-spacing: 0.03em;
                text-transform: uppercase;
            }
            .qc-cnr-badge.live {
                background: rgba(16, 185, 129, 0.18);
                color: #34d399;
                border: 1px solid rgba(16, 185, 129, 0.4);
            }
            [data-theme="light"] .qc-cnr-badge.live {
                background: #ecfdf5;
                color: #047857;
                border-color: #6ee7b7;
            }
            .qc-cnr-badge.cached {
                background: rgba(59, 130, 246, 0.18);
                color: #93c5fd;
                border: 1px solid rgba(59, 130, 246, 0.4);
            }
            [data-theme="light"] .qc-cnr-badge.cached {
                background: #eff6ff;
                color: #1d4ed8;
                border-color: #93c5fd;
            }
            .qc-cnr-badge.neutral {
                background: rgba(148, 163, 184, 0.16);
                color: #cbd5e1;
                border: 1px solid rgba(148, 163, 184, 0.32);
            }
            [data-theme="light"] .qc-cnr-badge.neutral {
                background: #f1f5f9;
                color: #334155;
                border-color: #cbd5e1;
            }
            .qc-cnr-section-title {
                font-size: 0.96rem;
                font-weight: 700;
                margin: 0 0 1rem 0;
                padding-bottom: 0.55rem;
                border-bottom: 1px solid var(--border, rgba(255, 255, 255, 0.1));
                display: flex;
                align-items: center;
                justify-content: space-between;
                gap: 0.5rem;
                color: var(--text, #f1f5f9);
            }
            [data-theme="light"] .qc-cnr-section-title {
                color: #0f172a;
                border-bottom-color: #e2e8f0;
            }
            .qc-cnr-kv-grid {
                display: grid;
                grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
                gap: 0.85rem 1.25rem;
            }
            .qc-cnr-kv-item {
                background: rgba(15, 23, 42, 0.42);
                border: 1px solid rgba(255, 255, 255, 0.07);
                border-radius: 10px;
                padding: 0.7rem 0.9rem;
            }
            [data-theme="light"] .qc-cnr-kv-item {
                background: #f8fafc;
                border-color: #e2e8f0;
            }
            .qc-cnr-kv-label {
                font-size: 0.72rem;
                font-weight: 700;
                text-transform: uppercase;
                letter-spacing: 0.05em;
                color: var(--text-muted, #94a3b8);
                margin-bottom: 0.25rem;
            }
            [data-theme="light"] .qc-cnr-kv-label {
                color: #64748b;
            }
            .qc-cnr-kv-value {
                font-size: 0.92rem;
                font-weight: 600;
                color: var(--text, #f8fafc);
                word-break: break-word;
            }
            [data-theme="light"] .qc-cnr-kv-value {
                color: #0f172a;
            }
            .qc-cnr-doc-list {
                display: flex;
                flex-direction: column;
                gap: 0.75rem;
            }
            .qc-cnr-doc-item {
                display: flex;
                align-items: center;
                justify-content: space-between;
                flex-wrap: wrap;
                gap: 0.85rem;
                padding: 0.9rem 1.05rem;
                border-radius: 12px;
                background: rgba(15, 23, 42, 0.45);
                border: 1px solid rgba(255, 255, 255, 0.08);
            }
            [data-theme="light"] .qc-cnr-doc-item {
                background: #f8fafc;
                border-color: #e2e8f0;
            }
            .qc-cnr-doc-meta {
                display: flex;
                flex-direction: column;
                gap: 0.28rem;
                flex: 1 1 280px;
            }
            .qc-cnr-doc-title {
                font-size: 0.95rem;
                font-weight: 700;
                color: var(--text, #f8fafc);
            }
            [data-theme="light"] .qc-cnr-doc-title {
                color: #0f172a;
            }
            .qc-cnr-doc-sub {
                font-size: 0.8rem;
                color: var(--text-muted, #94a3b8);
                display: flex;
                flex-wrap: wrap;
                gap: 0.5rem 1rem;
            }
            [data-theme="light"] .qc-cnr-doc-sub {
                color: #475569;
            }
            .qc-cnr-doc-actions {
                display: flex;
                align-items: center;
                gap: 0.55rem;
                flex-wrap: wrap;
            }
            .qc-cnr-action-link,
            .qc-cnr-action-btn {
                display: inline-flex;
                align-items: center;
                gap: 0.4rem;
                padding: 0.48rem 0.9rem;
                border-radius: 9px;
                font-size: 0.82rem;
                font-weight: 700;
                text-decoration: none;
                cursor: pointer;
                transition: all 0.15s ease;
                min-height: 34px;
            }
            .qc-cnr-action-link.preview {
                background: rgba(59, 130, 246, 0.18);
                color: #93c5fd;
                border: 1px solid rgba(59, 130, 246, 0.4);
            }
            .qc-cnr-action-link.preview:hover {
                background: rgba(59, 130, 246, 0.28);
            }
            [data-theme="light"] .qc-cnr-action-link.preview {
                background: #eff6ff;
                color: #1d4ed8;
                border-color: #93c5fd;
            }
            [data-theme="light"] .qc-cnr-action-link.preview:hover {
                background: #dbeafe;
            }
            .qc-cnr-action-btn.download {
                background: rgba(16, 185, 129, 0.18);
                color: #34d399;
                border: 1px solid rgba(16, 185, 129, 0.4);
            }
            .qc-cnr-action-btn.download:hover {
                background: rgba(16, 185, 129, 0.28);
                transform: none;
            }
            [data-theme="light"] .qc-cnr-action-btn.download {
                background: #ecfdf5;
                color: #047857;
                border-color: #6ee7b7;
            }
            [data-theme="light"] .qc-cnr-action-btn.download:hover {
                background: #d1fae5;
            }
            .qc-cnr-two-col {
                display: grid;
                grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
                gap: 1rem;
            }
            .qc-cnr-party-box {
                background: rgba(15, 23, 42, 0.42);
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 12px;
                padding: 0.95rem 1.05rem;
            }
            [data-theme="light"] .qc-cnr-party-box {
                background: #f8fafc;
                border-color: #e2e8f0;
            }
            .qc-cnr-party-box h4 {
                font-size: 0.8rem;
                font-weight: 800;
                text-transform: uppercase;
                letter-spacing: 0.05em;
                color: #60a5fa;
                margin: 0 0 0.6rem 0;
            }
            [data-theme="light"] .qc-cnr-party-box h4 {
                color: #1e40af;
            }
            .qc-cnr-party-list {
                list-style: none;
                margin: 0;
                padding: 0;
                display: flex;
                flex-direction: column;
                gap: 0.42rem;
                font-size: 0.88rem;
                line-height: 1.45;
            }
            .qc-cnr-party-list li {
                padding: 0.35rem 0.5rem;
                border-radius: 6px;
                background: rgba(255, 255, 255, 0.03);
            }
            [data-theme="light"] .qc-cnr-party-list li {
                background: #ffffff;
                border: 1px solid #e2e8f0;
                color: #0f172a;
            }
            .qc-cnr-table-wrap {
                overflow-x: auto;
                border-radius: 10px;
                border: 1px solid var(--border, rgba(255, 255, 255, 0.1));
            }
            [data-theme="light"] .qc-cnr-table-wrap {
                border-color: #e2e8f0;
            }
            .qc-cnr-table {
                width: 100%;
                border-collapse: collapse;
                font-size: 0.86rem;
            }
            .qc-cnr-table th {
                text-align: left;
                padding: 0.68rem 0.85rem;
                background: rgba(37, 99, 235, 0.16);
                color: #bfdbfe;
                font-size: 0.76rem;
                font-weight: 700;
                text-transform: uppercase;
                letter-spacing: 0.04em;
                border-bottom: 1px solid rgba(255, 255, 255, 0.1);
            }
            [data-theme="light"] .qc-cnr-table th {
                background: #eff6ff;
                color: #1e3a8a;
                border-bottom-color: #bfdbfe;
            }
            .qc-cnr-table td {
                padding: 0.65rem 0.85rem;
                border-bottom: 1px solid rgba(255, 255, 255, 0.07);
                color: var(--text, #e2e8f0);
                vertical-align: top;
                line-height: 1.45;
            }
            [data-theme="light"] .qc-cnr-table td {
                background: #ffffff;
                color: #0f172a;
                border-bottom-color: #e2e8f0;
            }
            .qc-cnr-table tr:last-child td {
                border-bottom: none;
            }
            .qc-cnr-empty {
                font-size: 0.88rem;
                color: var(--text-muted, #94a3b8);
                padding: 0.5rem 0;
            }
        `;
        document.head.appendChild(style);
    }

    function renderShell(container) {
        container.innerHTML = `
            <div class="qc-cnr-wrap">
                <div class="qc-cnr-card">
                    <div class="qc-cnr-header-row">
                        <div>
                            <h2 class="qc-cnr-title">
                                <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                                    stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                                    <circle cx="11" cy="11" r="8"></circle>
                                    <line x1="21" y1="21" x2="16.65" y2="16.65"></line>
                                </svg>
                                eCourts CNR Number Search
                            </h2>
                            <div class="qc-cnr-subtitle">
                                Enter a 16-character alphanumeric Indian eCourts CNR number to fetch complete case details, history, parties, and downloadable order/judgement PDFs.
                            </div>
                        </div>
                    </div>

                    <div class="qc-cnr-form-row">
                        <div class="qc-cnr-input-wrap">
                            <input
                                type="text"
                                id="qcCnrInput"
                                class="qc-cnr-input"
                                maxlength="16"
                                autocomplete="off"
                                spellcheck="false"
                                placeholder="e.g. TNCH010012342023"
                                aria-label="16-character CNR Number"
                            />
                            <span id="qcCnrCharCount" class="qc-cnr-char-count">0/16</span>
                        </div>
                        <button type="button" id="qcCnrSearchBtn" class="qc-cnr-btn">
                            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                                stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round">
                                <circle cx="11" cy="11" r="8"></circle>
                                <line x1="21" y1="21" x2="16.65" y2="16.65"></line>
                            </svg>
                            <span>Search CNR</span>
                        </button>
                    </div>

                    <div class="qc-cnr-options-row">
                        <label class="qc-cnr-checkbox-label">
                            <input type="checkbox" id="qcCnrRefreshCheckbox" />
                            <span>Force fresh eCourts lookup</span>
                        </label>
                        <span class="qc-cnr-hint">Cached results load instantly; live eCourts scrapes typically take 10–30 seconds.</span>
                    </div>

                    <div id="qcCnrErrorBox" class="qc-cnr-error" style="display: none;"></div>
                </div>

                <div id="qcCnrResultsArea"></div>
            </div>
        `;

        const inputEl = document.getElementById('qcCnrInput');
        const countEl = document.getElementById('qcCnrCharCount');
        const btnEl = document.getElementById('qcCnrSearchBtn');

        inputEl.addEventListener('input', function () {
            const cleaned = this.value.replace(/[^a-zA-Z0-9]/g, '').toUpperCase().slice(0, 16);
            if (this.value !== cleaned) this.value = cleaned;
            countEl.textContent = `${cleaned.length}/16`;
            countEl.classList.toggle('valid', cleaned.length === 16);
            hideError();
        });

        inputEl.addEventListener('keydown', function (e) {
            if (e.key === 'Enter') {
                e.preventDefault();
                performCnrLookup();
            }
        });

        btnEl.addEventListener('click', performCnrLookup);
    }

    function showError(msg) {
        const box = document.getElementById('qcCnrErrorBox');
        if (!box) return;
        box.textContent = msg;
        box.style.display = 'block';
    }

    function hideError() {
        const box = document.getElementById('qcCnrErrorBox');
        if (!box) return;
        box.style.display = 'none';
        box.textContent = '';
    }

    function setLoadingState(loading, cnr, isRefresh) {
        _isLoading = loading;
        const btn = document.getElementById('qcCnrSearchBtn');
        const input = document.getElementById('qcCnrInput');
        const resultsArea = document.getElementById('qcCnrResultsArea');
        if (btn) {
            btn.disabled = loading;
            btn.innerHTML = loading
                ? '<span>Searching…</span>'
                : `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line></svg><span>Search CNR</span>`;
        }
        if (input) input.disabled = loading;

        if (loading && resultsArea) {
            const note = isRefresh
                ? 'Force fresh lookup enabled — scraping live eCourts portal (typically 10–30 seconds)…'
                : 'Checking cache and fetching case details from eCourts (instant on cache hit, 10–30s on live scrape)…';
            resultsArea.innerHTML = `
                <div class="qc-cnr-card qc-cnr-loading">
                    <div class="qc-cnr-spinner"></div>
                    <div style="font-weight: 700; font-size: 1rem;">Looking up CNR ${escapeHtml(cnr)}</div>
                    <div class="qc-cnr-subtitle">${escapeHtml(note)}</div>
                </div>
            `;
        }
    }

    async function downloadDocument(downloadUrl, filename, btnEl) {
        if (!downloadUrl) return;
        const originalHtml = btnEl ? btnEl.innerHTML : '';
        if (btnEl) {
            btnEl.disabled = true;
            btnEl.textContent = 'Downloading…';
        }
        try {
            const res = await fetch(downloadUrl, {
                method: 'GET',
                credentials: 'same-origin',
                headers: getAuthHeaders(),
            });
            if (!res.ok) {
                let errMsg = `Download failed (HTTP ${res.status})`;
                try {
                    const j = await res.json();
                    if (j && j.detail) errMsg = j.detail;
                } catch (_) {}
                throw new Error(errMsg);
            }
            const blob = await res.blob();
            const blobUrl = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = blobUrl;
            a.download = filename || 'document.pdf';
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(() => URL.revokeObjectURL(blobUrl), 5000);
        } catch (err) {
            showError(err.message || 'Failed to download PDF document.');
        } finally {
            if (btnEl) {
                btnEl.disabled = false;
                btnEl.innerHTML = originalHtml;
            }
        }
    }

    function renderKv(label, value) {
        const display = (value !== null && value !== undefined && String(value).trim() !== '') ? String(value).trim() : '—';
        return `
            <div class="qc-cnr-kv-item">
                <div class="qc-cnr-kv-label">${escapeHtml(label)}</div>
                <div class="qc-cnr-kv-value">${escapeHtml(display)}</div>
            </div>
        `;
    }

    function renderResults(data) {
        const resultsArea = document.getElementById('qcCnrResultsArea');
        if (!resultsArea) return;

        const cd = data.case_details || {};
        const docs = Array.isArray(data.documents) ? data.documents : [];
        const extractedParties = Array.isArray(data.parties_extracted) ? data.parties_extracted : [];
        const petitioners = Array.isArray(cd.petitioners) ? cd.petitioners.filter(Boolean) : [];
        const respondents = Array.isArray(cd.respondents) ? cd.respondents.filter(Boolean) : [];
        const acts = Array.isArray(cd.acts) ? cd.acts.filter(Boolean) : [];
        const firDetails = (cd.fir_details && typeof cd.fir_details === 'object') ? cd.fir_details : {};
        const firEntries = Object.entries(firDetails).filter(([, v]) => v !== null && v !== undefined && String(v).trim() !== '');
        const history = Array.isArray(cd.case_history) ? cd.case_history : [];

        const isCached = Boolean(data.cached);
        const sourceBadge = isCached
            ? '<span class="qc-cnr-badge cached">● Cached</span>'
            : '<span class="qc-cnr-badge live">● Live eCourts</span>';
        const updatedText = data.last_updated
            ? `<span class="qc-cnr-hint">Updated: ${escapeHtml(data.last_updated)} UTC</span>`
            : '';

        const filingCombined = [cd.filing_number, cd.filing_date ? `(${cd.filing_date})` : ''].filter(Boolean).join(' ');
        const regCombined = [cd.registration_number, cd.registration_date ? `(${cd.registration_date})` : ''].filter(Boolean).join(' ');
        const efilingCombined = [cd.efiling_number, cd.efiling_date ? `(${cd.efiling_date})` : ''].filter(Boolean).join(' ');

        let html = '';

        // 1. Case Details & Status
        html += `
            <div class="qc-cnr-card">
                <div class="qc-cnr-section-title">
                    <span>1. Case Details &amp; Status</span>
                    <div style="display:flex;align-items:center;gap:0.6rem;flex-wrap:wrap;">
                        ${updatedText}
                        ${sourceBadge}
                    </div>
                </div>
                <div class="qc-cnr-kv-grid">
                    ${renderKv('CNR Number', cd.cnr_number || data.cnr)}
                    ${renderKv('Court Name', cd.court_name)}
                    ${renderKv('Case Type', cd.case_type)}
                    ${renderKv('Case Status', cd.case_status)}
                    ${renderKv('Case Stage', cd.case_stage)}
                    ${renderKv('Court Number & Judge', cd.court_and_judge)}
                    ${renderKv('Filing Number & Date', filingCombined)}
                    ${renderKv('Registration Number & Date', regCombined)}
                    ${renderKv('e-Filing Number & Date', efilingCombined)}
                    ${renderKv('First Hearing Date', cd.first_hearing_date)}
                    ${renderKv('Next Hearing Date', cd.next_hearing_date)}
                    ${renderKv('Decision Date', cd.decision_date)}
                    ${renderKv('Nature of Disposal', cd.nature_of_disposal)}
                </div>
            </div>
        `;

        // 2. Orders & Judgements (Documents)
        let docsBody = '';
        if (docs.length === 0) {
            docsBody = '<div class="qc-cnr-empty">No orders or judgements PDFs were found for this case.</div>';
        } else {
            docsBody = `<div class="qc-cnr-doc-list">` + docs.map((doc, idx) => {
                const title = doc.title || doc.filename || `Document ${idx + 1}`;
                const docType = doc.doc_type || 'Order / Judgement';
                const orderNo = doc.order_number ? `Order #${doc.order_number}` : '';
                const orderDate = doc.order_date ? `Date: ${doc.order_date}` : '';
                const sizeStr = `Size: ${formatFileSize(doc.file_size)}`;
                const available = doc.available !== false && (doc.preview_url || doc.download_url);

                const actionsHtml = available
                    ? `
                        ${doc.preview_url ? `
                            <a href="${escapeHtml(doc.preview_url)}" target="_blank" rel="noopener noreferrer" class="qc-cnr-action-link preview">
                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"></path><circle cx="12" cy="12" r="3"></circle></svg>
                                Preview PDF
                            </a>` : ''}
                        ${doc.download_url ? `
                            <button type="button" class="qc-cnr-action-btn download" data-download-url="${escapeHtml(doc.download_url)}" data-filename="${escapeHtml(doc.filename || 'document.pdf')}">
                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg>
                                Download PDF
                            </button>` : ''}
                      `
                    : '<span class="qc-cnr-badge neutral">File unavailable</span>';

                return `
                    <div class="qc-cnr-doc-item">
                        <div class="qc-cnr-doc-meta">
                            <div class="qc-cnr-doc-title">${escapeHtml(title)}</div>
                            <div class="qc-cnr-doc-sub">
                                <span class="qc-cnr-badge neutral">${escapeHtml(docType)}</span>
                                ${orderNo ? `<span>${escapeHtml(orderNo)}</span>` : ''}
                                ${orderDate ? `<span>${escapeHtml(orderDate)}</span>` : ''}
                                <span>${escapeHtml(sizeStr)}</span>
                            </div>
                        </div>
                        <div class="qc-cnr-doc-actions">${actionsHtml}</div>
                    </div>
                `;
            }).join('') + `</div>`;
        }

        html += `
            <div class="qc-cnr-card">
                <div class="qc-cnr-section-title">
                    <span>2. Orders &amp; Judgements (Documents)</span>
                    <span class="qc-cnr-badge neutral">${docs.length} ${docs.length === 1 ? 'Document' : 'Documents'}</span>
                </div>
                ${docsBody}
            </div>
        `;

        // 3. Petitioners & Respondents
        const petHtml = petitioners.length
            ? `<ul class="qc-cnr-party-list">${petitioners.map(p => `<li>${escapeHtml(p)}</li>`).join('')}</ul>`
            : '<div class="qc-cnr-empty">No petitioners listed.</div>';
        const respHtml = respondents.length
            ? `<ul class="qc-cnr-party-list">${respondents.map(r => `<li>${escapeHtml(r)}</li>`).join('')}</ul>`
            : '<div class="qc-cnr-empty">No respondents listed.</div>';

        html += `
            <div class="qc-cnr-card">
                <div class="qc-cnr-section-title">
                    <span>3. Petitioners &amp; Respondents</span>
                </div>
                <div class="qc-cnr-two-col">
                    <div class="qc-cnr-party-box">
                        <h4>Petitioners (${petitioners.length})</h4>
                        ${petHtml}
                    </div>
                    <div class="qc-cnr-party-box">
                        <h4>Respondents (${respondents.length})</h4>
                        ${respHtml}
                    </div>
                </div>
            </div>
        `;

        // 4. Extracted Party Details from PDFs (if present)
        if (extractedParties.length > 0) {
            html += `
                <div class="qc-cnr-card">
                    <div class="qc-cnr-section-title">
                        <span>4. Extracted Party Details from PDFs</span>
                        <span class="qc-cnr-badge neutral">${extractedParties.length} Extracted</span>
                    </div>
                    <div class="qc-cnr-table-wrap">
                        <table class="qc-cnr-table">
                            <thead>
                                <tr>
                                    <th>Role</th>
                                    <th>Name</th>
                                    <th>Age</th>
                                    <th>Address</th>
                                </tr>
                            </thead>
                            <tbody>
                                ${extractedParties.map(p => `
                                    <tr>
                                        <td><span class="qc-cnr-badge neutral">${escapeHtml(p.party_type || 'Unknown')}</span></td>
                                        <td style="font-weight: 600;">${escapeHtml(p.name || '—')}</td>
                                        <td>${p.age !== null && p.age !== undefined && p.age !== '' ? escapeHtml(p.age) : '—'}</td>
                                        <td>${escapeHtml(p.address || '—')}</td>
                                    </tr>
                                `).join('')}
                            </tbody>
                        </table>
                    </div>
                </div>
            `;
        }

        // 5. Acts & Sections and FIR Details (if present)
        if (acts.length > 0 || firEntries.length > 0) {
            html += `
                <div class="qc-cnr-card">
                    <div class="qc-cnr-section-title">
                        <span>Acts &amp; Sections / FIR Details</span>
                    </div>
                    <div class="qc-cnr-two-col">
                        ${acts.length > 0 ? `
                            <div class="qc-cnr-party-box">
                                <h4>Acts &amp; Sections</h4>
                                <ul class="qc-cnr-party-list">
                                    ${acts.map(a => `<li>${escapeHtml(a.replace(/\t+/g, ' — '))}</li>`).join('')}
                                </ul>
                            </div>
                        ` : ''}
                        ${firEntries.length > 0 ? `
                            <div class="qc-cnr-party-box">
                                <h4>FIR Details</h4>
                                <div class="qc-cnr-kv-grid">
                                    ${firEntries.map(([k, v]) => renderKv(k, v)).join('')}
                                </div>
                            </div>
                        ` : ''}
                    </div>
                </div>
            `;
        }

        // 6. Case History table (if present)
        if (history.length > 0) {
            html += `
                <div class="qc-cnr-card">
                    <div class="qc-cnr-section-title">
                        <span>Case History</span>
                        <span class="qc-cnr-badge neutral">${history.length} ${history.length === 1 ? 'Entry' : 'Entries'}</span>
                    </div>
                    <div class="qc-cnr-table-wrap">
                        <table class="qc-cnr-table">
                            <thead>
                                <tr>
                                    <th>Judge</th>
                                    <th>Business on Date</th>
                                    <th>Hearing Date</th>
                                    <th>Purpose of Hearing</th>
                                </tr>
                            </thead>
                            <tbody>
                                ${history.map(row => `
                                    <tr>
                                        <td>${escapeHtml(row.judge || '—')}</td>
                                        <td>${escapeHtml(row.business_on_date || '—')}</td>
                                        <td>${escapeHtml(row.hearing_date || '—')}</td>
                                        <td>${escapeHtml(row.purpose_of_hearing || '—')}</td>
                                    </tr>
                                `).join('')}
                            </tbody>
                        </table>
                    </div>
                </div>
            `;
        }

        resultsArea.innerHTML = `<div class="qc-cnr-wrap">${html}</div>`;

        // Bind Download PDF buttons
        resultsArea.querySelectorAll('.qc-cnr-action-btn.download').forEach((btn) => {
            btn.addEventListener('click', function () {
                const url = this.getAttribute('data-download-url');
                const filename = this.getAttribute('data-filename');
                downloadDocument(url, filename, this);
            });
        });
    }

    async function performCnrLookup() {
        if (_isLoading) return;
        const inputEl = document.getElementById('qcCnrInput');
        const refreshEl = document.getElementById('qcCnrRefreshCheckbox');
        if (!inputEl) return;

        const cnr = inputEl.value.replace(/\s+/g, '').toUpperCase();
        inputEl.value = cnr;

        if (!/^[A-Z0-9]{16}$/.test(cnr)) {
            showError('Please enter a valid 16-character alphanumeric CNR number (e.g. TNCH010012342023).');
            inputEl.focus();
            return;
        }

        hideError();
        const refresh = Boolean(refreshEl && refreshEl.checked);
        setLoadingState(true, cnr, refresh);

        try {
            const url = `/api/qc/cnr-lookup/${encodeURIComponent(cnr)}?refresh=${refresh ? 'true' : 'false'}`;
            const res = await fetch(url, {
                method: 'GET',
                credentials: 'same-origin',
                headers: getAuthHeaders(),
            });

            let payload = null;
            try {
                payload = await res.json();
            } catch (_) {
                payload = null;
            }

            if (!res.ok) {
                const detail = (payload && payload.detail) ? payload.detail : `Lookup failed (HTTP ${res.status}).`;
                const resultsArea = document.getElementById('qcCnrResultsArea');
                if (resultsArea) resultsArea.innerHTML = '';
                showError(detail);
                return;
            }

            renderResults(payload || {});
        } catch (err) {
            const resultsArea = document.getElementById('qcCnrResultsArea');
            if (resultsArea) resultsArea.innerHTML = '';
            showError(err && err.message ? `Network error: ${err.message}` : 'Failed to connect to CNR lookup service.');
        } finally {
            setLoadingState(false, cnr, refresh);
        }
    }

    function applyQcCnrOnlyMode(isQcInternal) {
        const panelSearch = document.getElementById('panel-search');
        const qcPanel = document.getElementById('qcCnrOnlyPanel');
        const menuSearch = document.getElementById('menu-search');

        if (!panelSearch || !qcPanel) return;

        if (isQcInternal) {
            injectStyles();

            // Hide all existing search UI elements inside #panel-search
            Array.from(panelSearch.children).forEach((child) => {
                if (child.id !== 'qcCnrOnlyPanel') {
                    child.style.display = 'none';
                }
            });

            // Mount & show the CNR-only panel
            if (!_isMounted) {
                renderShell(qcPanel);
                _isMounted = true;
            }
            qcPanel.style.display = 'block';

            // Update sidebar tab label for #menu-search to "CNR Search"
            if (menuSearch) {
                menuSearch.setAttribute('data-tooltip', 'CNR Search');
                const menuText = menuSearch.querySelector('.menu-text');
                if (menuText) menuText.textContent = 'CNR Search';
            }
        } else {
            // Non-QC roles: keep #qcCnrOnlyPanel hidden and leave existing Interactive Search untouched
            qcPanel.style.display = 'none';
        }
    }

    window.applyQcCnrOnlyMode = applyQcCnrOnlyMode;
})();

