import React, { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '../lib/api';

export default function LocationsPage() {
  const [events, setEvents] = useState([]);
  const [audience, setAudience] = useState('all');
  const [days, setDays] = useState(30);
  const [query, setQuery] = useState('');
  const [loading, setLoading] = useState(true);

  const loadLocations = useCallback(async () => {
    setLoading(true);
    try {
      const res = await apiFetch(
        `/api/admin/user-locations?days=${days}&audience=${encodeURIComponent(audience)}&limit=150`
      );
      setEvents(res?.events || res?.logs || res?.data || []);
    } catch {
      setEvents([]);
    } finally {
      setLoading(false);
    }
  }, [days, audience]);

  useEffect(() => {
    loadLocations();
  }, [loadLocations]);

  const filtered = events.filter((ev) => {
    const q = query.trim().toLowerCase();
    if (!q) return true;
    return [ev.user_email, ev.ip_address, ev.location, ev.city, ev.country, ev.isp, ev.path]
      .some((v) => String(v || '').toLowerCase().includes(q));
  });

  return (
    <div style={{ maxWidth: 1200, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: '1.25rem' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '1rem' }}>
        <div>
          <h2 style={{ margin: 0, fontSize: '1.55rem', fontWeight: 800 }}>User Locations &amp; IPs</h2>
          <p style={{ margin: '0.25rem 0 0', fontSize: '0.86rem', color: 'var(--text-secondary)' }}>
            Real-time IP addresses, geographic locations, ISPs, and device fingerprints.
          </p>
        </div>
        <button type="button" className="wd-btn-secondary" onClick={loadLocations}>
          Refresh
        </button>
      </div>

      <div className="wd-card">
        <div style={{ display: 'flex', gap: '0.75rem', flexWrap: 'wrap', marginBottom: '1rem' }}>
          <input
            type="text"
            className="wd-input"
            style={{ flex: '1 1 260px' }}
            placeholder="Search by email, IP, city, country, ISP, or path..."
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          <select className="wd-input" style={{ width: 170 }} value={audience} onChange={(e) => setAudience(e.target.value)}>
            <option value="all">All Traffic</option>
            <option value="authenticated">Authenticated Users</option>
            <option value="anonymous">Anonymous Visitors</option>
          </select>
          <select className="wd-input" style={{ width: 145 }} value={days} onChange={(e) => setDays(Number(e.target.value))}>
            <option value={7}>Last 7 Days</option>
            <option value={30}>Last 30 Days</option>
            <option value={90}>Last 90 Days</option>
          </select>
        </div>

        {loading ? (
          <div style={{ padding: '2rem', textAlign: 'center', color: 'var(--text-secondary)' }}>Loading GeoIP telemetry...</div>
        ) : filtered.length === 0 ? (
          <div style={{ padding: '2rem', textAlign: 'center', color: 'var(--text-secondary)' }}>No location events found.</div>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.83rem' }}>
              <thead>
                <tr style={{ borderBottom: '1px solid var(--border)', textAlign: 'left', color: 'var(--text-secondary)' }}>
                  <th style={{ padding: '0.6rem' }}>Timestamp</th>
                  <th style={{ padding: '0.6rem' }}>User / Visitor</th>
                  <th style={{ padding: '0.6rem' }}>Event</th>
                  <th style={{ padding: '0.6rem' }}>IP Address</th>
                  <th style={{ padding: '0.6rem' }}>Location</th>
                  <th style={{ padding: '0.6rem' }}>ISP / Network</th>
                  <th style={{ padding: '0.6rem' }}>Device &amp; Path</th>
                </tr>
              </thead>
              <tbody>
                {filtered.map((ev, idx) => (
                  <tr key={ev.id || idx} style={{ borderBottom: '1px solid var(--border)' }}>
                    <td style={{ padding: '0.65rem 0.6rem', whiteSpace: 'nowrap', color: 'var(--text-secondary)' }}>
                      {ev.created_at || ev.timestamp || '—'}
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem' }}>
                      <div style={{ fontWeight: 700 }}>{ev.user_email || 'Anonymous Visitor'}</div>
                      {ev.visitor_id && <div style={{ fontSize: '0.73rem', color: 'var(--text-secondary)' }}>ID: {ev.visitor_id.slice(0, 10)}</div>}
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem', fontWeight: 700, textTransform: 'uppercase', fontSize: '0.74rem' }}>
                      {ev.event_type || 'PAGE VIEW'}
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem', fontFamily: 'JetBrains Mono, monospace' }}>{ev.ip_address || '—'}</td>
                    <td style={{ padding: '0.65rem 0.6rem', fontWeight: 600 }}>
                      {ev.location || [ev.city, ev.region, ev.country].filter(Boolean).join(', ') || '—'}
                    </td>
                    <td style={{ padding: '0.65rem 0.6rem' }}>{ev.isp || '—'}</td>
                    <td style={{ padding: '0.65rem 0.6rem', color: 'var(--text-secondary)' }}>
                      <div>{ev.device || ev.browser || 'Web'}</div>
                      <div style={{ fontSize: '0.73rem' }}>{ev.path || '/'}</div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}

