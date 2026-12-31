import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { apiFetch } from '../lib/api';
import { useAuth } from '../context/AuthContext';

export default function LoginPage() {
  const { refreshProfile } = useAuth();
  const navigate = useNavigate();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError('');
    setSubmitting(true);
    try {
      await apiFetch('/api/auth/login', {
        method: 'POST',
        body: { email: email.trim(), password },
      });
      const profile = await refreshProfile();
      const role = String(profile?.role || '').toLowerCase().trim();
      if (role === 'qc_advocate_admin') {
        navigate('/advocates', { replace: true });
      } else if (role === 'qc_advocate_user') {
        navigate('/qc-workbench', { replace: true });
      } else {
        navigate('/app', { replace: true });
      }
    } catch (err) {
      setError(err.message || 'Invalid email or password.');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      style={{
        minHeight: '100vh',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: '1.5rem',
        background: 'var(--bg-page)',
      }}
    >
      <div className="wd-card" style={{ width: '100%', maxWidth: 420, padding: '2rem' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: '1.5rem' }}>
          <img
            src="/assets/watchdog-icon.png"
            alt="Watch Dog AI"
            style={{ width: 38, height: 38, objectFit: 'contain' }}
          />
          <div>
            <div className="wd-brand-title">
              WATCH DOG <span style={{ color: 'var(--brand-blue)' }}>AI</span>
            </div>
            <div className="wd-brand-sub">PERSON &amp; GLOBAL CHECK</div>
          </div>
        </div>

        <h2 style={{ margin: '0 0 0.35rem', fontSize: '1.25rem', fontWeight: 800 }}>Sign in to Workspace</h2>
        <p style={{ margin: '0 0 1.25rem', fontSize: '0.84rem', color: 'var(--text-secondary)' }}>
          React SPA mode — instant navigation with zero page reloads.
        </p>

        {error && <div className="wd-notice error">{error}</div>}

        <form onSubmit={handleSubmit} style={{ display: 'flex', flexDirection: 'column', gap: '0.95rem' }}>
          <div>
            <label style={{ display: 'block', fontSize: '0.8rem', fontWeight: 600, marginBottom: 4 }}>
              Email Address
            </label>
            <input
              type="email"
              className="wd-input"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="name@company.com"
              required
            />
          </div>
          <div>
            <label style={{ display: 'block', fontSize: '0.8rem', fontWeight: 600, marginBottom: 4 }}>
              Password
            </label>
            <input
              type="password"
              className="wd-input"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="Enter password"
              required
            />
          </div>
          <button type="submit" className="wd-btn-primary" disabled={submitting} style={{ justifyContent: 'center' }}>
            {submitting ? 'Signing in...' : 'Sign In'}
          </button>
        </form>
      </div>
    </div>
  );
}

