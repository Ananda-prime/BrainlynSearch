import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../lib/api';
import { formatRoleLabel, useAuth } from '../context/AuthContext';

const ROLE_COLORS = {
  super_admin: { bg: 'rgba(124,58,237,0.12)', color: '#7c3aed' },
  org_admin: { bg: 'rgba(37,99,235,0.12)', color: '#2563eb' },
  org_user: { bg: 'rgba(14,165,233,0.12)', color: '#0284c7' },
  qc_advocate_admin: { bg: 'rgba(147,51,234,0.14)', color: '#9333ea' },
  qc_advocate_user: { bg: 'rgba(20,184,166,0.14)', color: '#0d9488' },
  law_professional: { bg: 'rgba(16,185,129,0.12)', color: '#059669' },
  pay_per_search: { bg: 'rgba(245,158,11,0.14)', color: '#d97706' },
};

export default function UsersPage() {
  const { isSuperAdmin } = useAuth();
  const [users, setUsers] = useState([]);
  const [search, setSearch] = useState('');
  const [loading, setLoading] = useState(true);
  const [notice, setNotice] = useState(null);

  const loadUsers = useCallback(async () => {
    setLoading(true);
    try {
      const res = await apiFetch('/api/admin/users');
      setUsers(res?.users || res?.data || []);
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Could not load users.' });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadUsers();
  }, [loadUsers]);

  const handleRoleChange = async (userId, newRole) => {
    setNotice(null);
    try {
      await apiFetch(`/api/admin/users/${userId}/role`, { method: 'PUT', body: { role: newRole } });
      setNotice({ type: 'success', msg: 'User role updated.' });
      await loadUsers();
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Failed to update role.' });
    }
  };

  const handleSubChange = async (userId, subscription_status) => {
    setNotice(null);
    try {
      await apiFetch(`/api/admin/users/${userId}/subscription`, {
        method: 'PUT',
        body: { subscription_status },
      });
      setNotice({ type: 'success', msg: 'Subscription status updated.' });
      await loadUsers();
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Failed to update subscription.' });
    }
  };

  const handleDelete = async (userId, email) => {
    if (!window.confirm(`Delete account ${email}? This cannot be undone.`)) return;
    setNotice(null);
    try {
      await apiFetch(`/api/admin/users/${userId}`, { method: 'DELETE' });
      setNotice({ type: 'success', msg: `Deleted ${email}.` });
      await loadUsers();
    } catch (err) {
      setNotice({ type: 'error', msg: err.message || 'Could not delete user.' });
    }
  };

  const filtered = users.filter((u) => {
    const q = search.trim().toLowerCase();
    if (!q) return true;
    return (
      String(u.email || '').toLowerCase().includes(q) ||
      String(u.full_name || '').toLowerCase().includes(q) ||
      String(u.organization_name || '').toLowerCase().includes(q) ||
      String(u.role || '').toLowerCase().includes(q)
    );
  });

  return (
    <div style={{ maxWidth: 1200, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '1rem' }}>
        <div>
          <h2 style={{ margin: 0, fontSize: '1.55rem', fontWeight: 800 }}>User Management</h2>
          <p style={{ margin: '0.25rem 0 0', fontSize: '0.86rem', color: 'var(--text-secondary)' }}>
            Manage roles, subscription access, and Pay-Per-Search customers across Watch Dog AI.
          </p>
        </div>
        <div style={{ display: 'flex', gap: '0.6rem' }}>
          <input
            type="text"
            className="wd-input"
            style={{ width: 260 }}
            placeholder="Search name, email, org, role..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
          <button type="button" className="wd-btn-secondary" onClick={loadUsers}>
            Refresh
          </button>
        </div>
      </div>

      {notice && <div className={`wd-notice ${notice.type}`}>{notice.msg}</div>}

      <div className="wd-card">
        {loading ? (
          <div style={{ padding: '2rem', textAlign: 'center', color: 'var(--text-secondary)' }}>Loading users...</div>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.84rem' }}>
              <thead>
                <tr style={{ borderBottom: '1px solid var(--border)', textAlign: 'left', color: 'var(--text-secondary)' }}>
                  <th style={{ padding: '0.65rem' }}>User</th>
                  <th style={{ padding: '0.65rem' }}>Organization</th>
                  <th style={{ padding: '0.65rem' }}>Role</th>
                  <th style={{ padding: '0.65rem' }}>Subscription</th>
                  {isSuperAdmin && <th style={{ padding: '0.65rem', textAlign: 'right' }}>Actions</th>}
                </tr>
              </thead>
              <tbody>
                {filtered.map((u) => {
                  const rKey = String(u.role || 'law_professional').toLowerCase();
                  const badge = ROLE_COLORS[rKey] || ROLE_COLORS.law_professional;
                  const isPps = rKey === 'pay_per_search';
                  return (
                    <tr key={u.id || u.email} style={{ borderBottom: '1px solid var(--border)' }}>
                      <td style={{ padding: '0.7rem 0.65rem' }}>
                        <div style={{ fontWeight: 700 }}>{u.full_name || u.email?.split('@')[0]}</div>
                        <div style={{ fontSize: '0.76rem', color: 'var(--text-secondary)' }}>{u.email}</div>
                      </td>
                      <td style={{ padding: '0.7rem 0.65rem' }}>{u.organization_name || '—'}</td>
                      <td style={{ padding: '0.7rem 0.65rem' }}>
                        {isSuperAdmin && !isPps ? (
                          <select
                            className="wd-input"
                            style={{ width: 155, padding: '0.35rem 0.5rem', fontSize: '0.8rem' }}
                            value={rKey}
                            onChange={(e) => handleRoleChange(u.id, e.target.value)}
                          >
                            <option value="super_admin">Super Admin</option>
                            <option value="qc_advocate_admin">QC Advocate Admin</option>
                            <option value="qc_advocate_user">QC Advocate User</option>
                            <option value="org_admin">Org Admin</option>
                            <option value="org_user">Org User</option>
                            <option value="law_professional">Law Professional</option>
                          </select>
                        ) : (
                          <span
                            style={{
                              display: 'inline-block',
                              padding: '0.22rem 0.65rem',
                              borderRadius: 999,
                              fontWeight: 700,
                              fontSize: '0.74rem',
                              background: badge.bg,
                              color: badge.color,
                            }}
                          >
                            {formatRoleLabel(rKey)}
                          </span>
                        )}
                      </td>
                      <td style={{ padding: '0.7rem 0.65rem' }}>
                        {isSuperAdmin && !isPps ? (
                          <select
                            className="wd-input"
                            style={{ width: 135, padding: '0.35rem 0.5rem', fontSize: '0.8rem' }}
                            value={String(u.subscription_status || 'unpurchased').toLowerCase()}
                            onChange={(e) => handleSubChange(u.id, e.target.value)}
                          >
                            <option value="purchased">Purchased</option>
                            <option value="unpurchased">Free / Trial</option>
                          </select>
                        ) : (
                          <span style={{ fontWeight: 600 }}>
                            {String(u.subscription_status || 'purchased').toUpperCase()}
                          </span>
                        )}
                      </td>
                      {isSuperAdmin && (
                        <td style={{ padding: '0.7rem 0.65rem', textAlign: 'right' }}>
                          {!isPps && (
                            <button
                              type="button"
                              className="wd-btn-secondary"
                              style={{ color: '#dc2626' }}
                              onClick={() => handleDelete(u.id, u.email)}
                            >
                              Delete
                            </button>
                          )}
                        </td>
                      )}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}

