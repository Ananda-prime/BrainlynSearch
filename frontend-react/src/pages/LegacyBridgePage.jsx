import React from 'react';

/**
 * Clean Strangler-Fig bridge for routes scheduled for Phase 3-5 migration
 * (Interactive Search, Batch Screener, Analytics, Users, Locations).
 * Keeps every sidebar link 100% functional while migrating incrementally.
 */
export default function LegacyBridgePage({ title, description, legacyPath }) {
  const targetUrl = `http://localhost:8000${legacyPath}`;

  return (
    <div style={{ maxWidth: 920, margin: '0 auto' }}>
      <div className="wd-card" style={{ padding: '2rem' }}>
        <div
          style={{
            display: 'inline-block',
            fontSize: '0.72rem',
            fontWeight: 700,
            padding: '0.22rem 0.65rem',
            borderRadius: 999,
            background: 'rgba(37, 99, 235, 0.12)',
            color: 'var(--brand-blue)',
            marginBottom: '0.75rem',
          }}
        >
          STRANGLER-FIG MIGRATION • PHASE 3–4
        </div>
        <h2 style={{ margin: '0 0 0.45rem', fontSize: '1.45rem', fontWeight: 800 }}>{title}</h2>
        <p style={{ margin: '0 0 1.25rem', fontSize: '0.9rem', color: 'var(--text-secondary)', lineHeight: 1.55 }}>
          {description}
        </p>
        <div style={{ display: 'flex', gap: '0.75rem', flexWrap: 'wrap' }}>
          <a href={targetUrl} className="wd-btn-primary" style={{ textDecoration: 'none' }}>
            Open Live {title} (Port 8000) →
          </a>
        </div>
      </div>
    </div>
  );
}

