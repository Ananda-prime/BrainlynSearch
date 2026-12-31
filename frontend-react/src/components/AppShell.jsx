import React, { useState } from 'react';
import { NavLink, Outlet, useNavigate } from 'react-router-dom';
import { formatRoleLabel, useAuth } from '../context/AuthContext';
import { useTheme } from '../context/ThemeContext';

export default function AppShell() {
  const { user, role, isPaid, isSuperAdmin, isOrgAdmin, isAdmin, isQcAdmin, isQcUserOnly, canUseApi, canUseBranding, logout } = useAuth();
  const isQcAdminOnly = role === 'qc_advocate_admin';
  const isQcInternal = isQcAdminOnly || isQcUserOnly;
  const isOrgUser = role === 'org_user';
  const isLawProf = role === 'law_professional' || role === 'individual';
  const showScreener = isSuperAdmin || ((isOrgAdmin || isOrgUser || isLawProf) && isPaid);
  const { theme, toggleTheme } = useTheme();
  const [collapsed, setCollapsed] = useState(false);
  const navigate = useNavigate();

  const displayName = user?.full_name || user?.email?.split('@')[0] || 'User';
  const avatarChar = displayName.trim().charAt(0).toUpperCase() || 'U';

  const onLogout = async () => {
    await logout();
    navigate('/login', { replace: true });
  };

  return (
    <>
      <header className="wd-topbar">
        <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
          <button
            type="button"
            className="wd-icon-btn"
            onClick={() => setCollapsed((c) => !c)}
            title="Toggle Sidebar"
          >
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2">
              <line x1="3" y1="6" x2="21" y2="6" />
              <line x1="3" y1="12" x2="21" y2="12" />
              <line x1="3" y1="18" x2="21" y2="18" />
            </svg>
          </button>
          <NavLink to={isQcUserOnly ? '/qc-workbench' : isQcAdminOnly ? '/advocates' : '/app'} className="wd-brand">
            <img
              src={theme === 'dark' ? '/assets/watchdog-icon-dark.png' : '/assets/watchdog-icon.png'}
              alt="Watch Dog AI"
              style={{ width: 34, height: 34, objectFit: 'contain' }}
            />
            <div>
              <div className="wd-brand-title">
                WATCH DOG <span style={{ color: 'var(--brand-blue)' }}>AI</span>
              </div>
              <div className="wd-brand-sub">PERSON &amp; GLOBAL CHECK</div>
            </div>
          </NavLink>
        </div>

        <div className="wd-topbar-right">
          <button
            type="button"
            className="wd-icon-btn"
            onClick={toggleTheme}
            title={theme === 'dark' ? 'Switch to Light Mode' : 'Switch to Dark Mode'}
          >
            {theme === 'dark' ? '☀️' : '🌙'}
          </button>
          <div className="wd-user-pill">
            <div className="wd-avatar">{avatarChar}</div>
            <div style={{ lineHeight: 1.2 }}>
              <div style={{ fontSize: '0.84rem', fontWeight: 700 }}>{displayName}</div>
              <div style={{ fontSize: '0.72rem', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: 6 }}>
                <span>{formatRoleLabel(role)}</span>
                {!isSuperAdmin && !isQcInternal && (
                  <span
                    style={{
                      fontSize: '0.64rem',
                      fontWeight: 800,
                      padding: '1px 7px',
                      borderRadius: 999,
                      background: isPaid ? '#d1fae5' : '#fef3c7',
                      color: isPaid ? '#065f46' : '#b45309',
                      border: `1px solid ${isPaid ? '#6ee7b7' : '#fcd34d'}`,
                    }}
                  >
                    ● {isPaid ? 'PURCHASED' : 'UNPURCHASED'}
                  </span>
                )}
              </div>
            </div>
          </div>
        </div>
      </header>

      <div className="wd-layout">
        <aside className={`wd-sidebar ${collapsed ? 'collapsed' : ''}`}>
          <ul className="wd-nav-list">
            {!isQcInternal && (
              <>
                <li>
                  <NavLink to="/app" className={({ isActive }) => `wd-nav-link ${isActive ? 'active' : ''}`}>
                    <span>🔍</span>
                    <span className="wd-nav-text">Interactive Search</span>
                  </NavLink>
                </li>
                {showScreener && (
                  <li>
                    <NavLink to="/screener" className={({ isActive }) => `wd-nav-link ${isActive ? 'active' : ''}`}>
                      <span>📄</span>
                      <span className="wd-nav-text">Batch Screener</span>
                    </NavLink>
                  </li>
                )}
                <li>
                  <NavLink to="/analytics" className={({ isActive }) => `wd-nav-link ${isActive ? 'active' : ''}`}>
                    <span>📊</span>
                    <span className="wd-nav-text">Analytics</span>
                  </NavLink>
                </li>
              </>
            )}
            {false && (
              <li>
                <NavLink to="/verifications" className={({ isActive }) => `wd-nav-link ${isActive ? 'active' : ''}`}>
                  <span>🛡️</span>
                  <span className="wd-nav-text">My Verifications</span>
                </NavLink>
              </li>
            )}
            {isQcAdmin && (
              <li>
                <NavLink to="/advocates" className={({ isActive }) => `wd-nav-link ${isActive ? 'active' : ''}`}>
                  <span>⚖️</span>
                  <span className="wd-nav-text">Advocate Management</span>
                </NavLink>
              </li>
            )}
            {isQcUserOnly && (
              <li>
                <NavLink to="/qc-workbench" className={({ isActive }) => `wd-nav-link ${isActive ? 'active' : ''}`}>
                  <span>✅</span>
                  <span className="wd-nav-text">QC Workbench</span>
                </NavLink>
              </li>
            )}
            {isAdmin && (
              <li>
                <NavLink to="/users" className={({ isActive }) => `wd-nav-link ${isActive ? 'active' : ''}`}>
                  <span>👥</span>
                  <span className="wd-nav-text">User Management</span>
                </NavLink>
              </li>
            )}
            {isSuperAdmin && (
              <li>
                <NavLink to="/locations" className={({ isActive }) => `wd-nav-link ${isActive ? 'active' : ''}`}>
                  <span>📍</span>
                  <span className="wd-nav-text">User Locations &amp; IPs</span>
                </NavLink>
              </li>
            )}
            {canUseApi && (
              <li>
                <NavLink to="/developer" className={({ isActive }) => `wd-nav-link ${isActive ? 'active' : ''}`}>
                  <span>&lt;/&gt;</span>
                  <span className="wd-nav-text">API &amp; Developers</span>
                </NavLink>
              </li>
            )}
            {canUseBranding && (
              <li>
                <NavLink to="/settings" className={({ isActive }) => `wd-nav-link ${isActive ? 'active' : ''}`}>
                  <span>⚙️</span>
                  <span className="wd-nav-text">Report Settings</span>
                </NavLink>
              </li>
            )}
          </ul>

          <button type="button" className="wd-logout-btn" onClick={onLogout}>
            <span>↪</span>
            <span className="wd-nav-text">Logout</span>
          </button>
        </aside>

        <main className={`wd-main ${collapsed ? 'collapsed' : ''}`}>
          <Outlet />
        </main>
      </div>
    </>
  );
}

