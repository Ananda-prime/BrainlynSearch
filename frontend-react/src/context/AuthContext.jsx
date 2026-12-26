import React, { createContext, useCallback, useContext, useEffect, useState } from 'react';
import { apiFetch } from '../lib/api';

const AuthContext = createContext(null);

export function formatRoleLabel(role) {
  const r = String(role || '').toLowerCase().trim();
  if (r === 'super_admin') return 'Super Admin';
  if (r === 'org_admin') return 'Org Admin';
  if (r === 'org_user') return 'Org User';
  if (r === 'pay_per_search') return 'Pay-Per-Search';
  return 'Law Professional';
}

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [loading, setLoading] = useState(true);

  const refreshProfile = useCallback(async () => {
    try {
      const data = await apiFetch('/api/me');
      if (data && data.success && data.user) {
        setUser(data.user);
        return data.user;
      }
      setUser(null);
      return null;
    } catch {
      setUser(null);
      return null;
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refreshProfile();
  }, [refreshProfile]);

  const logout = useCallback(async () => {
    try {
      await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
    } catch {
      // ignore
    }
    localStorage.removeItem('access_token');
    sessionStorage.removeItem('access_token');
    setUser(null);
  }, []);

  const role = String(user?.role || '').toLowerCase().trim();
  const sub = String(user?.subscription_status || '').toLowerCase().trim();
  const plan = String(user?.plan_tier || 'free').toLowerCase().trim();
  const isPaid = sub === 'purchased' || sub === 'subscribed';
  const isSuperAdmin = role === 'super_admin';
  const isOrgAdmin = role === 'org_admin';
  const isAdmin = isSuperAdmin || isOrgAdmin;

  const canUseApi = isSuperAdmin || (isOrgAdmin && (isPaid || plan === 'enterprise'));
  const canUseBranding =
    isSuperAdmin ||
    (isOrgAdmin && (isPaid || plan === 'enterprise')) ||
    ((role === 'law_professional' || role === 'individual') && (isPaid || plan === 'professional' || plan === 'enterprise'));

  return (
    <AuthContext.Provider
      value={{
        user,
        loading,
        role,
        isPaid,
        isSuperAdmin,
        isOrgAdmin,
        isAdmin,
        canUseApi,
        canUseBranding,
        refreshProfile,
        logout,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  return useContext(AuthContext);
}

