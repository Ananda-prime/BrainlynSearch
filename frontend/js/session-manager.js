/**
 * Watch Dog AI — Enterprise Session & Idle Auto-Logout Manager
 * Standards: OWASP ASVS Level 2 / ISO 27001 / RBI (default: 15-minute idle timeout)
 *
 * Features:
 *   1. Unified logout clearing localStorage, sessionStorage, auth cookie, and redirecting to /
 *   2. Cross-tab activity & logout synchronization via localStorage events
 *   3. 15-minute (configurable via .env IDLE_TIMEOUT_MINUTES) inactivity timeout
 *   4. 60-second countdown warning modal with "Stay Signed In" button
 *   5. Wake-from-sleep detection (checks elapsed wall-clock time on visibilitychange/focus)
 */
(function () {
    const ACTIVITY_KEY = 'wdai_last_activity';
    const LOGOUT_SYNC_KEY = 'wdai_logout_broadcast';
    const WARNING_LEAD_MS = 60 * 1000; // Warn 60s before auto-logout

    function clearAllAuthState() {
        try {
            localStorage.removeItem('access_token');
            localStorage.removeItem('token');
            localStorage.removeItem('user_email');
            localStorage.removeItem(ACTIVITY_KEY);
            sessionStorage.removeItem('access_token');
            sessionStorage.removeItem('token');
            document.cookie = 'access_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax';
        } catch (e) {}
    }

    async function wdaiLogout(reason) {
        clearAllAuthState();
        try {
            await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin', keepalive: true });
        } catch (e) {
            try { navigator.sendBeacon('/api/auth/logout'); } catch (_) {}
        }
        try {
            localStorage.setItem(LOGOUT_SYNC_KEY, String(Date.now()));
        } catch (e) {}
        const dest = reason === 'expired' ? '/?session=expired' : '/';
        window.location.replace(dest);
    }

    // Expose globally so Logout buttons everywhere use the exact same secure teardown
    window.wdaiLogout = wdaiLogout;
    window.handleLogout = function () { wdaiLogout('manual'); };

    // Only enforce idle timer on authenticated pages
    const PROTECTED_PATHS = ['/app', '/report', '/dashboard', '/index.html', '/dashboard.html', '/user_dashboard.html'];
    const currentPath = window.location.pathname;
    if (!PROTECTED_PATHS.includes(currentPath)) {
        return;
    }

    function hasActiveSession() {
        // Protected pages (/app, /dashboard, /report) use HttpOnly session cookies which JS cannot read directly,
        // so any active protected page counts as an authenticated session unless already logging out.
        return !window._wdaiLoggingOut;
    }

    let timeoutMs = 15 * 60 * 1000; // Default standard: 15 minutes
    let lastActivity = Date.now();
    let lastThrottleWrite = 0;
    let warningVisible = false;

    function recordActivity(force) {
        const now = Date.now();
        if (!force && now - lastThrottleWrite < 5000) return;
        lastActivity = now;
        lastThrottleWrite = now;
        try {
            localStorage.setItem(ACTIVITY_KEY, String(now));
        } catch (e) {}
        if (warningVisible) hideWarningModal();
    }

    function getLatestActivity() {
        try {
            const stored = parseInt(localStorage.getItem(ACTIVITY_KEY) || '0', 10);
            if (stored > lastActivity) lastActivity = stored;
        } catch (e) {}
        return lastActivity;
    }

    function ensureWarningModal() {
        let modal = document.getElementById('wdai-idle-modal');
        if (modal) return modal;
        modal = document.createElement('div');
        modal.id = 'wdai-idle-modal';
        modal.style.cssText = 'display:none;position:fixed;inset:0;z-index:100001;background:rgba(15,23,42,0.68);backdrop-filter:blur(6px);align-items:center;justify-content:center;padding:16px;font-family:Inter,Outfit,system-ui,sans-serif;';
        modal.innerHTML = `
            <div style="background:#ffffff;color:#0f172a;border-radius:16px;max-width:420px;width:100%;padding:28px;box-shadow:0 24px 60px rgba(15,23,42,0.35);border:1px solid #e2e8f0;text-align:center;">
                <div style="width:52px;height:52px;margin:0 auto 14px;border-radius:50%;background:#fef3c7;color:#d97706;display:flex;align-items:center;justify-content:center;font-size:24px;font-weight:700;">⏱</div>
                <h3 style="margin:0 0 8px;font-size:1.15rem;font-weight:800;color:#0f172a;">Session Expiring Due to Inactivity</h3>
                <p style="margin:0 0 20px;font-size:0.88rem;color:#475569;line-height:1.55;">
                    For your security, you will be automatically logged out in
                    <strong id="wdai-idle-countdown" style="color:#1e3a8a;font-size:1rem;">60s</strong>.
                </p>
                <div style="display:flex;gap:10px;justify-content:center;">
                    <button id="wdai-idle-logout-btn" type="button" style="flex:1;padding:10px 16px;border-radius:10px;border:1px solid #cbd5e1;background:#f8fafc;color:#334155;font-weight:600;font-size:0.86rem;cursor:pointer;">Log Out Now</button>
                    <button id="wdai-idle-stay-btn" type="button" style="flex:1;padding:10px 16px;border-radius:10px;border:none;background:#1e3a8a;color:#ffffff;font-weight:700;font-size:0.86rem;cursor:pointer;">Stay Signed In</button>
                </div>
            </div>
        `;
        document.body.appendChild(modal);
        modal.querySelector('#wdai-idle-stay-btn').addEventListener('click', function () {
            recordActivity(true);
        });
        modal.querySelector('#wdai-idle-logout-btn').addEventListener('click', function () {
            wdaiLogout('manual');
        });
        return modal;
    }

    function showWarningModal(secondsLeft) {
        const modal = ensureWarningModal();
        const cd = document.getElementById('wdai-idle-countdown');
        if (cd) cd.textContent = `${Math.max(1, secondsLeft)}s`;
        modal.style.display = 'flex';
        warningVisible = true;
    }

    function hideWarningModal() {
        const modal = document.getElementById('wdai-idle-modal');
        if (modal) modal.style.display = 'none';
        warningVisible = false;
    }

    function checkIdleStatus() {
        if (!hasActiveSession()) return;
        const elapsed = Date.now() - getLatestActivity();
        const remaining = timeoutMs - elapsed;
        if (remaining <= 0) {
            window._wdaiLoggingOut = true;
            wdaiLogout('expired');
            return;
        }
        if (remaining <= WARNING_LEAD_MS) {
            showWarningModal(Math.ceil(remaining / 1000));
        } else if (warningVisible) {
            hideWarningModal();
        }
    }

    // Listen for cross-tab logout or activity
    window.addEventListener('storage', function (e) {
        if (e.key === LOGOUT_SYNC_KEY) {
            clearAllAuthState();
            window.location.replace('/');
        } else if (e.key === ACTIVITY_KEY && e.newValue) {
            const ts = parseInt(e.newValue, 10);
            if (ts > lastActivity) {
                lastActivity = ts;
                if (warningVisible) hideWarningModal();
            }
        }
    });

    // Wake-from-sleep / tab switch check
    document.addEventListener('visibilitychange', function () {
        if (!document.hidden) checkIdleStatus();
    });
    window.addEventListener('focus', checkIdleStatus);

    // Track real user interactions
    ['mousemove', 'mousedown', 'keydown', 'scroll', 'touchstart', 'click'].forEach(function (evt) {
        window.addEventListener(evt, function () {
            if (!warningVisible) recordActivity(false);
        }, { passive: true });
    });

    document.addEventListener('DOMContentLoaded', async function () {
        if (!hasActiveSession()) return;
        recordActivity(true);

        try {
            const res = await fetch('/api/public/client-config', { credentials: 'same-origin' });
            if (res.ok) {
                const cfg = await res.json();
                const mins = parseFloat(cfg.idle_timeout_minutes);
                if (!isNaN(mins) && mins >= 1) {
                    timeoutMs = Math.round(mins * 60 * 1000);
                }
            }
        } catch (e) {}

        setInterval(checkIdleStatus, 1000);
    });
})();

