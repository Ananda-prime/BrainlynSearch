/* ═══════════════════════════════════════════════════════════════
   BRAINLYN AI SEARCH - AUTHENTICATION & PROFILE CONTROLLER
   ═══════════════════════════════════════════════════════════════ */

let currentUserProfile = null;

async function initProfile() {
    let name = "User";
    let role = "law_professional";

    try {
        const token = localStorage.getItem("access_token") || sessionStorage.getItem("access_token") || localStorage.getItem("token") || sessionStorage.getItem("token");
        const headers = token ? { 'Authorization': `Bearer ${token}` } : {};
        const res = await fetch('/api/me', {
            credentials: 'same-origin',
            headers
        });
        if (res.ok) {
            const data = await res.json();
            if (data.success && data.user) {
                currentUserProfile = data.user;
                const u = data.user;
                name = u.full_name || u.email.split('@')[0];
                role = u.role || 'law_professional';
                const sub = (u.subscription_status || '').toLowerCase() || (['super_admin', 'org_admin', 'org_user'].includes(role) ? 'purchased' : 'unpurchased');
                window.currentUserRole = role;
                window.currentUserEmail = u.email || '';
                window.currentUserSubscription = sub;
                if (typeof currentUserRole !== 'undefined') currentUserRole = role;
                if (typeof currentUserEmail !== 'undefined') currentUserEmail = u.email || '';
                if (typeof currentUserSubscription !== 'undefined') currentUserSubscription = sub;
                applyProfileToUI(name, role, sub, u.plan_tier || 'free');
                if (typeof updateRawDocketVisibility === 'function') updateRawDocketVisibility();
                return currentUserProfile;
            }
        }
    } catch (e) {
        console.error("Profile API fetch error:", e);
    }

    // Fallback: decode JWT payload directly from storage
    const token = localStorage.getItem("access_token") || sessionStorage.getItem("access_token") || localStorage.getItem("token") || sessionStorage.getItem("token");
    if (token) {
        try {
            const payload = JSON.parse(atob(token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')));
            name = payload.name || payload.sub?.split('@')[0] || "User";
            role = payload.role || "law_professional";
            currentUserProfile = {
                email: payload.sub,
                full_name: payload.name,
                role: payload.role,
                tenant_id: payload.tenant_id,
                organization_name: payload.organization_name,
                subscription_status: (payload.subscription_status || '').toLowerCase() || (['super_admin', 'org_admin', 'org_user'].includes(role) ? 'purchased' : 'unpurchased')
            };
            window.currentUserRole = role;
            window.currentUserEmail = payload.sub || '';
            window.currentUserSubscription = currentUserProfile.subscription_status;
            if (typeof currentUserRole !== 'undefined') currentUserRole = role;
            if (typeof currentUserEmail !== 'undefined') currentUserEmail = payload.sub || '';
            if (typeof currentUserSubscription !== 'undefined') currentUserSubscription = currentUserProfile.subscription_status;
            applyProfileToUI(name, role, currentUserProfile.subscription_status, payload.plan_tier || 'free');
            if (typeof updateRawDocketVisibility === 'function') updateRawDocketVisibility();
            return currentUserProfile;
        } catch (e) {
            console.error("Token decode error:", e);
        }
    }

    applyProfileToUI(name, role);
    return null;
}

function applyProfileToUI(name, role, subscriptionStatus, planTier) {
    let prettyRole = "Law Professional";
    if (role === "super_admin") prettyRole = "Super Admin";
    else if (role === "org_admin") prettyRole = "Org Admin";
    else if (role === "org_user") prettyRole = "Org User";
    else if (role === "qc_advocate_admin") prettyRole = "QC Advocate Admin";
    else if (role === "qc_advocate_user") prettyRole = "QC Advocate User";
    else if (role === "law_professional") prettyRole = "Law Professional";
    else if (role === "pay_per_search") prettyRole = "Pay-Per-Search";

    const r = String(role || '').toLowerCase().trim();
    const sub = String(subscriptionStatus || window.currentUserSubscription || '').toLowerCase().trim();
    const plan = String(planTier || '').toLowerCase().trim();
    const isPaid = (sub === 'purchased' || sub === 'subscribed');
    const isInternalStaff = (r === 'super_admin' || r === 'qc_advocate_admin' || r === 'qc_advocate_user');

    const subTagHtml = !isInternalStaff
        ? (isPaid
            ? ' <span style="display:inline-flex;align-items:center;gap:4px;margin-left:6px;padding:1px 7px;border-radius:999px;font-size:0.65rem;font-weight:800;letter-spacing:0.3px;background:#d1fae5;color:#065f46;border:1px solid #6ee7b7;vertical-align:middle;">● PURCHASED</span>'
            : ' <span style="display:inline-flex;align-items:center;gap:4px;margin-left:6px;padding:1px 7px;border-radius:999px;font-size:0.65rem;font-weight:800;letter-spacing:0.3px;background:#fef3c7;color:#b45309;border:1px solid #fcd34d;vertical-align:middle;">● UNPURCHASED</span>')
        : '';

    const nameEl = document.getElementById("profile-name-val") || document.getElementById("profile-name");
    const roleEl = document.getElementById("profile-role-val") || document.getElementById("profile-role");
    const avatarCharEl = document.getElementById("profile-avatar-char");

    if (nameEl) nameEl.innerText = name;
    if (roleEl) {
        roleEl.innerHTML = prettyRole + subTagHtml;
        roleEl.className = "profile-role";
    }
    if (avatarCharEl) {
        const char = name.trim().charAt(0).toUpperCase();
        avatarCharEl.innerText = char || 'A';
    }

    // Sync top navbar elements (user_dashboard.html & index.html)
    const topUserName = document.getElementById("topUserName");
    const topUserRole = document.getElementById("topUserRole");
    const topUserAvatar = document.getElementById("topUserAvatar");
    if (topUserName) topUserName.innerText = name;
    if (topUserRole) topUserRole.innerHTML = prettyRole + subTagHtml;
    if (topUserAvatar) {
        const char = name.trim().charAt(0).toUpperCase();
        topUserAvatar.innerText = char || 'A';
    }

    // Strict sidebar RBAC per role & subscription status:
    // - super_admin: all admin tabs + Advocate Management + User Locations & IPs
    // - org_admin (purchased): Interactive Search, Batch Screener, Analytics, User Management, API & Developers, Report Settings
    // - org_admin (unpurchased): Interactive Search, Analytics, User Management, Report Settings
    // - qc_advocate_admin: Interactive Search, Advocate Management
    // - qc_advocate_user: Interactive Search, QC Workbench
    // - org_user / law_professional: Interactive Search, Batch Screener (if paid), Analytics, My Verifications, Report Settings (if paid)
    const isSuperAdmin = (r === 'super_admin');
    const isOrgAdmin = (r === 'org_admin');
    const isOrgUser = (r === 'org_user');
    const isQcAdminOnly = (r === 'qc_advocate_admin');
    const isQcUserOnly = (r === 'qc_advocate_user');
    const isQcInternal = isQcAdminOnly || isQcUserOnly;

    const uNav = document.getElementById("menu-users") || document.getElementById("nav-item-users");
    if (uNav) uNav.style.display = (isSuperAdmin || isOrgAdmin) ? "block" : "none";

    // User Locations & IPs: strictly Super Admin only
    const locNav = document.getElementById("menu-locations") || document.getElementById("nav-item-locations");
    if (locNav) locNav.style.display = isSuperAdmin ? "block" : "none";

    // Batch Screener: shown ONLY for super_admin, or purchased org_admin / org_user / law_professional
    const isLawProf = (r === 'law_professional' || r === 'individual');
    const screenerNav = document.getElementById("menu-screener");
    if (screenerNav) {
        const showScreener = isSuperAdmin || ((isOrgAdmin || isOrgUser || isLawProf) && isPaid);
        screenerNav.style.display = showScreener ? "block" : "none";
    }

    // Legal QC Advocate Management & Workbench
    const advNav = document.getElementById("menu-advocates");
    if (advNav) advNav.style.display = (isSuperAdmin || isQcAdminOnly) ? "block" : "none";
    const wbNav = document.getElementById("menu-qc-workbench");
    if (wbNav) wbNav.style.display = isQcUserOnly ? "block" : "none";
    // My Verifications: hidden from sidebar per role matrix (accessible via confirmation link after submitting QC request)
    const verNav = document.getElementById("menu-verifications");
    if (verNav) verNav.style.display = "none";

    // Hide non-QC tabs from internal qc_advocate_admin & qc_advocate_user
    if (isQcInternal) {
        ["menu-screener", "menu-analytics", "menu-users", "menu-locations", "menu-developer", "menu-branding"].forEach(function (id) {
            const el = document.getElementById(id);
            if (el) el.style.display = "none";
        });
    }

    // Activate CNR-only search mode for QC Advocate roles (leaves all other roles untouched)
    if (typeof window.applyQcCnrOnlyMode === 'function') {
        window.applyQcCnrOnlyMode(isQcInternal);
    }

    // API & Developers: ONLY super_admin or purchased org_admin
    const canDevApi = isSuperAdmin || (isOrgAdmin && isPaid);
    window._canAccessDeveloperApi = canDevApi;
    const devNav = document.getElementById("menu-developer");
    if (devNav) devNav.style.display = canDevApi ? "block" : "none";

    // Report Settings: super_admin, org_admin (both purchased & unpurchased), and law_professional (both purchased & unpurchased)
    const canBranding = isSuperAdmin || isOrgAdmin || isLawProf;
    window._canAccessReportBranding = canBranding;
    const brandNav = document.getElementById("menu-branding");
    if (brandNav) brandNav.style.display = canBranding ? "block" : "none";
}

async function handleLogout() {
    try {
        await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
    } catch (_) {}
    if (typeof window.wdaiLogout === 'function') {
        window.wdaiLogout('manual');
        return;
    }
    localStorage.removeItem('token');
    localStorage.removeItem('access_token');
    sessionStorage.removeItem('token');
    sessionStorage.removeItem('access_token');
    document.cookie = 'access_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax';
    window.location.replace('/');
}
