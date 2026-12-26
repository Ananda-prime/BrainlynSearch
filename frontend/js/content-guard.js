/**
 * Watch Dog AI — Content Protection & Anti-Exfiltration Shield
 * Prevents unpaid/unbilled screen-scraping proxies on search results:
 *   1. Blocks text selection, copy, cut, drag, and right-click on results
 *   2. Blocks browser Print / Save-as-PDF (@media print + Ctrl+P)
 *   3. Blocks DevTools & Save-Page shortcuts (Ctrl+S, Ctrl+U, F12, Ctrl+Shift+I/J/C)
 *   4. Instant Privacy Curtain on PrintScreen / Win+Shift+S / Snipping Tool (window blur)
 *   5. Repeating Diagonal Forensic Watermark (User Email + Timestamp) over result views
 */
(function () {
    const PROTECTED_SELECTORS = '#resultsList, #batchResultsContainer, #caseReportModal, .card, .card-locked';

    function isEditableTarget(el) {
        if (!el) return false;
        const tag = (el.tagName || '').toUpperCase();
        return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable;
    }

    function getUserIdentity() {
        try {
            const nameEl = document.getElementById('topUserName');
            if (nameEl && nameEl.textContent && nameEl.textContent.trim() !== 'Loading...') {
                return nameEl.textContent.trim();
            }
            const token = localStorage.getItem('access_token') || sessionStorage.getItem('access_token') || '';
            if (token && token.split('.').length === 3) {
                const payload = JSON.parse(atob(token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')));
                if (payload.sub) return payload.sub;
            }
        } catch (e) {}
        return 'WATCH DOG AI USER';
    }

    function injectGuardStyles() {
        const style = document.createElement('style');
        style.id = 'wdai-content-guard-css';
        style.textContent = `
            /* Disable text selection & dragging across the entire protected page (except form inputs) */
            body, body *:not(input):not(textarea):not(select) {
                -webkit-user-select: none !important;
                -moz-user-select: none !important;
                -ms-user-select: none !important;
                user-select: none !important;
                -webkit-touch-callout: none !important;
            }
            input, textarea, select {
                -webkit-user-select: text !important;
                -moz-user-select: text !important;
                user-select: text !important;
            }

            /* Instant 100% Opaque Privacy Curtain on Win+PrtSc / Win+Shift+S / Snipping Tool / blur */
            body.wdai-privacy-curtain > *:not(#wdai-curtain-banner):not(#wdai-guard-toast):not(#wdai-print-blocked-msg) {
                visibility: hidden !important;
                opacity: 0 !important;
                transition: none !important;
            }

            #wdai-curtain-banner {
                display: none;
                position: fixed;
                inset: 0;
                z-index: 99999;
                background: #0f172a;
                align-items: center;
                justify-content: center;
                flex-direction: column;
                color: #ffffff;
                font-family: 'Outfit', 'Inter', sans-serif;
                text-align: center;
                padding: 24px;
            }
            body.wdai-privacy-curtain #wdai-curtain-banner {
                display: flex !important;
            }

            /* Dynamic diagonal forensic watermark over results */
            #resultsList {
                position: relative;
            }
            #wdai-forensic-watermark {
                pointer-events: none;
                position: fixed;
                inset: 0;
                z-index: 40;
                opacity: 0.055;
                background-repeat: repeat;
                display: none;
            }
            body.wdai-has-results #wdai-forensic-watermark {
                display: block;
            }

            /* Toast warning */
            #wdai-guard-toast {
                position: fixed;
                bottom: 24px;
                right: 24px;
                z-index: 100000;
                background: #1e3a8a;
                color: #ffffff;
                border: 1px solid rgba(191, 219, 254, 0.4);
                padding: 12px 18px;
                border-radius: 12px;
                font-size: 0.84rem;
                font-weight: 600;
                box-shadow: 0 12px 28px rgba(15, 23, 42, 0.35);
                opacity: 0;
                transform: translateY(10px);
                pointer-events: none;
                transition: opacity 0.2s ease, transform 0.2s ease;
            }
            #wdai-guard-toast.show {
                opacity: 1;
                transform: translateY(0);
            }

            /* Block Chrome Print / Save-as-PDF of screen search results */
            #wdai-print-blocked-msg {
                display: none;
            }
            @media print {
                body * {
                    display: none !important;
                    visibility: hidden !important;
                }
                #wdai-print-blocked-msg {
                    display: block !important;
                    visibility: visible !important;
                    padding: 60px 40px !important;
                    text-align: center !important;
                    font-family: 'Inter', Arial, sans-serif !important;
                    color: #0f172a !important;
                    font-size: 16px !important;
                    border: 2px solid #1e3a8a !important;
                    border-radius: 12px !important;
                    margin: 40px !important;
                }
            }
        `;
        document.head.appendChild(style);
    }

    let _toastTimer = null;
    function showGuardToast(msg) {
        const t = document.getElementById('wdai-guard-toast');
        if (!t) return;
        t.textContent = msg;
        t.classList.add('show');
        clearTimeout(_toastTimer);
        _toastTimer = setTimeout(() => t.classList.remove('show'), 2800);
    }

    function updateForensicWatermark() {
        const wm = document.getElementById('wdai-forensic-watermark');
        if (!wm) return;
        const user = getUserIdentity().replace(/[<>&"']/g, '');
        const stamp = new Date().toISOString().slice(0, 16).replace('T', ' ') + ' UTC';
        const label = `WATCH DOG AI • ${user} • ${stamp}`;
        const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="380" height="190"><text x="190" y="95" fill="%231e3a8a" font-family="Arial,sans-serif" font-size="13" font-weight="700" text-anchor="middle" transform="rotate(-24 190 95)">${encodeURIComponent(label)}</text></svg>`;
        wm.style.backgroundImage = `url("data:image/svg+xml,${svg}")`;
    }

    function hasVisibleResults() {
        const rl = document.getElementById('resultsList');
        const br = document.getElementById('batchResultsContainer');
        const cm = document.getElementById('caseReportModal');
        const ppsModal = document.getElementById('results');
        const isReportPage = window.location.pathname === '/report' || window.location.pathname === '/dashboard';
        const hasCards = isReportPage
            || (rl && rl.children.length > 0 && rl.innerText.trim().length > 40)
            || (br && br.offsetParent !== null && br.innerText.trim().length > 40)
            || (cm && cm.style.display && cm.style.display !== 'none')
            || (ppsModal && !ppsModal.classList.contains('hidden') && ppsModal.style.display !== 'none');
        return Boolean(hasCards);
    }

    let _curtainLockUntil = 0;

    function engageCurtain(reason, minLockMs = 0) {
        const path = window.location.pathname;
        const isAppScreen = ['/app', '/report', '/dashboard', '/index.html', '/dashboard.html', '/user_dashboard.html'].includes(path);
        if (!isAppScreen && !hasVisibleResults()) return;
        if (minLockMs > 0) {
            _curtainLockUntil = Math.max(_curtainLockUntil, Date.now() + minLockMs);
        }
        document.body.classList.add('wdai-privacy-curtain');
        const sub = document.getElementById('wdai-curtain-sub');
        if (sub && reason) sub.textContent = reason;
    }

    function releaseCurtain(force = false) {
        if (!force && Date.now() < _curtainLockUntil) return;
        document.body.classList.remove('wdai-privacy-curtain');
    }

    document.addEventListener('DOMContentLoaded', async function () {
        // Respect .env CONTENT_GUARD_ENABLED flag; fail-closed in production if /api/public/client-config is blocked
        const isLocalHost = ['localhost', '127.0.0.1'].includes(window.location.hostname);
        try {
            const cfgRes = await fetch('/api/public/client-config', { cache: 'no-store' });
            if (cfgRes.ok) {
                const cfg = await cfgRes.json();
                if (cfg && cfg.content_guard_enabled === false) {
                    return; // Explicitly disabled in .env
                }
            } else if (isLocalHost) {
                return;
            }
        } catch (e) {
            if (isLocalHost) return; // On production domains, fail-closed so blocking client-config cannot bypass guard
        }

        injectGuardStyles();

        // 1. Privacy Curtain Overlay
        const curtain = document.createElement('div');
        curtain.id = 'wdai-curtain-banner';
        curtain.innerHTML = `
            <div style="max-width:440px;background:rgba(15,23,42,0.92);border:1px solid rgba(191,219,254,0.3);border-radius:16px;padding:28px 32px;box-shadow:0 20px 50px rgba(0,0,0,0.45);">
                <div style="font-size:2rem;margin-bottom:8px;">🔒</div>
                <div style="font-size:1.15rem;font-weight:800;letter-spacing:0.3px;margin-bottom:8px;">Protected Watch Dog AI Screen</div>
                <div id="wdai-curtain-sub" style="font-size:0.86rem;color:#cbd5e1;line-height:1.55;">Screen capture, copying, and browser PDF export are restricted. Click back inside this window to resume, or use <strong>Generate Report</strong> for a certified PDF.</div>
            </div>
        `;
        curtain.addEventListener('click', () => releaseCurtain(true));
        document.body.appendChild(curtain);

        // 2. Forensic Watermark Overlay
        const wm = document.createElement('div');
        wm.id = 'wdai-forensic-watermark';
        document.body.appendChild(wm);

        // 3. Guard Toast
        const toast = document.createElement('div');
        toast.id = 'wdai-guard-toast';
        document.body.appendChild(toast);

        // 4. Print-Blocked Replacement Notice
        const printMsg = document.createElement('div');
        printMsg.id = 'wdai-print-blocked-msg';
        printMsg.innerHTML = `
            <h2 style="color:#1e3a8a;margin:0 0 10px;">WATCH DOG AI — Direct Screen Printing Disabled</h2>
            <p style="margin:0;color:#334155;">Direct browser printing and Save-as-PDF are disabled to protect legal data integrity. Please purchase and click <strong>Generate Report</strong> to export an official certified PDF report.</p>
        `;
        document.body.appendChild(printMsg);

        // Refresh watermark periodically & toggle when results appear
        setInterval(() => {
            if (hasVisibleResults()) {
                document.body.classList.add('wdai-has-results');
                updateForensicWatermark();
            } else {
                document.body.classList.remove('wdai-has-results');
            }
        }, 1500);

        // Block Right-Click globally (except inside editable inputs)
        document.addEventListener('contextmenu', function (e) {
            if (!isEditableTarget(e.target)) {
                e.preventDefault();
                showGuardToast('🔒 Copying & right-click are disabled on Watch Dog AI. Use Generate Report for official export.');
            }
        });

        // Block Copy / Cut / Drag / SelectStart globally (except inside editable inputs)
        ['copy', 'cut', 'dragstart', 'selectstart'].forEach(evt => {
            document.addEventListener(evt, function (e) {
                if (!isEditableTarget(e.target)) {
                    e.preventDefault();
                    if (evt === 'copy' || evt === 'cut') {
                        showGuardToast('🔒 Copying screen content is disabled. Use Generate Report for official export.');
                    }
                }
            });
        });

        function isMetaOrWinKey(e) {
            const key = (e.key || '').toLowerCase();
            const code = (e.code || '').toLowerCase();
            return (
                key === 'meta' ||
                key === 'os' ||
                e.metaKey ||
                code === 'metaleft' ||
                code === 'metaright' ||
                e.keyCode === 91 ||
                e.keyCode === 92
            );
        }

        // Block Print / Save / View-Source / DevTools / PrintScreen / Win keys (capture phase on window)
        window.addEventListener('keydown', function (e) {
            const key = (e.key || '').toLowerCase();
            const ctrl = e.ctrlKey || e.metaKey;

            // Windows / Meta key (pre-emptively blanks screen BEFORE Win+PrtSc or Win+Shift+S triggers!)
            if (isMetaOrWinKey(e)) {
                e.preventDefault();
                engageCurtain('System capture shortcut detected. Screen content is hidden to prevent screenshots.', 1200);
                return;
            }

            // PrintScreen
            if (key === 'printscreen' || e.keyCode === 44) {
                e.preventDefault();
                engageCurtain('Screenshot attempt detected. Screen capture is disabled on Watch Dog AI.', 1500);
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    navigator.clipboard.writeText('Watch Dog AI — Protected Content (Screenshot Disabled)').catch(() => {});
                }
                showGuardToast('🔒 Screenshot blocked — Use Generate Report for official PDF export.');
                return;
            }

            // Edge/Firefox Web Capture (Ctrl+Shift+S) & macOS Screenshots (Cmd+Shift+3/4/5)
            if ((ctrl && e.shiftKey && (key === 's' || key === '3' || key === '4' || key === '5'))) {
                e.preventDefault();
                engageCurtain('Browser screenshot shortcut blocked. Use Generate Report for certified PDF export.', 1500);
                showGuardToast('🔒 Browser capture is disabled. Use Generate Report for certified PDF export.');
                return;
            }

            // Ctrl+P (Print / Save as PDF), Ctrl+S (Save HTML), Ctrl+U (View Source)
            if (ctrl && (key === 'p' || key === 's' || key === 'u')) {
                e.preventDefault();
                showGuardToast('🔒 Browser Print / Save-as-PDF is disabled. Click Generate Report to export a certified PDF.');
                return;
            }

            // Ctrl+C / Ctrl+A / Ctrl+X / Ctrl+Insert (Windows alternate Copy) outside editable inputs
            if (ctrl && (key === 'c' || key === 'a' || key === 'x' || key === 'insert') && !isEditableTarget(e.target)) {
                e.preventDefault();
                showGuardToast('🔒 Copying screen data is disabled. Generate a Certified Report instead.');
                return;
            }

            // DevTools shortcuts: F12, Ctrl+Shift+I / J / C
            if (key === 'f12' || (ctrl && e.shiftKey && (key === 'i' || key === 'j' || key === 'c'))) {
                e.preventDefault();
                showGuardToast('🔒 Developer inspection is restricted on protected verification screens.');
            }
        }, true);

        // Also catch PrintScreen & Win/Meta on keyup (Windows often fires keyup only after shortcut combos)
        window.addEventListener('keyup', function (e) {
            if (isMetaOrWinKey(e)) {
                engageCurtain('System capture shortcut detected. Screen content is hidden to prevent screenshots.');
                return;
            }
            if ((e.key || '').toLowerCase() === 'printscreen' || e.keyCode === 44) {
                engageCurtain('Screenshot attempt detected. Screen capture is disabled on Watch Dog AI previews.');
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    navigator.clipboard.writeText('Watch Dog AI — Protected Content (Screenshot Disabled)').catch(() => {});
                }
            }
        }, true);

        // Instant Privacy Curtain on window blur / OS focus loss / tab switch (blocks Win, Win+Shift+S & Snipping Tool reliably even after Ctrl+C!)
        window.addEventListener('blur', function () {
            engageCurtain('Window unfocused — protected records are hidden to prevent screen capture. Click back to continue.');
        });
        window.addEventListener('focus', releaseCurtain);
        document.addEventListener('visibilitychange', function () {
            if (document.hidden) {
                engageCurtain('Tab hidden — protected records masked.');
            } else {
                releaseCurtain();
            }
        });
        // Lightweight OS focus watchdog (catches Start Menu / Snipping Tool even if browser suppresses keydown/blur after Ctrl+C)
        let _lastHadFocus = document.hasFocus();
        setInterval(() => {
            const hasNow = document.hasFocus();
            if (!hasNow && _lastHadFocus) {
                engageCurtain('Window unfocused — protected records are hidden to prevent screen capture. Click back to continue.');
            } else if (hasNow && !_lastHadFocus) {
                releaseCurtain();
            }
            _lastHadFocus = hasNow;
        }, 250);

        // Extra defense for browser print dialog (except /dashboard where admin invoice Download PDF uses window.print)
        if (window.location.pathname !== '/dashboard') {
            window.print = function () {
                engageCurtain('Direct browser printing is disabled.', 1200);
                showGuardToast('🔒 Direct printing is disabled. Use Save PDF / Generate Report for certified export.');
            };
        }
        window.addEventListener('beforeprint', function () {
            if (window.location.pathname !== '/dashboard') {
                engageCurtain('Direct browser printing is disabled.');
            }
        });
        window.addEventListener('afterprint', () => releaseCurtain(false));
    });
})();

