/**
 * Watch Dog AI — Legal QC Advocate Verification Module
 * Powers:
 *  1. Search Results Bottom Gate ("Potential Name Match — Verification Required" Yes/No)
 *  2. Super Admin & QC Advocate Admin — Advocate Management & Task Split Monitor
 *  3. QC Advocate User — Legal Verification Workbench
 *  4. Customer — My Verification Requests & Verified Report Viewer
 */

(function () {
  const STATUS_META = {
    queued: { label: 'Queued (Unassigned)', bg: 'rgba(245,158,11,0.14)', color: '#b45309' },
    assigned: { label: 'Assigned to Advocates', bg: 'rgba(37,99,235,0.12)', color: '#2563eb' },
    in_progress: { label: 'Verification In Progress', bg: 'rgba(14,165,233,0.14)', color: '#0284c7' },
    pending_qa_review: { label: 'Ready for Final QA Sign-Off', bg: 'rgba(124,58,237,0.14)', color: '#7c3aed' },
    delivered: { label: 'Verified & Delivered', bg: 'rgba(16,185,129,0.14)', color: '#059669' },
    submitted: { label: 'Submitted', bg: 'rgba(124,58,237,0.14)', color: '#7c3aed' },
    rework_requested: { label: 'Rework Requested', bg: 'rgba(239,68,68,0.14)', color: '#dc2626' },
    approved: { label: 'Approved', bg: 'rgba(16,185,129,0.14)', color: '#059669' },
  };

  const BASIS_OPTIONS = [
    ['', 'Select verification basis...'],
    ['order_pdf_checked', 'Order / Judgment PDF Checked'],
    ['party_address_mismatch', 'Party Address / District Mismatch'],
    ['father_name_mismatch', "Father's / Spouse's Name Mismatch"],
    ['entity_not_individual', 'Corporate / Govt Entity (Not Individual)'],
    ['age_mismatch', 'Age / DOB Mismatch'],
    ['manual_court_check', 'Manual eCourts / Advocate Verification'],
  ];

  function esc(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  async function qcApi(url, options) {
    const opts = Object.assign({ method: 'GET', credentials: 'same-origin', headers: {} }, options || {});
    const tok = localStorage.getItem('access_token') || sessionStorage.getItem('access_token') || localStorage.getItem('token');
    if (tok && !opts.headers.Authorization) {
      opts.headers.Authorization = 'Bearer ' + tok;
    }
    if (opts.body && typeof opts.body !== 'string') {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || data.message || 'Request failed (' + res.status + ')');
    }
    return data;
  }

  function pill(statusKey) {
    const m = STATUS_META[statusKey] || { label: statusKey || 'Unknown', bg: '#f1f5f9', color: '#475569' };
    return `<span class="wd-qc-pill wd-qc-st-${esc(statusKey || 'unknown')}" style="display:inline-block;padding:3px 10px;border-radius:999px;font-size:0.72rem;font-weight:800;background:${m.bg};color:${m.color};">${esc(m.label)}</span>`;
  }

  function rolePill(role) {
    const isHead = role === 'qc_advocate_admin';
    return `<span class="wd-qc-pill ${isHead ? 'wd-qc-role-head' : 'wd-qc-role-user'}" style="display:inline-block;padding:3px 10px;border-radius:999px;font-size:0.72rem;font-weight:800;background:${isHead ? 'rgba(124,58,237,0.14)' : 'rgba(16,185,129,0.14)'};color:${isHead ? '#7c3aed' : '#059669'};">${isHead ? 'QC Advocate Admin' : 'QC Advocate User'}</span>`;
  }

  // ═══════════════════════════════════════════════════════════════════════════
  // 1. ADVOCATE MANAGEMENT (Super Admin & QC Advocate Admin)
  // ═══════════════════════════════════════════════════════════════════════════
  let _advTab = 'team';
  let _advFilter = 'all';
  let _advData = { requests: [], kpis: {}, advocates: [] };
  let _expandedReqId = null;
  let _histSearch = '';
  let _histRange = 'all';
  let _histPage = 1;
  let _wbTab = 'active';

  async function loadAdvocateManagement() {
    const root = document.getElementById('advocates-console-section');
    if (!root) return;
    root.innerHTML = `<div class="table-card" style="padding:2rem;text-align:center;color:var(--text-sub);">Loading Advocate Management &amp; QC Task Monitor...</div>`;
    try {
      const [reqRes, advRes] = await Promise.all([
        qcApi('/api/qc/admin/requests'),
        qcApi('/api/qc/advocates'),
      ]);
      _advData = {
        requests: reqRes.requests || [],
        kpis: reqRes.kpis || {},
        advocates: advRes.advocates || [],
      };
      renderAdvocateManagement();
    } catch (err) {
      root.innerHTML = `<div class="table-card" style="padding:1.5rem;color:#dc2626;font-weight:600;">Error: ${esc(err.message)}</div>`;
    }
  }

  function renderAdvocateManagement() {
    const root = document.getElementById('advocates-console-section');
    if (!root) return;
    const role = String((window.dashboardData && window.dashboardData.role) || window.currentUserRole || '').toLowerCase();
    const isSuperAdmin = role === 'super_admin';
    const k = _advData.kpis || {};
    const qcUsers = (_advData.advocates || []).filter((a) => a.role === 'qc_advocate_user' && a.is_approved);

    const kpiHtml = `
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:14px;margin-bottom:18px;">
        <div class="table-card" style="padding:16px 18px;margin:0;"><div style="font-size:0.72rem;font-weight:700;color:var(--text-sub);">TOTAL QC REQUESTS</div><div style="font-size:1.6rem;font-weight:800;color:#2563eb;margin-top:4px;">${k.total_requests || 0}</div></div>
        <div class="table-card" style="padding:16px 18px;margin:0;"><div style="font-size:0.72rem;font-weight:700;color:var(--text-sub);">ACTIVE IN PROGRESS</div><div style="font-size:1.6rem;font-weight:800;color:#0284c7;margin-top:4px;">${k.active_requests || 0}</div></div>
        <div class="table-card" style="padding:16px 18px;margin:0;"><div style="font-size:0.72rem;font-weight:700;color:var(--text-sub);">READY FOR QA SIGN-OFF</div><div style="font-size:1.6rem;font-weight:800;color:#7c3aed;margin-top:4px;">${k.pending_qa || 0}</div></div>
        <div class="table-card" style="padding:16px 18px;margin:0;"><div style="font-size:0.72rem;font-weight:700;color:var(--text-sub);">DELIVERED REPORTS</div><div style="font-size:1.6rem;font-weight:800;color:#059669;margin-top:4px;">${k.delivered_requests || 0}</div></div>
        <div class="table-card" style="padding:16px 18px;margin:0;"><div style="font-size:0.72rem;font-weight:700;color:var(--text-sub);">CASES VERIFIED</div><div style="font-size:1.6rem;font-weight:800;margin-top:4px;">${k.completed_cases || 0} <span style="font-size:0.95rem;color:var(--text-sub);">/ ${k.total_cases || 0}</span></div></div>
      </div>
    `;

    const activeReqs = (_advData.requests || []).filter((r) => r.status !== 'delivered');
    const deliveredReqs = (_advData.requests || []).filter((r) => r.status === 'delivered');

    const headerHtml = `
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;margin-bottom:16px;">
        <div>
          <h2 style="margin:0;font-size:1.35rem;font-weight:800;">Legal Advocate Management &amp; QC Task Monitor</h2>
          <p style="margin:4px 0 0;font-size:0.84rem;color:var(--text-sub);">Internal Watch Dog AI Legal Team — manage advocates, auto-split active case lists, and audit completed deliveries.</p>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button type="button" class="wd-qc-btn-outline" style="display:inline-flex;align-items:center;gap:6px;padding:8px 14px;border-radius:10px;" onclick="window.wdQc.loadAdvocateManagement()">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"></polyline><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path></svg>
            <span>Refresh</span>
          </button>
          ${isSuperAdmin ? `<button type="button" class="btn-primary" style="display:inline-flex;align-items:center;gap:6px;padding:8px 16px;border-radius:10px;cursor:pointer;background:#1d4ed8;color:#fff;border:none;font-weight:700;" onclick="window.wdQc.openAddAdvocateModal()">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"></line><line x1="5" y1="12" x2="19" y2="12"></line></svg>
            <span>Add Advocate</span>
          </button>` : ''}
        </div>
      </div>
      ${kpiHtml}
      <div style="display:flex;gap:8px;margin-bottom:16px;border-bottom:1px solid var(--border);padding-bottom:10px;flex-wrap:wrap;">
        <button type="button" onclick="window.wdQc.setAdvTab('team')" style="display:inline-flex;align-items:center;gap:8px;padding:9px 16px;border-radius:10px;font-weight:700;font-size:0.84rem;cursor:pointer;border:1px solid ${_advTab === 'team' ? '#1d4ed8' : 'var(--border)'};background:${_advTab === 'team' ? '#1d4ed8' : 'transparent'};color:${_advTab === 'team' ? '#fff' : 'inherit'};">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v18"></path><path d="M5 7h14"></path><path d="M3 13l2-6 2 6a2 2 0 0 1-4 0z"></path><path d="M17 13l2-6 2 6a2 2 0 0 1-4 0z"></path><path d="M8 21h8"></path></svg>
          <span>Legal Advocate Team (${_advData.advocates.length})</span>
        </button>
        <button type="button" onclick="window.wdQc.setAdvTab('requests')" style="display:inline-flex;align-items:center;gap:8px;padding:9px 16px;border-radius:10px;font-weight:700;font-size:0.84rem;cursor:pointer;border:1px solid ${_advTab === 'requests' ? '#1d4ed8' : 'var(--border)'};background:${_advTab === 'requests' ? '#1d4ed8' : 'transparent'};color:${_advTab === 'requests' ? '#fff' : 'inherit'};">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"></path><rect x="8" y="2" width="8" height="4" rx="1" ry="1"></rect><line x1="8" y1="11" x2="16" y2="11"></line><line x1="8" y1="15" x2="13" y2="15"></line></svg>
          <span>Active Verification Queue (${activeReqs.length})</span>
        </button>
        <button type="button" onclick="window.wdQc.setAdvTab('history')" style="display:inline-flex;align-items:center;gap:8px;padding:9px 16px;border-radius:10px;font-weight:700;font-size:0.84rem;cursor:pointer;border:1px solid ${_advTab === 'history' ? '#059669' : 'var(--border)'};background:${_advTab === 'history' ? '#059669' : 'transparent'};color:${_advTab === 'history' ? '#fff' : 'inherit'};">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"></path><polyline points="22 4 12 14.01 9 11.01"></polyline></svg>
          <span>Completed History (${deliveredReqs.length})</span>
        </button>
      </div>
    `;

    function renderRequestCardHtml(r, isHistoryView) {
      const pct = r.total_cases > 0 ? Math.round((r.completed_cases / r.total_cases) * 100) : 0;
      const isOpen = _expandedReqId === r.id;
      const reqDateStr = r.created_at
        ? new Date(String(r.created_at).includes('T') || String(r.created_at).endsWith('Z') ? r.created_at : r.created_at + 'Z').toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' }) + ' IST'
        : '—';
      const delivDateStr = r.delivered_at
        ? new Date(String(r.delivered_at).includes('T') || String(r.delivered_at).endsWith('Z') ? r.delivered_at : r.delivered_at + 'Z').toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' }) + ' IST'
        : '';
      const assignedPillsHtml = (r.tasks && r.tasks.length)
        ? r.tasks.map((t) => `<span class="wd-qc-adv-pill">${esc(t.advocate_name || t.advocate_email)} (${t.completed_count}/${t.assigned_count})</span>`).join(' ')
        : `<span style="font-size:0.75rem;color:#f59e0b;font-weight:700;">Unassigned</span>`;

      const slicesHtml = isOpen
        ? `<div style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border);overflow-x:auto;">
            ${(!r.tasks || !r.tasks.length)
              ? `<div style="font-size:0.82rem;color:var(--text-sub);">Not split yet. Click <strong>Auto-Split</strong> above.</div>`
              : `<table class="data-table" style="font-size:0.8rem;">
                  <thead><tr><th>Slice</th><th>Assigned Advocate</th><th>Progress</th><th>Status</th><th>Actions</th></tr></thead>
                  <tbody>
                    ${r.tasks.map((t) => `
                      <tr>
                        <td><strong>#${t.slice_index}</strong></td>
                        <td><strong>${esc(t.advocate_name)}</strong><div style="font-size:0.73rem;color:var(--text-sub);">${esc(t.advocate_email)}</div></td>
                        <td><strong>${t.completed_count} / ${t.assigned_count}</strong></td>
                        <td>${pill(t.status)}</td>
                        <td>
                          <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
                            ${r.status !== 'delivered' && qcUsers.length > 1 ? `
                              <select id="reassign-sel-${t.id}" style="padding:4px 8px;border-radius:6px;border:1px solid var(--border);font-size:0.76rem;">
                                <option value="">Reassign to...</option>
                                ${qcUsers.filter((u) => u.id !== t.advocate_user_id).map((u) => `<option value="${u.id}">${esc(u.full_name || u.email)} (${u.pending_cases} pending)</option>`).join('')}
                              </select>
                              <button type="button" class="wd-qc-btn-outline" style="padding:4px 10px;font-size:0.75rem;" onclick="window.wdQc.reassignTask(${t.id})">Move</button>
                            ` : ''}
                            ${t.status === 'submitted' && r.status !== 'delivered' ? `<button type="button" onclick="window.wdQc.reworkTask(${t.id})" style="padding:4px 10px;border-radius:6px;border:1px solid #fca5a5;color:#dc2626;background:transparent;cursor:pointer;font-size:0.75rem;font-weight:700;">Request Rework</button>` : ''}
                          </div>
                        </td>
                      </tr>`).join('')}
                  </tbody>
                </table>`}
          </div>`
        : '';

      return `
        <div class="table-card" style="padding:16px 20px;margin-bottom:14px;">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:10px;">
            <div>
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                <strong style="font-family:monospace;font-size:0.95rem;">${esc(r.request_code)}</strong>
                ${pill(r.status)}
                <span style="font-size:0.75rem;color:var(--text-sub);">${r.source_type === 'batch_screener' ? 'Batch Roster' : 'Single Search'}</span>
                <span style="font-size:0.75rem;color:var(--text-sub);">• Requested: <strong>${esc(reqDateStr)}</strong></span>
                ${delivDateStr ? `<span style="font-size:0.75rem;color:#059669;">• Delivered: <strong>${esc(delivDateStr)}</strong></span>` : ''}
              </div>
              <div style="font-weight:700;margin-top:5px;">Query: ${esc(r.search_query || 'Batch')} ${r.state_name ? `(${esc(r.state_name)}${r.district_name ? ', ' + esc(r.district_name) : ''})` : ''}</div>
              <div style="font-size:0.8rem;color:var(--text-sub);margin-top:3px;">
                Requested By: <strong>${esc(r.customer_name || r.customer_email)}</strong> (${esc(r.customer_email)}) • Company: <strong>${esc(r.customer_org_name || 'Law Professional')}</strong>
              </div>
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-top:7px;">
                <span style="font-size:0.75rem;font-weight:700;color:var(--text-sub);">Assigned To:</span>
                ${assignedPillsHtml}
              </div>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              ${r.status === 'queued' ? `<button type="button" onclick="window.wdQc.autoSplit(${r.id})" style="padding:6px 12px;border-radius:8px;border:none;background:#2563eb;color:#fff;font-weight:700;cursor:pointer;font-size:0.78rem;">⚡ Auto-Split</button>` : ''}
              ${r.status === 'pending_qa_review' ? `<button type="button" onclick="window.wdQc.approveDispatch(${r.id}, '${esc(r.request_code)}')" style="padding:6px 12px;border-radius:8px;border:none;background:#059669;color:#fff;font-weight:700;cursor:pointer;font-size:0.78rem;">✓ Approve &amp; Send to Customer</button>` : ''}
              ${isHistoryView ? `<button type="button" onclick="window.wdQc.resendReportEmail(${r.id}, '${esc(r.request_code)}', '${esc(r.customer_email)}')" style="padding:6px 12px;border-radius:8px;border:none;background:#1d4ed8;color:#fff;font-weight:700;cursor:pointer;font-size:0.78rem;">✉ Re-send PDF Email</button>` : ''}
              <button type="button" class="wd-qc-btn-outline" onclick="window.wdQc.openVerifiedReportModal(${r.id})">Preview Report</button>
              <button type="button" class="wd-qc-btn-outline" onclick="window.wdQc.toggleSlices(${r.id})">${isOpen ? 'Hide Slices ▲' : `View Slices (${(r.tasks || []).length}) ▼`}</button>
            </div>
          </div>
          <div style="margin-top:12px;">
            <div style="display:flex;justify-content:space-between;font-size:0.78rem;font-weight:700;margin-bottom:4px;">
              <span>Progress: ${r.completed_cases} / ${r.total_cases} cases (${pct}%)</span>
              <span><span style="color:#dc2626;">Confirmed: ${r.confirmed_count}</span> • <span style="color:#059669;">False Positive: ${r.false_positive_count}</span> • <span style="color:#d97706;">Inconclusive: ${r.inconclusive_count}</span></span>
            </div>
            <div style="height:8px;border-radius:999px;background:rgba(148,163,184,0.22);overflow:hidden;">
              <div style="width:${pct}%;height:100%;background:${pct === 100 ? '#10b981' : '#2563eb'};"></div>
            </div>
          </div>
          ${slicesHtml}
        </div>`;
    }

    let bodyHtml = '';
    if (_advTab === 'requests') {
      const filters = ['all', 'queued', 'assigned', 'in_progress', 'pending_qa_review'];
      const filterBar = `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px;">${filters
        .map((st) => {
          const active = _advFilter === st;
          const lbl = st === 'all' ? 'All Active' : (STATUS_META[st] ? STATUS_META[st].label : st);
          return `<button type="button" onclick="window.wdQc.setAdvFilter('${st}')" style="padding:5px 12px;border-radius:999px;font-size:0.78rem;font-weight:700;cursor:pointer;border:1px solid var(--border);background:${active ? '#1e3a8a' : 'transparent'};color:${active ? '#fff' : 'inherit'};">${esc(lbl)}</button>`;
        })
        .join('')}</div>`;

      const visibleActive = _advFilter === 'all' ? activeReqs : activeReqs.filter((r) => r.status === _advFilter);
      if (!visibleActive.length) {
        bodyHtml = filterBar + `<div class="table-card" style="padding:2rem;text-align:center;color:var(--text-sub);">All caught up! No active verification requests in this queue. <button type="button" class="wd-qc-btn-outline" style="margin-left:8px;" onclick="window.wdQc.setAdvTab('history')">View Completed History (${deliveredReqs.length}) →</button></div>`;
      } else {
        bodyHtml = filterBar + visibleActive.map((r) => renderRequestCardHtml(r, false)).join('');
      }
    } else if (_advTab === 'history') {
      const nowMs = Date.now();
      const qLow = _histSearch.trim().toLowerCase();
      const filteredHist = deliveredReqs.filter((r) => {
        if (_histRange !== 'all') {
          const ts = r.delivered_at || r.created_at;
          if (ts) {
            const ageDays = (nowMs - new Date(String(ts).includes('T') || String(ts).endsWith('Z') ? ts : ts + 'Z').getTime()) / 86400000;
            if (_histRange === 'today' && ageDays > 1) return false;
            if (_histRange === '7d' && ageDays > 7) return false;
            if (_histRange === '30d' && ageDays > 30) return false;
          }
        }
        if (!qLow) return true;
        const advNames = (r.tasks || []).map((t) => `${t.advocate_name || ''} ${t.advocate_email || ''}`).join(' ');
        const hay = `${r.request_code || ''} ${r.customer_name || ''} ${r.customer_email || ''} ${r.customer_org_name || ''} ${r.search_query || ''} ${advNames}`.toLowerCase();
        return hay.includes(qLow);
      });

      const pageSize = 20;
      const totalPages = Math.max(1, Math.ceil(filteredHist.length / pageSize));
      if (_histPage > totalPages) _histPage = totalPages;
      const pageItems = filteredHist.slice((_histPage - 1) * pageSize, _histPage * pageSize);

      const toolbarHtml = `
        <div class="table-card" style="padding:12px 16px;margin-bottom:14px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;justify-content:space-between;">
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;flex:1;min-width:240px;">
            <input type="text" id="qc-hist-search" value="${esc(_histSearch)}" oninput="window.wdQc.setHistSearch(this.value)" placeholder="Search Request ID, Company, Customer, Subject, or Advocate..."
              style="flex:1;min-width:220px;padding:7px 12px;border-radius:8px;border:1px solid var(--border);font-size:0.82rem;" />
            <select onchange="window.wdQc.setHistRange(this.value)" style="padding:7px 10px;border-radius:8px;border:1px solid var(--border);font-size:0.82rem;">
              <option value="all" ${_histRange === 'all' ? 'selected' : ''}>All Time</option>
              <option value="today" ${_histRange === 'today' ? 'selected' : ''}>Last 24 Hours</option>
              <option value="7d" ${_histRange === '7d' ? 'selected' : ''}>Last 7 Days</option>
              <option value="30d" ${_histRange === '30d' ? 'selected' : ''}>Last 30 Days</option>
            </select>
          </div>
          <div style="display:flex;gap:8px;align-items:center;">
            <span style="font-size:0.78rem;color:var(--text-sub);font-weight:700;">${filteredHist.length} delivered report(s)</span>
            <button type="button" class="wd-qc-btn-outline" onclick="window.wdQc.exportHistoryCsv()">↓ Export CSV</button>
          </div>
        </div>`;

      const pagerHtml = totalPages > 1
        ? `<div style="display:flex;justify-content:center;align-items:center;gap:10px;margin-top:12px;">
            <button type="button" class="wd-qc-btn-outline" ${_histPage <= 1 ? 'disabled' : ''} onclick="window.wdQc.setHistPage(${_histPage - 1})">← Prev</button>
            <span style="font-size:0.82rem;font-weight:700;">Page ${_histPage} of ${totalPages}</span>
            <button type="button" class="wd-qc-btn-outline" ${_histPage >= totalPages ? 'disabled' : ''} onclick="window.wdQc.setHistPage(${_histPage + 1})">Next →</button>
          </div>`
        : '';

      bodyHtml = toolbarHtml + (!pageItems.length
        ? `<div class="table-card" style="padding:2rem;text-align:center;color:var(--text-sub);">No completed verification reports match your filter.</div>`
        : pageItems.map((r) => renderRequestCardHtml(r, true)).join('') + pagerHtml);
    } else {
      // Tab 1: Legal Advocate Team table + Active Legal Verification Assignments only (zero delivered clutter)
      const recentReqsHtml = `
        <div class="table-card" style="margin-top:18px;overflow-x:auto;">
          <div style="padding:14px 18px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
            <div>
              <div style="font-size:0.98rem;font-weight:800;">Active Legal Verification Assignments (${activeReqs.length})</div>
              <div style="font-size:0.78rem;color:var(--text-sub);">Open requests currently with the legal team — completed deliveries move automatically to Completed History</div>
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <button type="button" class="wd-qc-btn-outline" onclick="window.wdQc.setAdvTab('requests')">Active Queue (${activeReqs.length}) →</button>
              <button type="button" class="wd-qc-btn-outline" onclick="window.wdQc.setAdvTab('history')">Completed History (${deliveredReqs.length})</button>
            </div>
          </div>
          ${!activeReqs.length
            ? `<div style="padding:1.5rem;text-align:center;color:var(--text-sub);font-size:0.84rem;">No active verification requests right now. All completed reports are safely archived in <strong>Completed History (${deliveredReqs.length})</strong>.</div>`
            : `<table class="data-table" style="font-size:0.81rem;">
                <thead>
                  <tr>
                    <th>Request ID</th>
                    <th>Requested By (User &amp; Company)</th>
                    <th>Date &amp; Time</th>
                    <th>Query &amp; Cases</th>
                    <th>Assigned Advocate(s)</th>
                    <th>Status</th>
                  </tr>
                </thead>
                <tbody>
                  ${activeReqs.map((r) => {
                    const dt = r.created_at
                      ? new Date(String(r.created_at).includes('T') || String(r.created_at).endsWith('Z') ? r.created_at : r.created_at + 'Z').toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' }) + ' IST'
                      : '—';
                    const advBadges = (r.tasks && r.tasks.length)
                      ? r.tasks.map((t) => `<div style="margin-bottom:4px;"><span class="wd-qc-adv-pill">${esc(t.advocate_name || t.advocate_email)} (${t.completed_count}/${t.assigned_count})</span></div>`).join('')
                      : `<span style="color:#f59e0b;font-weight:700;font-size:0.75rem;">Unassigned</span>`;
                    return `
                      <tr>
                        <td style="font-family:monospace;font-weight:700;white-space:nowrap;">${esc(r.request_code)}</td>
                        <td>
                          <strong>${esc(r.customer_name || r.customer_email)}</strong>
                          <div style="font-size:0.74rem;color:var(--text-sub);">${esc(r.customer_email)}</div>
                          <div class="wd-qc-org-label">${esc(r.customer_org_name || 'Law Professional')}</div>
                        </td>
                        <td style="white-space:nowrap;font-size:0.78rem;color:var(--text-sub);">${esc(dt)}</td>
                        <td>
                          <strong>${esc(r.search_query || 'Batch')}</strong>
                          <div style="font-size:0.74rem;color:var(--text-sub);">${r.completed_cases} / ${r.total_cases} verified</div>
                        </td>
                        <td>${advBadges}</td>
                        <td style="white-space:nowrap;">${pill(r.status)}</td>
                      </tr>`;
                  }).join('')}
                </tbody>
              </table>`}
        </div>`;

      bodyHtml = `
        <div class="table-card" style="overflow-x:auto;">
          ${!_advData.advocates.length
            ? `<div style="padding:2rem;text-align:center;color:var(--text-sub);">No internal Legal QC Advocates added yet. Click <strong>+ Add Advocate</strong> to create your team.</div>`
            : `<table class="data-table">
                <thead><tr><th>Advocate</th><th>Role</th><th>Availability</th><th>Active Slices</th><th>Pending Cases</th><th>Verified Cases</th><th>Actions</th></tr></thead>
                <tbody>
                  ${_advData.advocates.map((a) => `
                    <tr>
                      <td><strong>${esc(a.full_name || '—')}</strong><div style="font-size:0.75rem;color:var(--text-sub);">${esc(a.email)}</div></td>
                      <td>${rolePill(a.role)}</td>
                      <td>
                        <button type="button" onclick="window.wdQc.toggleAvailability(${a.id}, ${!a.is_available})" style="padding:4px 10px;border-radius:999px;font-size:0.75rem;font-weight:700;cursor:pointer;border:1px solid ${a.is_available ? '#10b981' : '#f59e0b'};color:${a.is_available ? '#059669' : '#b45309'};background:transparent;">
                          ${a.is_available ? '● Available' : '○ On Leave'}
                        </button>
                      </td>
                      <td><strong>${a.active_tasks || 0}</strong></td>
                      <td style="font-weight:700;color:${(a.pending_cases || 0) > 0 ? '#d97706' : 'inherit'};">${a.pending_cases || 0}</td>
                      <td style="font-weight:700;color:#059669;">${a.completed_cases || 0}</td>
                      <td>${isSuperAdmin ? `<button type="button" onclick="window.wdQc.deleteAdvocate(${a.id}, '${esc(a.email)}')" style="padding:4px 10px;border-radius:6px;border:1px solid #fca5a5;color:#dc2626;background:transparent;cursor:pointer;font-size:0.75rem;font-weight:700;">Remove</button>` : '—'}</td>
                    </tr>`).join('')}
                </tbody>
              </table>`}
        </div>` + recentReqsHtml;
    }

    root.innerHTML = headerHtml + bodyHtml;
  }

  // ═══════════════════════════════════════════════════════════════════════════
  // 2. QC ADVOCATE WORKBENCH (qc_advocate_user, qc_advocate_admin, super_admin)
  // ═══════════════════════════════════════════════════════════════════════════
  let _wbTasks = [];
  let _wbActiveTask = null;
  let _wbItems = [];

  async function loadQcWorkbench() {
    const root = document.getElementById('qc-workbench-section');
    if (!root) return;
    _wbActiveTask = null;
    root.innerHTML = `<div class="table-card" style="padding:2rem;text-align:center;color:var(--text-sub);">Loading assigned legal verification tasks...</div>`;
    try {
      const res = await qcApi('/api/qc/workbench/tasks');
      _wbTasks = res.tasks || [];
      renderQcWorkbench();
    } catch (err) {
      root.innerHTML = `<div class="table-card" style="padding:1.5rem;color:#dc2626;font-weight:600;">Error: ${esc(err.message)}</div>`;
    }
  }

  async function openWbTask(taskId) {
    const root = document.getElementById('qc-workbench-section');
    if (!root) return;
    root.innerHTML = `<div class="table-card" style="padding:2rem;text-align:center;color:var(--text-sub);">Loading case records for slice...</div>`;
    try {
      const res = await qcApi(`/api/qc/workbench/tasks/${taskId}/items`);
      _wbActiveTask = res.task;
      _wbItems = res.items || [];
      renderQcWorkbench();
    } catch (err) {
      showToast(err.message, 'error');
      loadQcWorkbench();
    }
  }

  function renderQcWorkbench() {
    const root = document.getElementById('qc-workbench-section');
    if (!root) return;

    if (!_wbActiveTask) {
      const activeSlices = _wbTasks.filter((t) => t.status !== 'submitted' && t.status !== 'approved');
      const completedSlices = _wbTasks.filter((t) => t.status === 'submitted' || t.status === 'approved');
      const listToShow = _wbTab === 'completed' ? completedSlices : activeSlices;

      root.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:14px;">
          <div>
            <h2 style="margin:0;font-size:1.35rem;font-weight:800;">Legal QC Advocate Workbench</h2>
            <p style="margin:4px 0 0;font-size:0.84rem;color:var(--text-sub);">Cross-verify your active court record slices and review your completed submission history.</p>
          </div>
          <button type="button" class="wd-qc-btn-outline" style="padding:8px 14px;border-radius:10px;" onclick="window.wdQc.loadQcWorkbench()">↻ Refresh Tasks</button>
        </div>
        <div style="display:flex;gap:8px;margin-bottom:14px;flex-wrap:wrap;">
          <button type="button" onclick="window.wdQc.setWbTab('active')" style="padding:8px 15px;border-radius:10px;font-weight:700;font-size:0.82rem;cursor:pointer;border:1px solid ${_wbTab === 'active' ? '#1d4ed8' : 'var(--border)'};background:${_wbTab === 'active' ? '#1d4ed8' : 'transparent'};color:${_wbTab === 'active' ? '#fff' : 'inherit'};">My Active Slices (${activeSlices.length})</button>
          <button type="button" onclick="window.wdQc.setWbTab('completed')" style="padding:8px 15px;border-radius:10px;font-weight:700;font-size:0.82rem;cursor:pointer;border:1px solid ${_wbTab === 'completed' ? '#059669' : 'var(--border)'};background:${_wbTab === 'completed' ? '#059669' : 'transparent'};color:${_wbTab === 'completed' ? '#fff' : 'inherit'};">Completed History (${completedSlices.length})</button>
        </div>
        <div class="table-card" style="overflow-x:auto;">
          ${!listToShow.length
            ? `<div style="padding:2rem;text-align:center;color:var(--text-sub);">${_wbTab === 'completed' ? 'No completed slices yet.' : 'All caught up! No pending verification slices assigned to you right now.'}</div>`
            : `<table class="data-table">
                <thead><tr><th>Request Code</th><th>Subject / Query</th><th>Slice</th><th>Progress</th><th>Status</th><th>Action</th></tr></thead>
                <tbody>
                  ${listToShow.map((t) => `
                    <tr>
                      <td style="font-family:monospace;font-weight:700;">${esc(t.request_code)}</td>
                      <td>
                        <strong>${esc(t.search_query || 'Batch')}</strong>
                        <div style="font-size:0.74rem;color:var(--text-sub);">${esc(t.state_name || 'All States')} • ${esc(t.customer_org_name || t.customer_name || '')}</div>
                        ${t.rework_notes ? `<div style="font-size:0.74rem;color:#dc2626;font-weight:700;margin-top:2px;">Rework: ${esc(t.rework_notes)}</div>` : ''}
                      </td>
                      <td><strong>#${t.slice_index}</strong></td>
                      <td><strong>${t.completed_count} / ${t.assigned_count}</strong></td>
                      <td>${pill(t.status)}</td>
                      <td><button type="button" onclick="window.wdQc.openWbTask(${t.id})" style="padding:6px 14px;border-radius:8px;border:none;background:${t.status === 'submitted' || t.status === 'approved' ? '#475569' : '#2563eb'};color:#fff;font-weight:700;cursor:pointer;font-size:0.78rem;">${t.status === 'submitted' || t.status === 'approved' ? 'View Slice' : 'Verify Cases →'}</button></td>
                    </tr>`).join('')}
                </tbody>
              </table>`}
        </div>`;
      return;
    }

    const pendingCnt = _wbItems.filter((i) => !i.verdict || i.verdict === 'pending').length;
    const clues = _wbActiveTask.clues || {};
    const clueText = Object.entries(clues).filter(([, v]) => v).map(([k, v]) => `${k.replace('_', ' ')}: ${v}`).join(' • ');

    root.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:14px;">
        <div>
          <div style="font-size:0.74rem;font-weight:800;color:#2563eb;">${esc(_wbActiveTask.request_code)} — SLICE #${_wbActiveTask.slice_index}</div>
          <h2 style="margin:2px 0 0;font-size:1.25rem;font-weight:800;">${esc(_wbActiveTask.search_query || 'Batch')} ${_wbActiveTask.state_name ? `(${esc(_wbActiveTask.state_name)})` : ''}</h2>
          ${clueText ? `<div style="font-size:0.8rem;color:var(--text-sub);margin-top:4px;"><strong>Customer Clues:</strong> ${esc(clueText)}</div>` : ''}
        </div>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
          <span style="font-size:0.82rem;font-weight:700;color:${pendingCnt === 0 ? '#059669' : '#d97706'};">${pendingCnt === 0 ? 'All cases verified!' : `${pendingCnt} pending`}</span>
          <button type="button" onclick="window.wdQc.submitWbSlice(${_wbActiveTask.id})" ${pendingCnt > 0 || _wbActiveTask.status === 'approved' ? 'disabled' : ''} style="padding:8px 16px;border-radius:10px;border:none;background:${pendingCnt === 0 ? '#059669' : '#94a3b8'};color:#fff;font-weight:700;cursor:${pendingCnt === 0 ? 'pointer' : 'not-allowed'};">✓ Submit Slice for QA Review</button>
          <button type="button" onclick="window.wdQc.loadQcWorkbench()" style="padding:8px 14px;border-radius:10px;border:1px solid var(--border);background:transparent;cursor:pointer;font-weight:700;">← Back</button>
        </div>
      </div>

      ${_wbActiveTask.status !== 'approved' ? `
        <div class="table-card" style="padding:12px 16px;margin-bottom:14px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
          <strong style="font-size:0.8rem;">Bulk Action:</strong>
          <select id="wb-bulk-verdict" style="padding:6px 10px;border-radius:8px;border:1px solid var(--border);font-size:0.8rem;">
            <option value="false_positive">🟢 False Positive (Ruled Out)</option>
            <option value="confirmed_match">🔴 Confirmed Match</option>
            <option value="inconclusive">🟡 Inconclusive</option>
          </select>
          <select id="wb-bulk-basis" style="padding:6px 10px;border-radius:8px;border:1px solid var(--border);font-size:0.8rem;">
            ${BASIS_OPTIONS.map(([v, l]) => `<option value="${v}">${esc(l)}</option>`).join('')}
          </select>
          <input id="wb-bulk-remarks" type="text" placeholder="Bulk remarks (optional)" style="flex:1;min-width:160px;padding:6px 10px;border-radius:8px;border:1px solid var(--border);font-size:0.8rem;" />
          <button type="button" onclick="window.wdQc.applyBulkVerdict(${_wbActiveTask.id})" style="padding:6px 14px;border-radius:8px;border:none;background:#1e3a8a;color:#fff;font-weight:700;cursor:pointer;font-size:0.8rem;">Apply to Checked</button>
        </div>` : ''}

      <div class="table-card" style="overflow-x:auto;">
        <table class="data-table" style="font-size:0.8rem;">
          <thead>
            <tr>
              <th style="width:28px;"><input type="checkbox" onchange="window.wdQc.toggleAllWb(this.checked)" /></th>
              <th>Party / Subject</th>
              <th>CNR &amp; Court</th>
              <th>Verdict</th>
              <th>Basis &amp; Legal Remarks</th>
            </tr>
          </thead>
          <tbody>
            ${_wbItems.map((it) => `
              <tr>
                <td><input type="checkbox" class="wb-item-chk" value="${it.id}" /></td>
                <td><strong>${esc(it.party_name || 'N/A')}</strong><div style="font-size:0.73rem;color:var(--text-sub);">Searched: ${esc(it.subject_name || '')} ${it.similarity_score != null ? `• ${Math.round(it.similarity_score)}%` : ''}</div></td>
                <td><div style="font-family:monospace;font-size:0.75rem;">${esc(it.cnr || it.case_number || '—')}</div><div style="font-size:0.73rem;color:var(--text-sub);">${esc(it.court_name || '—')} ${it.state_name ? `(${esc(it.state_name)})` : ''}</div></td>
                <td>
                  <select id="wb-v-${it.id}" onchange="window.wdQc.saveWbItem(${it.id})" style="padding:5px 8px;border-radius:8px;border:1px solid var(--border);font-weight:700;font-size:0.78rem;">
                    <option value="pending" ${it.verdict === 'pending' ? 'selected' : ''}>⏳ Pending</option>
                    <option value="confirmed_match" ${it.verdict === 'confirmed_match' ? 'selected' : ''}>🔴 Confirmed Match</option>
                    <option value="false_positive" ${it.verdict === 'false_positive' ? 'selected' : ''}>🟢 False Positive</option>
                    <option value="inconclusive" ${it.verdict === 'inconclusive' ? 'selected' : ''}>🟡 Inconclusive</option>
                  </select>
                </td>
                <td>
                  <div style="display:flex;flex-direction:column;gap:4px;">
                    <select id="wb-b-${it.id}" onchange="window.wdQc.saveWbItem(${it.id})" style="padding:4px 8px;border-radius:6px;border:1px solid var(--border);font-size:0.75rem;">
                      ${BASIS_OPTIONS.map(([v, l]) => `<option value="${v}" ${it.verification_basis === v ? 'selected' : ''}>${esc(l)}</option>`).join('')}
                    </select>
                    <div style="display:flex;gap:4px;">
                      <input id="wb-r-${it.id}" type="text" value="${esc(it.advocate_remarks || '')}" placeholder="Advocate verification note..." style="flex:1;padding:4px 8px;border-radius:6px;border:1px solid var(--border);font-size:0.75rem;" />
                      <button type="button" onclick="window.wdQc.saveWbItem(${it.id})" style="padding:4px 10px;border-radius:6px;border:1px solid var(--border);background:transparent;cursor:pointer;font-size:0.73rem;font-weight:700;">Save</button>
                    </div>
                  </div>
                </td>
              </tr>`).join('')}
          </tbody>
        </table>
      </div>`;
  }

  // ═══════════════════════════════════════════════════════════════════════════
  // 3. CUSTOMER — MY VERIFICATION REQUESTS
  // ═══════════════════════════════════════════════════════════════════════════
  async function loadMyVerifications() {
    const root = document.getElementById('verifications-console-section');
    if (!root) return;
    root.innerHTML = `<div class="table-card" style="padding:2rem;text-align:center;color:var(--text-sub);">Loading your legal verification requests...</div>`;
    try {
      const res = await qcApi('/api/qc/my-requests');
      const reqs = res.requests || [];
      root.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:16px;">
          <div>
            <h2 style="margin:0;font-size:1.35rem;font-weight:800;">My Legal Verification Requests</h2>
            <p style="margin:4px 0 0;font-size:0.84rem;color:var(--text-sub);">Track court records sent to our Advocate QC Team and view/download your verified legal reports once ready.</p>
          </div>
          <button type="button" onclick="window.wdQc.loadMyVerifications()" style="padding:8px 14px;border-radius:10px;border:1px solid var(--border);background:transparent;cursor:pointer;font-weight:700;">↻ Refresh</button>
        </div>
        ${!reqs.length
          ? `<div class="table-card" style="padding:2.5rem;text-align:center;"><h3 style="margin-top:0;">No Verification Requests Yet</h3><p style="color:var(--text-sub);">Run a search and click <strong>Yes — Verify with Legal Team</strong> at the bottom of results to submit records for cross-verification.</p><a href="/app" style="display:inline-block;padding:9px 18px;border-radius:10px;background:#2563eb;color:#fff;text-decoration:none;font-weight:700;">Go to Interactive Search</a></div>`
          : reqs.map((r) => {
              const pct = r.total_cases > 0 ? Math.round((r.completed_cases / r.total_cases) * 100) : 0;
              return `
                <div class="table-card" style="padding:16px 20px;margin-bottom:14px;">
                  <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
                    <div>
                      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                        <strong style="font-family:monospace;">${esc(r.request_code)}</strong>
                        ${pill(r.status)}
                      </div>
                      <div style="font-weight:700;margin-top:4px;">${esc(r.search_query || 'Batch Verification')} ${r.state_name ? `(${esc(r.state_name)})` : ''}</div>
                      <div style="font-size:0.78rem;color:var(--text-sub);">${r.total_cases} potential court record(s)</div>
                    </div>
                    ${r.status === 'delivered'
                      ? `<button type="button" onclick="window.wdQc.openVerifiedReportModal(${r.id})" style="padding:8px 16px;border-radius:10px;border:none;background:#059669;color:#fff;font-weight:700;cursor:pointer;">✓ View / Print Verified Report</button>`
                      : `<span style="font-size:0.82rem;font-weight:700;color:var(--text-sub);">Legal team verifying (${pct}%)...</span>`}
                  </div>
                  <div style="margin-top:10px;height:7px;border-radius:999px;background:rgba(148,163,184,0.22);overflow:hidden;">
                    <div style="width:${pct}%;height:100%;background:${r.status === 'delivered' ? '#10b981' : '#2563eb'};"></div>
                  </div>
                  ${r.status === 'delivered' ? `<div style="margin-top:8px;font-size:0.82rem;font-weight:700;"><span style="color:#dc2626;">Confirmed: ${r.confirmed_count}</span> • <span style="color:#059669;">False Positives Ruled Out: ${r.false_positive_count}</span> • <span style="color:#d97706;">Inconclusive: ${r.inconclusive_count}</span></div>` : ''}
                </div>`;
            }).join('')}`;
    } catch (err) {
      root.innerHTML = `<div class="table-card" style="padding:1.5rem;color:#dc2626;font-weight:600;">Error: ${esc(err.message)}</div>`;
    }
  }

  // ═══════════════════════════════════════════════════════════════════════════
  // 4. VERIFIED REPORT MODAL + ADD ADVOCATE MODAL
  // ═══════════════════════════════════════════════════════════════════════════
  function showOverlay(html) {
    let el = document.getElementById('wd-qc-dynamic-modal');
    if (!el) {
      el = document.createElement('div');
      el.id = 'wd-qc-dynamic-modal';
      el.style.cssText = 'position:fixed;inset:0;background:rgba(15,23,42,0.65);z-index:9999;display:flex;align-items:center;justify-content:center;padding:16px;overflow-y:auto;';
      document.body.appendChild(el);
    }
    el.innerHTML = html;
    el.style.display = 'flex';
  }

  function closeOverlay() {
    const el = document.getElementById('wd-qc-dynamic-modal');
    if (el) el.style.display = 'none';
  }

  let _toastTimer = null;
  function showToast(message, type) {
    const kind = type || 'success';
    let el = document.getElementById('wd-qc-toast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'wd-qc-toast';
      el.style.cssText = 'position:fixed;top:20px;right:24px;z-index:10050;max-width:440px;padding:13px 18px;border-radius:12px;box-shadow:0 14px 36px rgba(15,23,42,0.22);display:flex;align-items:center;gap:10px;font-size:0.85rem;font-weight:700;transition:opacity 0.25s ease;';
      document.body.appendChild(el);
    }
    const palette = kind === 'error'
      ? { bg: '#fef2f2', border: '#fca5a5', color: '#b91c1c', icon: '✕' }
      : kind === 'info'
        ? { bg: '#eff6ff', border: '#93c5fd', color: '#1d4ed8', icon: 'ℹ' }
        : { bg: '#ecfdf5', border: '#6ee7b7', color: '#065f46', icon: '✓' };
    el.style.background = palette.bg;
    el.style.border = `1.5px solid ${palette.border}`;
    el.style.color = palette.color;
    el.style.opacity = '1';
    el.style.display = 'flex';
    el.innerHTML = `<span style="font-size:1rem;font-weight:900;">${palette.icon}</span><span style="flex:1;line-height:1.4;">${esc(message)}</span><button type="button" onclick="this.parentElement.style.display='none'" style="background:none;border:none;color:inherit;font-size:1.1rem;cursor:pointer;padding:0 2px;line-height:1;">&times;</button>`;
    if (_toastTimer) clearTimeout(_toastTimer);
    _toastTimer = setTimeout(() => {
      el.style.opacity = '0';
      setTimeout(() => { el.style.display = 'none'; }, 250);
    }, 4800);
  }

  let _confirmCb = null;
  function showConfirmModal(opts) {
    _confirmCb = opts.onConfirm || null;
    showOverlay(`
      <div style="background:var(--bg-card,#fff);color:var(--text-main,#0f172a);border-radius:14px;max-width:440px;width:100%;padding:22px;box-shadow:0 20px 60px rgba(0,0,0,0.3);">
        <h3 style="margin:0 0 8px;font-size:1.12rem;font-weight:800;">${esc(opts.title || 'Confirm Action')}</h3>
        <p style="margin:0 0 18px;font-size:0.84rem;color:var(--text-sub,#475569);line-height:1.5;">${esc(opts.message || '')}</p>
        <div style="display:flex;justify-content:flex-end;gap:8px;">
          <button type="button" onclick="window.wdQc.closeOverlay()" style="padding:8px 14px;border-radius:8px;border:1px solid #cbd5e1;background:#f8fafc;color:#334155;cursor:pointer;font-weight:700;">Cancel</button>
          <button type="button" onclick="window.wdQc._runConfirm()" style="padding:8px 16px;border-radius:8px;border:none;background:${opts.confirmColor || '#1d4ed8'};color:#fff;cursor:pointer;font-weight:700;">${esc(opts.confirmLabel || 'Confirm')}</button>
        </div>
      </div>`);
  }

  let _promptCb = null;
  let _promptRequired = false;
  function showPromptModal(opts) {
    _promptCb = opts.onSubmit || null;
    _promptRequired = !!opts.required;
    showOverlay(`
      <div style="background:var(--bg-card,#fff);color:var(--text-main,#0f172a);border-radius:14px;max-width:480px;width:100%;padding:22px;box-shadow:0 20px 60px rgba(0,0,0,0.3);">
        <h3 style="margin:0 0 6px;font-size:1.12rem;font-weight:800;">${esc(opts.title || 'Enter Details')}</h3>
        ${opts.subtitle ? `<p style="margin:0 0 12px;font-size:0.82rem;color:var(--text-sub,#475569);line-height:1.45;">${esc(opts.subtitle)}</p>` : ''}
        <textarea id="wd-qc-prompt-input" rows="3" placeholder="${esc(opts.placeholder || '')}" style="width:100%;box-sizing:border-box;padding:10px 12px;border-radius:8px;border:1px solid #cbd5e1;font-size:0.84rem;font-family:inherit;margin-bottom:14px;"></textarea>
        <div style="display:flex;justify-content:flex-end;gap:8px;">
          <button type="button" onclick="window.wdQc.closeOverlay()" style="padding:8px 14px;border-radius:8px;border:1px solid #cbd5e1;background:#f8fafc;color:#334155;cursor:pointer;font-weight:700;">Cancel</button>
          <button type="button" onclick="window.wdQc._runPrompt()" style="padding:8px 16px;border-radius:8px;border:none;background:${opts.confirmColor || '#059669'};color:#fff;cursor:pointer;font-weight:700;">${esc(opts.confirmLabel || 'Submit')}</button>
        </div>
      </div>`);
    setTimeout(() => { document.getElementById('wd-qc-prompt-input')?.focus(); }, 30);
  }

  async function openVerifiedReportModal(reqId) {
    try {
      const res = await qcApi(`/api/qc/requests/${reqId}/report`);
      const rep = res.report;
      const s = rep.summary || {};
      showOverlay(`
        <div style="background:#fff;color:#0f172a;border-radius:14px;max-width:920px;width:100%;max-height:90vh;overflow-y:auto;padding:24px;box-shadow:0 20px 60px rgba(0,0,0,0.3);">
          <div style="display:flex;justify-content:space-between;align-items:center;border-bottom:2px solid #e2e8f0;padding-bottom:12px;margin-bottom:14px;">
            <div>
              <div style="font-size:0.74rem;font-weight:800;color:#059669;letter-spacing:0.8px;">✓ WATCH DOG AI — LEGAL QC VERIFIED REPORT</div>
              <h3 style="margin:4px 0 0;font-size:1.2rem;">${esc(rep.query)} ${rep.state ? `(${esc(rep.state)})` : ''} — <code>${esc(rep.reportId)}</code></h3>
            </div>
            <div style="display:flex;gap:8px;">
              <button type="button" onclick="window.print()" style="padding:7px 14px;border-radius:8px;border:none;background:#2563eb;color:#fff;font-weight:700;cursor:pointer;">Print / Save PDF</button>
              <button type="button" onclick="window.wdQc.closeOverlay()" style="padding:7px 14px;border-radius:8px;border:1px solid #cbd5e1;background:#fff;color:#0f172a;font-weight:700;cursor:pointer;">Close</button>
            </div>
          </div>
          <div style="padding:12px 14px;border-radius:10px;background:#ecfdf5;border:1px solid #10b981;margin-bottom:14px;font-size:0.85rem;font-weight:700;color:#065f46;">
            Total Screened: ${s.total || 0} &nbsp;|&nbsp; <span style="color:#b91c1c;">Confirmed Matches: ${s.confirmed || 0}</span> &nbsp;|&nbsp; <span style="color:#15803d;">False Positives Ruled Out: ${s.false_positive || 0}</span> &nbsp;|&nbsp; <span style="color:#b45309;">Inconclusive: ${s.inconclusive || 0}</span>
            ${rep.adminQaNotes ? `<div style="margin-top:6px;font-weight:500;"><strong>Legal QC Head Notes:</strong> ${esc(rep.adminQaNotes)}</div>` : ''}
          </div>
          <table style="width:100%;border-collapse:collapse;font-size:0.78rem;">
            <thead><tr style="background:#eff6ff;text-align:left;"><th style="padding:7px;border:1px solid #cbd5e1;">#</th><th style="padding:7px;border:1px solid #cbd5e1;">Party</th><th style="padding:7px;border:1px solid #cbd5e1;">CNR / Case</th><th style="padding:7px;border:1px solid #cbd5e1;">Court</th><th style="padding:7px;border:1px solid #cbd5e1;">QC Verdict</th><th style="padding:7px;border:1px solid #cbd5e1;">Advocate Remarks</th></tr></thead>
            <tbody>
              ${(rep.courts || []).slice(0, 200).map((c, idx) => `
                <tr>
                  <td style="padding:6px;border:1px solid #e2e8f0;">${idx + 1}</td>
                  <td style="padding:6px;border:1px solid #e2e8f0;font-weight:600;">${esc(c.party_name || 'N/A')}</td>
                  <td style="padding:6px;border:1px solid #e2e8f0;font-family:monospace;">${esc(c.cnr || c.case_number || '—')}</td>
                  <td style="padding:6px;border:1px solid #e2e8f0;">${esc(c.court_name || '—')}</td>
                  <td style="padding:6px;border:1px solid #e2e8f0;font-weight:800;color:${c.verdict === 'confirmed_match' ? '#b91c1c' : c.verdict === 'false_positive' ? '#15803d' : '#b45309'};">${esc((c.verdict || 'pending').replace('_', ' ').toUpperCase())}</td>
                  <td style="padding:6px;border:1px solid #e2e8f0;">${esc(c.advocate_remarks || c.verification_basis || '—')}</td>
                </tr>`).join('')}
            </tbody>
          </table>
        </div>`);
    } catch (err) {
      showToast(err.message, 'error');
    }
  }

  function openAddAdvocateModal() {
    showOverlay(`
      <div style="background:var(--bg-card,#fff);color:var(--text-main,#0f172a);border-radius:14px;max-width:460px;width:100%;padding:22px;box-shadow:0 20px 60px rgba(0,0,0,0.3);">
        <h3 style="margin:0 0 6px;font-size:1.15rem;font-weight:800;">Add Internal Legal QC Advocate</h3>
        <p style="margin:0 0 14px;font-size:0.8rem;color:var(--text-sub,#64748b);">Belongs strictly to Watch Dog AI Super Admin Legal QC team.</p>
        <div style="display:flex;flex-direction:column;gap:10px;">
          <input id="qc-new-name" type="text" placeholder="Full Name *" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border,#cbd5e1);" />
          <input id="qc-new-email" type="email" placeholder="Email Address *" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border,#cbd5e1);" />
          <input id="qc-new-pass" type="password" placeholder="Password (min 6 chars) *" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border,#cbd5e1);" />
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
            <div>
              <label style="display:block;font-size:0.74rem;font-weight:700;color:var(--text-sub,#475569);margin-bottom:4px;">Advocate Role *</label>
              <select id="qc-new-role" style="width:100%;padding:9px 12px;border-radius:8px;border:1px solid var(--border,#cbd5e1);">
                <option value="qc_advocate_user">QC Advocate User (Verifier)</option>
                <option value="qc_advocate_admin">QC Advocate Admin (Team Head)</option>
              </select>
            </div>
            <div>
              <label style="display:block;font-size:0.74rem;font-weight:700;color:var(--text-sub,#475569);margin-bottom:4px;">Daily Case Capacity (cases/day)</label>
              <input id="qc-new-cap" type="number" value="150" min="10" max="5000" placeholder="e.g. 150" style="width:100%;box-sizing:border-box;padding:9px 12px;border-radius:8px;border:1px solid var(--border,#cbd5e1);" />
            </div>
          </div>
          <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:6px;">
            <button type="button" onclick="window.wdQc.closeOverlay()" style="padding:8px 14px;border-radius:8px;border:1px solid #cbd5e1;background:#f8fafc;color:#334155;cursor:pointer;font-weight:700;">Cancel</button>
            <button type="button" onclick="window.wdQc.submitAddAdvocate()" style="padding:8px 16px;border-radius:8px;border:none;background:#2563eb;color:#fff;cursor:pointer;font-weight:700;">Create Advocate</button>
          </div>
        </div>
      </div>`);
  }

  // ═══════════════════════════════════════════════════════════════════════════
  // 5. SEARCH RESULTS BOTTOM VERIFICATION GATE (index.html)
  // ═══════════════════════════════════════════════════════════════════════════
  function collectCurrentSearchCases(preferSelectedOnly) {
    // 1. Decode lossless full eCourts records from .record-checkbox[data-record]
    const checkedBoxes = document.querySelectorAll('#results .record-checkbox:checked');
    const allBoxes = document.querySelectorAll('#results .record-checkbox');
    const boxesToUse = (checkedBoxes.length > 0 || preferSelectedOnly) ? checkedBoxes : allBoxes;
    if (boxesToUse.length > 0) {
      const list = [];
      boxesToUse.forEach((cb) => {
        try {
          const raw = cb.getAttribute('data-record');
          if (raw) {
            const parsed = JSON.parse(decodeURIComponent(raw));
            if (parsed) list.push(parsed);
          }
        } catch (_) {}
      });
      if (list.length > 0) return list;
    }

    if (Array.isArray(window.allSearchResults) && window.allSearchResults.length > 0) {
      return window.allSearchResults;
    }
    if (Array.isArray(window.currentResults) && window.currentResults.length > 0) {
      return window.currentResults;
    }

    // 2. Fallback: extract visible .card elements from #results DOM (skip locked preview cards)
    const cards = document.querySelectorAll('#results .card, #results .result-card, #results .case-card');
    const list = [];
    const qName = (document.getElementById('nameInput')?.value || document.getElementById('searchInput')?.value || 'Searched Subject').trim();
    cards.forEach((el, idx) => {
      if (el.querySelector('.rc-lock-pill')) return; // skip locked unpurchased preview
      const titleEl = el.querySelector('.card-party-title, .party-name, .case-title, h4, h3, strong');
      const cnrEl = el.querySelector('.cnr-badge');
      list.push({
        subject_name: qName,
        party_name: titleEl ? titleEl.innerText.trim() : `Matched Record #${idx + 1}`,
        cnr: cnrEl ? cnrEl.innerText.trim() : (el.getAttribute('data-cnr') || ''),
        state_name: (document.getElementById('stateInput')?.value || document.getElementById('stateFilter')?.value || ''),
        district_name: (document.getElementById('districtInput')?.value || document.getElementById('districtFilter')?.value || ''),
      });
    });
    return list;
  }

  function renderSearchVerificationGate() {
    const slot = document.getElementById('qc-verification-gate-slot');
    if (!slot) return;
    const cases = collectCurrentSearchCases(false);
    if (!cases.length) {
      slot.innerHTML = '';
      return;
    }
    slot.innerHTML = `
      <div style="margin:12px 0 14px;padding:12px 16px;border-radius:12px;border:1px solid #f59e0b;border-left:4px solid #f59e0b;background:linear-gradient(90deg,rgba(245,158,11,0.10),rgba(37,99,235,0.04));display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;min-width:240px;flex:1;">
          <span style="display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:999px;background:#fef3c7;color:#b45309;border:1px solid #f59e0b;font-size:0.7rem;font-weight:800;letter-spacing:0.4px;white-space:nowrap;">
            POTENTIAL NAME MATCH
          </span>
          <span style="font-size:0.83rem;font-weight:600;color:var(--text-main,#0f172a);">
            <strong>${cases.length} potential match${cases.length === 1 ? '' : 'es'}</strong> — common names may belong to different individuals. Verify with our Legal Team?
          </span>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
          <button type="button" onclick="window.wdQc.openYesGateModal()" style="display:inline-flex;align-items:center;gap:6px;padding:7px 14px;border-radius:8px;border:none;background:#059669;color:#fff;font-size:0.8rem;font-weight:700;cursor:pointer;white-space:nowrap;">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"></path><path d="M9 12l2 2 4-4"></path></svg>
            <span>Verify All with Legal Team</span>
          </button>
          <button type="button" onclick="window.wdQc.openNoGateModal()" style="padding:7px 13px;border-radius:8px;border:1px solid #f59e0b;background:#fffbeb;color:#b45309;font-size:0.8rem;font-weight:700;cursor:pointer;white-space:nowrap;">
            Report at Own Risk
          </button>
        </div>
      </div>`;
  }

  function collectBatchScreenerCases() {
    const data = window._lastScreenerData;
    if (!data) return [];
    const rows = data.results || data.matches || data.data || [];
    const out = [];
    rows.forEach((r) => {
      const subj = r.query_name || r.name || r.entity_name || r.query || 'Batch Subject';
      const inner = Array.isArray(r.matches) ? r.matches : Array.isArray(r.records) ? r.records : [];
      if (inner.length > 0) {
        inner.forEach((m) => {
          out.push(
            Object.assign({}, m, {
              subject_name: subj,
              similarity_score: m.similarity_score != null ? m.similarity_score : (m.similarity != null ? m.similarity : (m.confidence != null ? m.confidence : null)),
              candidate_pan: r.pan || '',
              candidate_address: r.address || '',
              candidate_father_name: r.father_name || '',
              candidate_age: r.age != null ? r.age : '',
              candidate_pin_code: r.pin_code || '',
            })
          );
        });
      }
    });
    return out;
  }

  function renderBatchVerificationRibbon(data) {
    const slot = document.getElementById('qc-batch-gate-slot');
    if (!slot) return;
    const batchCases = collectBatchScreenerCases();
    if (!batchCases.length) {
      slot.innerHTML = '';
      return;
    }
    const candidateCount = new Set(batchCases.map((c) => c.subject_name || '')).size;
    const courtLabel = String((data && data.court_type) || 'all').toUpperCase();

    slot.innerHTML = `
      <div style="margin:14px 0;padding:12px 16px;border-radius:12px;border:1px solid #f59e0b;border-left:4px solid #f59e0b;background:linear-gradient(90deg,rgba(245,158,11,0.10),rgba(37,99,235,0.04));display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;min-width:240px;flex:1;">
          <span style="padding:3px 9px;border-radius:999px;background:#fef3c7;color:#b45309;border:1px solid #f59e0b;font-size:0.7rem;font-weight:800;white-space:nowrap;">
            POTENTIAL NAME MATCH — BATCH VERIFICATION
          </span>
          <span style="font-size:0.83rem;font-weight:600;color:var(--text-main,#0f172a);">
            <strong>${batchCases.length} matched court record${batchCases.length === 1 ? '' : 's'}</strong> across <strong>${candidateCount} candidate${candidateCount === 1 ? '' : 's'}</strong> (Court: ${esc(courtLabel)}) — auto-split across our Legal Advocate Team for cross-verification?
          </span>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
          <button type="button" onclick="window.wdQc.submitBatchToLegalTeam()" style="display:inline-flex;align-items:center;gap:6px;padding:8px 15px;border-radius:8px;border:none;background:#059669;color:#fff;font-size:0.81rem;font-weight:700;cursor:pointer;white-space:nowrap;">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"></path><path d="M9 12l2 2 4-4"></path></svg>
            <span>Verify All ${batchCases.length} Matches with Legal Team</span>
          </button>
          <button type="button" onclick="window.wdQc.openBatchNoGateModal()" style="padding:8px 13px;border-radius:8px;border:1px solid #f59e0b;background:#fffbeb;color:#b45309;font-size:0.81rem;font-weight:700;cursor:pointer;white-space:nowrap;">
            Report at Own Risk
          </button>
        </div>
      </div>`;
  }

  function initSearchGateObserver() {
    const resultsEl = document.getElementById('results');
    if (resultsEl) {
      const obs = new MutationObserver(() => {
        renderSearchVerificationGate();
      });
      obs.observe(resultsEl, { childList: true });
    }
    initNotificationBell();
  }

  // ═══════════════════════════════════════════════════════════════════════════
  // 6. TOP NAVBAR NOTIFICATION BELL (All Roles)
  // ═══════════════════════════════════════════════════════════════════════════
  let _notifList = [];
  let _notifUnread = 0;
  let _notifOpen = false;

  function ensureNotificationStyles() {
    if (document.getElementById('wd-notif-styles')) return;
    const style = document.createElement('style');
    style.id = 'wd-notif-styles';
    style.textContent = `
      .wd-notif-bell-btn {
        position: relative;
        width: 38px;
        height: 38px;
        border-radius: 50%;
        border: 1px solid rgba(148, 163, 184, 0.28);
        background: rgba(30, 41, 59, 0.85);
        color: #e2e8f0;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        cursor: pointer;
        transition: all 0.2s ease;
        padding: 0;
      }
      .wd-notif-bell-btn:hover {
        background: rgba(51, 65, 85, 0.95);
        border-color: #60a5fa;
        color: #ffffff;
      }
      [data-theme="light"] .wd-notif-bell-btn {
        background: #f8fafc;
        border: 1px solid #cbd5e1;
        color: #1e3a8a;
      }
      [data-theme="light"] .wd-notif-bell-btn:hover {
        background: #eff6ff;
        border-color: #93c5fd;
        color: #1d4ed8;
      }
      .wd-notif-badge {
        display: none;
        position: absolute;
        top: -3px;
        right: -3px;
        min-width: 18px;
        height: 18px;
        padding: 0 4px;
        border-radius: 999px;
        background: #dc2626;
        color: #ffffff;
        font-size: 0.65rem;
        font-weight: 800;
        align-items: center;
        justify-content: center;
        border: 2px solid #0f172a;
      }
      [data-theme="light"] .wd-notif-badge {
        border-color: #ffffff;
      }
      .wd-notif-dropdown {
        display: none;
        position: absolute;
        top: 46px;
        right: 0;
        width: 360px;
        max-width: 90vw;
        background: #0f172a;
        color: #f1f5f9;
        border: 1px solid rgba(148, 163, 184, 0.24);
        border-radius: 14px;
        box-shadow: 0 20px 50px rgba(0, 0, 0, 0.55);
        z-index: 9990;
        overflow: hidden;
      }
      [data-theme="light"] .wd-notif-dropdown {
        background: #ffffff;
        color: #0f172a;
        border: 1px solid #cbd5e1;
        box-shadow: 0 18px 48px rgba(15, 23, 42, 0.16);
      }
      .wd-notif-header {
        padding: 12px 16px;
        border-bottom: 1px solid rgba(148, 163, 184, 0.18);
        display: flex;
        justify-content: space-between;
        align-items: center;
        color: #f8fafc;
      }
      [data-theme="light"] .wd-notif-header {
        border-bottom: 1px solid #e2e8f0;
        color: #0f172a;
      }
      .wd-notif-mark-all {
        background: none;
        border: none;
        color: #60a5fa;
        font-size: 0.76rem;
        font-weight: 700;
        cursor: pointer;
        padding: 2px 4px;
      }
      [data-theme="light"] .wd-notif-mark-all {
        color: #1d4ed8;
      }
      .wd-notif-item {
        padding: 12px 16px;
        border-bottom: 1px solid rgba(148, 163, 184, 0.14);
        cursor: pointer;
        transition: background 0.15s ease;
      }
      .wd-notif-item:hover {
        background: rgba(51, 65, 85, 0.45);
      }
      .wd-notif-item.unread {
        background: rgba(37, 99, 235, 0.16);
      }
      [data-theme="light"] .wd-notif-item {
        border-bottom: 1px solid #e2e8f0;
      }
      [data-theme="light"] .wd-notif-item:hover {
        background: #f8fafc;
      }
      [data-theme="light"] .wd-notif-item.unread {
        background: #eff6ff;
      }
      .wd-notif-title {
        font-size: 0.82rem;
        color: #f1f5f9;
      }
      [data-theme="light"] .wd-notif-title {
        color: #0f172a;
      }
      .wd-notif-time {
        font-size: 0.7rem;
        color: #94a3b8;
        white-space: nowrap;
      }
      [data-theme="light"] .wd-notif-time {
        color: #64748b;
      }
      .wd-notif-msg {
        font-size: 0.77rem;
        color: #cbd5e1;
        margin-top: 4px;
        line-height: 1.4;
      }
      [data-theme="light"] .wd-notif-msg {
        color: #475569;
      }
      .wd-notif-empty {
        padding: 24px 16px;
        text-align: center;
        font-size: 0.82rem;
        color: #94a3b8;
      }
      [data-theme="light"] .wd-notif-empty {
        color: #64748b;
      }
      /* ── Legal QC Consoles (Advocate Management, QC Workbench, My Verifications) — Dark & Light Mode ── */
      #advocates-console-section .table-card,
      #qc-workbench-section .table-card,
      #my-verifications-section .table-card {
        background: rgba(15, 23, 42, 0.88) !important;
        border: 1px solid rgba(148, 163, 184, 0.22) !important;
        border-radius: 14px;
        backdrop-filter: blur(12px);
        color: #f1f5f9;
      }
      [data-theme="light"] #advocates-console-section .table-card,
      [data-theme="light"] #qc-workbench-section .table-card,
      [data-theme="light"] #my-verifications-section .table-card {
        background: #ffffff !important;
        border: 1px solid #e2e8f0 !important;
        box-shadow: 0 4px 16px rgba(15, 23, 42, 0.05);
        color: #0f172a;
      }
      #advocates-console-section select,
      #qc-workbench-section select,
      #qc-workbench-section input[type="text"] {
        background: #1e293b;
        color: #f1f5f9;
        border-color: rgba(148, 163, 184, 0.3);
      }
      [data-theme="light"] #advocates-console-section select,
      [data-theme="light"] #qc-workbench-section select,
      [data-theme="light"] #qc-workbench-section input[type="text"] {
        background: #f8fafc;
        color: #0f172a;
        border-color: #cbd5e1;
      }
      .wd-qc-btn-outline {
        padding: 6px 12px;
        border-radius: 8px;
        border: 1px solid rgba(148, 163, 184, 0.32);
        background: rgba(30, 41, 59, 0.72);
        color: #e2e8f0;
        font-weight: 700;
        cursor: pointer;
        font-size: 0.78rem;
        transition: all 0.15s ease;
      }
      .wd-qc-btn-outline:hover {
        background: rgba(51, 65, 85, 0.9);
        border-color: #60a5fa;
        color: #ffffff;
      }
      [data-theme="light"] .wd-qc-btn-outline {
        border: 1px solid #cbd5e1;
        background: #f8fafc;
        color: #0f172a;
      }
      [data-theme="light"] .wd-qc-btn-outline:hover {
        background: #eff6ff;
        border-color: #93c5fd;
        color: #1d4ed8;
      }
      .wd-qc-adv-pill {
        display: inline-flex;
        align-items: center;
        gap: 4px;
        padding: 3px 9px;
        border-radius: 999px;
        background: rgba(59, 130, 246, 0.18);
        color: #93c5fd;
        border: 1px solid rgba(96, 165, 250, 0.35);
        font-size: 0.72rem;
        font-weight: 700;
      }
      [data-theme="light"] .wd-qc-adv-pill {
        background: rgba(37, 99, 235, 0.10);
        color: #1d4ed8;
        border: 1px solid rgba(37, 99, 235, 0.28);
      }
      .wd-qc-org-label {
        font-size: 0.73rem;
        font-weight: 700;
        color: #60a5fa;
      }
      [data-theme="light"] .wd-qc-org-label {
        color: #1d4ed8;
      }
      html:not([data-theme="light"]) .wd-qc-st-pending_qa_review,
      html:not([data-theme="light"]) .wd-qc-st-submitted,
      html:not([data-theme="light"]) .wd-qc-role-head {
        background: rgba(139, 92, 246, 0.22) !important;
        color: #c4b5fd !important;
      }
      html:not([data-theme="light"]) .wd-qc-st-delivered,
      html:not([data-theme="light"]) .wd-qc-st-approved,
      html:not([data-theme="light"]) .wd-qc-role-user {
        background: rgba(16, 185, 129, 0.20) !important;
        color: #6ee7b7 !important;
      }
      html:not([data-theme="light"]) .wd-qc-st-assigned,
      html:not([data-theme="light"]) .wd-qc-st-in_progress {
        background: rgba(59, 130, 246, 0.22) !important;
        color: #93c5fd !important;
      }
      html:not([data-theme="light"]) .wd-qc-st-queued {
        background: rgba(245, 158, 11, 0.20) !important;
        color: #fcd34d !important;
      }
      html:not([data-theme="light"]) .wd-qc-st-rework_requested {
        background: rgba(239, 68, 68, 0.22) !important;
        color: #fca5a5 !important;
      }
    `;
    document.head.appendChild(style);
  }

  function initNotificationBell() {
    if (document.getElementById('wd-notif-bell-wrap')) return;
    ensureNotificationStyles();
    // Place right before the theme toggle button in the top navbar, or at the start of .top-nav-actions
    const themeBtn = document.getElementById('themeToggleBtn') || document.querySelector('.theme-toggle-btn');
    const navActions = themeBtn?.parentElement || document.querySelector('.top-nav-actions') || document.querySelector('.top-nav-right');
    if (!navActions) return;

    const wrap = document.createElement('div');
    wrap.id = 'wd-notif-bell-wrap';
    wrap.style.cssText = 'position:relative;display:inline-flex;align-items:center;';
    wrap.innerHTML = `
      <button type="button" id="wd-notif-bell-btn" class="wd-notif-bell-btn" title="Notifications" aria-label="Notifications">
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"></path>
          <path d="M13.73 21a2 2 0 0 1-3.46 0"></path>
        </svg>
        <span id="wd-notif-badge" class="wd-notif-badge">0</span>
      </button>
      <div id="wd-notif-dropdown" class="wd-notif-dropdown">
        <div class="wd-notif-header">
          <strong style="font-size:0.9rem;">Notifications</strong>
          <button type="button" id="wd-notif-mark-all" class="wd-notif-mark-all">Mark all read</button>
        </div>
        <div id="wd-notif-list" style="max-height:360px;overflow-y:auto;"></div>
      </div>`;
    if (themeBtn && themeBtn.parentElement === navActions) {
      navActions.insertBefore(wrap, themeBtn);
    } else {
      navActions.insertBefore(wrap, navActions.firstChild);
    }

    document.getElementById('wd-notif-bell-btn').addEventListener('click', (e) => {
      e.stopPropagation();
      _notifOpen = !_notifOpen;
      const dd = document.getElementById('wd-notif-dropdown');
      if (dd) dd.style.display = _notifOpen ? 'block' : 'none';
      if (_notifOpen) fetchNotifications();
    });
    document.getElementById('wd-notif-mark-all').addEventListener('click', async (e) => {
      e.stopPropagation();
      try {
        await qcApi('/api/qc/notifications/mark-read', { method: 'POST', body: {} });
        await fetchNotifications();
      } catch (_) {}
    });
    document.addEventListener('click', (e) => {
      if (_notifOpen && !wrap.contains(e.target)) {
        _notifOpen = false;
        const dd = document.getElementById('wd-notif-dropdown');
        if (dd) dd.style.display = 'none';
      }
    });

    fetchNotifications();
    setInterval(fetchNotifications, 30000);
    initPasswordResetControls();
  }

  // ═══════════════════════════════════════════════════════════════════════════
  // 7. PASSWORD RESET MODAL & 90-DAY ROTATION REMINDER (All Roles)
  // ═══════════════════════════════════════════════════════════════════════════
  let _pwPolicy = null;

  function initPasswordResetControls() {
    // Wire top-right user pill click to open an Account / Reset Password popover
    const avatarEl = document.getElementById('topUserAvatar');
    const pillContainer = avatarEl ? avatarEl.parentElement : null;
    if (pillContainer && !pillContainer.dataset.wdPwBound) {
      pillContainer.dataset.wdPwBound = '1';
      pillContainer.style.position = 'relative';
      pillContainer.style.cursor = 'pointer';
      pillContainer.title = 'Account & Password Security';

      const menu = document.createElement('div');
      menu.id = 'wd-account-menu';
      menu.className = 'wd-notif-dropdown';
      menu.style.cssText = 'display:none;position:absolute;top:46px;right:0;width:265px;z-index:9991;';
      menu.innerHTML = `
        <div class="wd-notif-header" style="flex-direction:column;align-items:flex-start;gap:3px;">
          <strong style="font-size:0.86rem;" id="wd-acct-name">Account Security</strong>
          <span class="wd-notif-time" id="wd-acct-pw-age">90-day password rotation active</span>
        </div>
        <div style="padding:10px 12px;display:flex;flex-direction:column;gap:8px;">
          <button type="button" id="wd-open-reset-pw-btn" class="wd-qc-btn-outline" style="width:100%;display:flex;align-items:center;justify-content:center;gap:8px;padding:9px 12px;">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect><path d="M7 11V7a5 5 0 0 1 10 0v4"></path></svg>
            <span>Reset / Change Password</span>
          </button>
        </div>`;
      pillContainer.appendChild(menu);

      pillContainer.addEventListener('click', (e) => {
        if (menu.contains(e.target)) return;
        e.stopPropagation();
        menu.style.display = menu.style.display === 'block' ? 'none' : 'block';
      });
      document.getElementById('wd-open-reset-pw-btn').addEventListener('click', (e) => {
        e.stopPropagation();
        menu.style.display = 'none';
        openChangePasswordModal(false);
      });
      document.addEventListener('click', (e) => {
        if (menu.style.display === 'block' && !pillContainer.contains(e.target)) {
          menu.style.display = 'none';
        }
      });
    }

    checkPasswordRotationPolicy();
  }

  async function checkPasswordRotationPolicy() {
    try {
      const res = await qcApi('/api/auth/me');
      const u = res && res.user;
      if (!u || u.role === 'pay_per_search') return;
      _pwPolicy = u;

      const nameEl = document.getElementById('wd-acct-name');
      const ageEl = document.getElementById('wd-acct-pw-age');
      if (nameEl) nameEl.textContent = u.full_name || u.email || 'Account Security';
      if (ageEl) {
        if (u.password_expired) {
          ageEl.innerHTML = '<span style="color:#ef4444;font-weight:700;">Password expired (90+ days) — reset required</span>';
        } else {
          ageEl.textContent = `Password expires in ${u.password_days_remaining ?? 90} day(s)`;
        }
      }

      if (u.password_expired) {
        if (!sessionStorage.getItem('wd_pw_expired_prompted')) {
          sessionStorage.setItem('wd_pw_expired_prompted', '1');
          openChangePasswordModal(true);
        }
        fetchNotifications();
      } else if (u.password_expiring_soon) {
        fetchNotifications();
      }
    } catch (_) {}
  }

  function openChangePasswordModal(isExpiredPrompt) {
    const isLight = document.documentElement.getAttribute('data-theme') === 'light';
    const inputBg = isLight ? '#f8fafc' : '#1e293b';
    const inputColor = isLight ? '#0f172a' : '#f1f5f9';
    const inputBorder = isLight ? '#cbd5e1' : 'rgba(148,163,184,0.32)';
    const labelColor = isLight ? '#334155' : '#cbd5e1';

    const bannerHtml = isExpiredPrompt
      ? `<div style="padding:10px 12px;border-radius:10px;background:rgba(239,68,68,0.12);border:1px solid rgba(239,68,68,0.35);color:#ef4444;font-size:0.8rem;font-weight:600;margin-bottom:14px;">
          Your password has reached the 90-day security rotation limit. Please set a new strong password to keep your account secure.
        </div>`
      : `<div style="font-size:0.8rem;color:${isLight ? '#475569' : '#94a3b8'};margin-bottom:14px;">
          Passwords must be updated every <strong>90 days</strong>. Use at least 8 characters with uppercase, lowercase, and a number.
        </div>`;

    const html = `
      <div style="background:${isLight ? '#ffffff' : '#0f172a'};color:${isLight ? '#0f172a' : '#f1f5f9'};border:1px solid ${inputBorder};border-radius:14px;width:440px;max-width:94vw;padding:22px;box-shadow:0 24px 64px rgba(0,0,0,0.45);">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
          <h3 style="margin:0;font-size:1.08rem;font-weight:800;">${isExpiredPrompt ? '90-Day Password Reset Required' : 'Reset / Change Password'}</h3>
          <button type="button" onclick="window.wdQc.closeOverlay()" style="background:none;border:none;font-size:1.4rem;cursor:pointer;color:inherit;">&times;</button>
        </div>
        ${bannerHtml}
        <div id="wd-pw-err" style="display:none;padding:8px 10px;border-radius:8px;background:rgba(239,68,68,0.12);border:1px solid rgba(239,68,68,0.35);color:#ef4444;font-size:0.8rem;font-weight:600;margin-bottom:12px;"></div>
        <div style="display:flex;flex-direction:column;gap:11px;">
          <div>
            <label style="font-size:0.78rem;font-weight:700;color:${labelColor};display:block;margin-bottom:4px;">Current Password *</label>
            <input type="password" id="wd-pw-current" placeholder="Enter current password" style="width:100%;box-sizing:border-box;padding:9px 11px;border-radius:8px;border:1px solid ${inputBorder};background:${inputBg};color:${inputColor};font-size:0.86rem;" />
          </div>
          <div>
            <label style="font-size:0.78rem;font-weight:700;color:${labelColor};display:block;margin-bottom:4px;">New Password *</label>
            <input type="password" id="wd-pw-new" placeholder="Min 8 chars, A-Z, a-z, 0-9" style="width:100%;box-sizing:border-box;padding:9px 11px;border-radius:8px;border:1px solid ${inputBorder};background:${inputBg};color:${inputColor};font-size:0.86rem;" />
          </div>
          <div>
            <label style="font-size:0.78rem;font-weight:700;color:${labelColor};display:block;margin-bottom:4px;">Confirm New Password *</label>
            <input type="password" id="wd-pw-confirm" placeholder="Re-enter new password" style="width:100%;box-sizing:border-box;padding:9px 11px;border-radius:8px;border:1px solid ${inputBorder};background:${inputBg};color:${inputColor};font-size:0.86rem;" />
          </div>
        </div>
        <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:18px;">
          <button type="button" onclick="window.wdQc.closeOverlay()" style="padding:8px 14px;border-radius:8px;border:1px solid ${inputBorder};background:${inputBg};color:${inputColor};font-weight:700;cursor:pointer;">Cancel</button>
          <button type="button" id="wd-pw-save-btn" onclick="window.wdQc.submitChangePassword()" style="padding:8px 16px;border-radius:8px;border:none;background:#1d4ed8;color:#fff;font-weight:700;cursor:pointer;">Update Password</button>
        </div>
      </div>`;
    showOverlay(html);
  }

  async function fetchNotifications() {
    try {
      const res = await qcApi('/api/qc/notifications');
      _notifList = res.notifications || [];
      _notifUnread = Number(res.unread_count || 0);
      renderNotificationBell();
    } catch (_) {}
  }

  function renderNotificationBell() {
    const badge = document.getElementById('wd-notif-badge');
    if (badge) {
      if (_notifUnread > 0) {
        badge.style.display = 'inline-flex';
        badge.textContent = _notifUnread > 9 ? '9+' : String(_notifUnread);
      } else {
        badge.style.display = 'none';
      }
    }
    const listEl = document.getElementById('wd-notif-list');
    if (!listEl) return;
    if (!_notifList.length) {
      listEl.innerHTML = `<div class="wd-notif-empty">No notifications yet.</div>`;
      return;
    }
    listEl.innerHTML = _notifList.map((n) => {
      const dt = n.created_at
        ? new Date(String(n.created_at).includes('T') || String(n.created_at).endsWith('Z') ? n.created_at : n.created_at + 'Z').toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' }) + ' IST'
        : '';
      const unreadClass = !n.is_read ? ' unread' : '';
      return `
        <div class="wd-notif-item${unreadClass}" onclick="window.wdQc.onNotificationClick(${n.id}, '${esc(n.category || '')}', ${n.request_id || 'null'})">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
            <strong class="wd-notif-title">${!n.is_read ? '<span style="color:#3b82f6;">● </span>' : ''}${esc(n.title)}</strong>
            <span class="wd-notif-time">${esc(dt)}</span>
          </div>
          <div class="wd-notif-msg">${esc(n.message)}</div>
        </div>`;
    }).join('');
  }

  document.addEventListener('DOMContentLoaded', initSearchGateObserver);

  // Public API on window.wdQc
  window.wdQc = {
    loadAdvocateManagement,
    loadQcWorkbench,
    loadMyVerifications,
    openWbTask,
    openVerifiedReportModal,
    openAddAdvocateModal,
    closeOverlay,
    renderBatchVerificationRibbon,
    async onNotificationClick(notifId, category, requestId) {
      try {
        await qcApi('/api/qc/notifications/mark-read', { method: 'POST', body: { notification_id: notifId } });
      } catch (_) {}
      _notifOpen = false;
      const dd = document.getElementById('wd-notif-dropdown');
      if (dd) dd.style.display = 'none';
      fetchNotifications();
      if (category === 'password_expiry') {
        openChangePasswordModal(true);
      } else if (category === 'qc_delivered' && requestId) {
        openVerifiedReportModal(requestId);
      } else if (category === 'qc_assigned') {
        window.location.href = '/dashboard?tab=qc-workbench';
      } else if (category === 'qc_new' || category === 'qc_ready') {
        window.location.href = '/dashboard?tab=advocates';
      }
    },
    openChangePasswordModal,
    async submitChangePassword() {
      const errEl = document.getElementById('wd-pw-err');
      const showErr = (m) => {
        if (errEl) {
          errEl.textContent = m;
          errEl.style.display = 'block';
        }
      };
      if (errEl) errEl.style.display = 'none';

      const current_password = document.getElementById('wd-pw-current')?.value || '';
      const new_password = document.getElementById('wd-pw-new')?.value || '';
      const confirm_password = document.getElementById('wd-pw-confirm')?.value || '';

      if (!current_password) return showErr('Please enter your current password.');
      if (new_password.length < 8 || !/[A-Z]/.test(new_password) || !/[a-z]/.test(new_password) || !/\d/.test(new_password)) {
        return showErr('New password must be at least 8 characters with uppercase, lowercase, and a number.');
      }
      if (new_password !== confirm_password) return showErr('New password and confirmation do not match.');

      const btn = document.getElementById('wd-pw-save-btn');
      if (btn) {
        btn.disabled = true;
        btn.textContent = 'Updating...';
      }
      try {
        const res = await qcApi('/api/auth/change-password', {
          method: 'POST',
          body: { current_password, new_password },
        });
        closeOverlay();
        showToast(res.message || 'Password updated successfully!', 'success');
        checkPasswordRotationPolicy();
        fetchNotifications();
      } catch (err) {
        showErr(err.message || 'Failed to update password.');
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = 'Update Password';
        }
      }
    },
    async _runConfirm() {
      const cb = _confirmCb;
      _confirmCb = null;
      closeOverlay();
      if (typeof cb === 'function') await cb();
    },
    async _runPrompt() {
      const val = (document.getElementById('wd-qc-prompt-input')?.value || '').trim();
      if (_promptRequired && !val) {
        showToast('Please enter a note before submitting.', 'error');
        return;
      }
      const cb = _promptCb;
      _promptCb = null;
      closeOverlay();
      if (typeof cb === 'function') await cb(val);
    },
    submitBatchToLegalTeam() {
      const batchCases = collectBatchScreenerCases();
      if (!batchCases.length) {
        showToast('No matched court records found in this batch.', 'error');
        return;
      }
      const data = window._lastScreenerData || {};
      const candidateCount = new Set(batchCases.map((c) => c.subject_name || '')).size;
      const courtScope = String(data.court_type || 'all').toUpperCase();
      const fileName = data.file_name || 'Uploaded Roster';

      showConfirmModal({
        title: 'Submit Batch to Legal Verification Team',
        message: `Send all ${batchCases.length} matched court record(s) across ${candidateCount} candidate(s) (File: ${fileName}, Court: ${courtScope}) to our Legal Advocate Team for auto-split cross-verification?`,
        confirmLabel: 'Confirm & Send to Legal Team',
        confirmColor: '#059669',
        onConfirm: async () => {
          try {
            const res = await qcApi('/api/qc/requests', {
              method: 'POST',
              body: {
                source_type: 'batch_screener',
                search_query: `Batch: ${fileName} (${candidateCount} candidates, ${courtScope})`,
                cases: batchCases,
              },
            });
            showToast(`Request ${res.request_code} submitted (${res.total_cases} case(s)) to Legal Verification Team!`, 'success');
            const slot = document.getElementById('qc-batch-gate-slot');
            if (slot) {
              slot.innerHTML = `
                <div style="margin:14px 0;padding:14px 18px;border-radius:12px;border:1.5px solid #10b981;background:rgba(16,185,129,0.08);display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
                  <div>
                    <div style="font-size:0.72rem;font-weight:800;color:#059669;">✓ SUBMITTED TO LEGAL VERIFICATION TEAM</div>
                    <div style="font-weight:800;margin-top:2px;">Request ${esc(res.request_code)} Received (${res.total_cases} case(s) across ${candidateCount} candidate(s))</div>
                    <div style="font-size:0.82rem;opacity:0.9;">Our legal team will cross-verify these records and email your AES-256 protected Executive Legal Dossier PDF shortly.</div>
                  </div>
                </div>`;
            }
          } catch (err) {
            showToast(err.message, 'error');
          }
        },
      });
    },
    openBatchNoGateModal() {
      const batchCases = collectBatchScreenerCases();
      const data = window._lastScreenerData || {};
      const candidateCount = new Set(batchCases.map((c) => c.subject_name || '')).size;
      const isLight = document.documentElement.getAttribute('data-theme') === 'light';
      showOverlay(`
        <div style="background:${isLight ? '#fff' : '#0f172a'};color:${isLight ? '#0f172a' : '#f1f5f9'};border-radius:14px;max-width:480px;width:100%;padding:22px;box-shadow:0 20px 60px rgba(0,0,0,0.35);">
          <div style="font-size:0.72rem;font-weight:800;color:#b45309;">UNVERIFIED BATCH REPORT — OWN RISK ACKNOWLEDGMENT</div>
          <h3 style="margin:4px 0 6px;font-size:1.12rem;font-weight:800;">Proceed Without Legal Verification?</h3>
          <p style="margin:0 0 12px;font-size:0.82rem;color:${isLight ? '#64748b' : '#94a3b8'};">These ${batchCases.length} court record(s) across ${candidateCount} candidate(s) (${esc(data.file_name || 'Batch')}) are potential name matches only and have not been cross-verified by our Legal Advocate Team.</p>
          <label style="display:flex;gap:8px;align-items:flex-start;padding:10px;border-radius:8px;background:rgba(245,158,11,0.10);border:1px solid rgba(245,158,11,0.35);font-size:0.8rem;cursor:pointer;margin-bottom:14px;">
            <input id="gate-batch-risk-chk" type="checkbox" style="margin-top:3px;" />
            <span>I understand these are unverified potential name matches and accept full responsibility for downloading and using this batch report at my own risk.</span>
          </label>
          <div style="display:flex;justify-content:flex-end;gap:8px;">
            <button type="button" onclick="window.wdQc.closeOverlay()" style="padding:8px 14px;border-radius:8px;border:1px solid #cbd5e1;background:#f8fafc;color:#334155;cursor:pointer;font-weight:700;">Cancel</button>
            <button type="button" onclick="window.wdQc.submitBatchNoGate()" style="padding:8px 16px;border-radius:8px;border:none;background:#d97706;color:#fff;cursor:pointer;font-weight:700;">Acknowledge &amp; Download</button>
          </div>
        </div>`);
    },
    async submitBatchNoGate() {
      const chk = document.getElementById('gate-batch-risk-chk');
      if (!chk || !chk.checked) {
        showToast('Please check the acknowledgment box first.', 'error');
        return;
      }
      const batchCases = collectBatchScreenerCases();
      const data = window._lastScreenerData || {};
      try {
        await qcApi('/api/qc/own-risk-disclaimer', {
          method: 'POST',
          body: {
            source_type: 'batch_screener',
            search_query: data.file_name || 'Batch Screener',
            matched_count: batchCases.length,
          },
        });
        closeOverlay();
        if (typeof window.downloadCompleteExcel === 'function') {
          window.downloadCompleteExcel();
        } else {
          showToast('Disclaimer logged. You may now download the unverified batch report.', 'info');
        }
      } catch (err) {
        showToast(err.message, 'error');
      }
    },
    setAdvTab(t) {
      _advTab = t;
      _histPage = 1;
      renderAdvocateManagement();
    },
    setAdvFilter(f) {
      _advFilter = f;
      renderAdvocateManagement();
    },
    setHistSearch(val) {
      _histSearch = val || '';
      _histPage = 1;
      renderAdvocateManagement();
      const inp = document.getElementById('qc-hist-search');
      if (inp) {
        inp.focus();
        inp.setSelectionRange(inp.value.length, inp.value.length);
      }
    },
    setHistRange(val) {
      _histRange = val || 'all';
      _histPage = 1;
      renderAdvocateManagement();
    },
    setHistPage(p) {
      _histPage = Math.max(1, Number(p) || 1);
      renderAdvocateManagement();
    },
    setWbTab(t) {
      _wbTab = t;
      renderQcWorkbench();
    },
    exportHistoryCsv() {
      const delivered = (_advData.requests || []).filter((r) => r.status === 'delivered');
      if (!delivered.length) {
        showToast('No completed deliveries to export.', 'info');
        return;
      }
      const csvEsc = (v) => `"${String(v == null ? '' : v).replace(/"/g, '""')}"`;
      const headers = ['Request ID', 'Customer Name', 'Customer Email', 'Company', 'Subject / Query', 'Total Cases', 'Confirmed', 'False Positive', 'Inconclusive', 'Assigned Advocates', 'Requested At', 'Delivered At'];
      const rows = delivered.map((r) => [
        r.request_code,
        r.customer_name || '',
        r.customer_email || '',
        r.customer_org_name || 'Law Professional',
        r.search_query || '',
        r.total_cases || 0,
        r.confirmed_count || 0,
        r.false_positive_count || 0,
        r.inconclusive_count || 0,
        (r.tasks || []).map((t) => t.advocate_name || t.advocate_email).join('; '),
        r.created_at || '',
        r.delivered_at || '',
      ]);
      const csv = [headers.map(csvEsc).join(','), ...rows.map((row) => row.map(csvEsc).join(','))].join('\n');
      const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `WatchDogAI_QC_Completed_History_${new Date().toISOString().slice(0, 10)}.csv`;
      a.click();
      URL.revokeObjectURL(a.href);
    },
    resendReportEmail(reqId, reqCode, customerEmail) {
      showConfirmModal({
        title: `Re-send Verified PDF — ${reqCode}`,
        message: `Re-send the AES-256 protected Verified Legal Dossier PDF to ${customerEmail}?`,
        confirmLabel: 'Re-send Email',
        confirmColor: '#1d4ed8',
        onConfirm: async () => {
          try {
            const res = await qcApi(`/api/qc/admin/requests/${reqId}/resend-email`, { method: 'POST' });
            showToast(res.mail_sent ? `Verified PDF re-sent to ${customerEmail}.` : `PDF regenerated for ${reqCode} (SMTP check needed).`, res.mail_sent ? 'success' : 'info');
          } catch (err) {
            showToast(err.message, 'error');
          }
        },
      });
    },
    toggleSlices(reqId) {
      _expandedReqId = _expandedReqId === reqId ? null : reqId;
      renderAdvocateManagement();
    },
    async submitAddAdvocate() {
      const full_name = document.getElementById('qc-new-name').value.trim();
      const email = document.getElementById('qc-new-email').value.trim();
      const password = document.getElementById('qc-new-pass').value;
      const role = document.getElementById('qc-new-role').value;
      const max_daily_capacity = Number(document.getElementById('qc-new-cap').value) || 150;
      if (!full_name || !email || password.length < 6) {
        showToast('Please enter full name, valid email, and password (min 6 chars).', 'error');
        return;
      }
      try {
        await qcApi('/api/qc/advocates', { method: 'POST', body: { full_name, email, password, role, max_daily_capacity } });
        closeOverlay();
        showToast(`Advocate account created for ${email}.`, 'success');
        await loadAdvocateManagement();
      } catch (err) {
        showToast(err.message, 'error');
      }
    },
    async toggleAvailability(id, nextAvail) {
      try {
        await qcApi(`/api/qc/advocates/${id}`, { method: 'PUT', body: { is_available: nextAvail } });
        showToast(`Availability updated to ${nextAvail ? 'Available' : 'On Leave'}.`, 'success');
        await loadAdvocateManagement();
      } catch (err) {
        showToast(err.message, 'error');
      }
    },
    deleteAdvocate(id, email) {
      showConfirmModal({
        title: 'Remove Advocate Account',
        message: `Are you sure you want to remove ${email} from the Legal QC Team?`,
        confirmLabel: 'Remove Advocate',
        confirmColor: '#dc2626',
        onConfirm: async () => {
          try {
            await qcApi(`/api/qc/advocates/${id}`, { method: 'DELETE' });
            showToast(`Removed advocate ${email}.`, 'success');
            await loadAdvocateManagement();
          } catch (err) {
            showToast(err.message, 'error');
          }
        },
      });
    },
    async autoSplit(reqId) {
      try {
        const res = await qcApi(`/api/qc/admin/requests/${reqId}/auto-split`, { method: 'POST', body: {} });
        showToast(`Auto-split ${res.total_assigned} case(s) across ${(res.slices || []).length} advocate(s).`, 'success');
        await loadAdvocateManagement();
      } catch (err) {
        showToast(err.message, 'error');
      }
    },
    async reassignTask(taskId) {
      const sel = document.getElementById('reassign-sel-' + taskId);
      const targetId = sel ? Number(sel.value) : 0;
      if (!targetId) return;
      try {
        await qcApi(`/api/qc/admin/tasks/${taskId}/reassign`, { method: 'POST', body: { target_advocate_id: targetId, reason: 'Admin rebalance' } });
        showToast('Task slice reassigned successfully.', 'success');
        await loadAdvocateManagement();
      } catch (err) {
        showToast(err.message, 'error');
      }
    },
    reworkTask(taskId) {
      showPromptModal({
        title: 'Request Rework on Slice',
        subtitle: 'Enter rework instructions for the assigned advocate.',
        placeholder: 'e.g. Please re-verify case #2 against the order PDF...',
        confirmLabel: 'Send Back for Rework',
        confirmColor: '#dc2626',
        required: true,
        onSubmit: async (notes) => {
          try {
            await qcApi(`/api/qc/admin/tasks/${taskId}/rework`, { method: 'POST', body: { rework_notes: notes } });
            showToast('Slice sent back to advocate for rework.', 'info');
            await loadAdvocateManagement();
          } catch (err) {
            showToast(err.message, 'error');
          }
        },
      });
    },
    approveDispatch(reqId, code) {
      showPromptModal({
        title: `Final QA Sign-Off — ${code}`,
        subtitle: 'Optional Legal QC Head notes to include on the verified customer report before dispatching.',
        placeholder: 'e.g. All records audited and cross-verified by our Legal QC Team.',
        confirmLabel: '✓ Approve & Send to Customer',
        confirmColor: '#059669',
        required: false,
        onSubmit: async (notes) => {
          try {
            await qcApi(`/api/qc/admin/requests/${reqId}/approve-dispatch`, { method: 'POST', body: { admin_qa_notes: notes || null } });
            showToast(`Verified report for ${code} approved and dispatched to customer!`, 'success');
            await loadAdvocateManagement();
          } catch (err) {
            showToast(err.message, 'error');
          }
        },
      });
    },
    toggleAllWb(checked) {
      document.querySelectorAll('.wb-item-chk').forEach((c) => { c.checked = checked; });
    },
    async saveWbItem(itemId) {
      const verdict = document.getElementById('wb-v-' + itemId)?.value || 'pending';
      const verification_basis = document.getElementById('wb-b-' + itemId)?.value || null;
      const advocate_remarks = document.getElementById('wb-r-' + itemId)?.value?.trim() || null;
      try {
        await qcApi(`/api/qc/workbench/items/${itemId}`, { method: 'PUT', body: { verdict, verification_basis, advocate_remarks } });
        const target = _wbItems.find((i) => i.id === itemId);
        if (target) {
          target.verdict = verdict;
          target.verification_basis = verification_basis;
          target.advocate_remarks = advocate_remarks;
        }
        renderQcWorkbench();
      } catch (err) {
        showToast(err.message, 'error');
      }
    },
    async applyBulkVerdict(taskId) {
      const ids = Array.from(document.querySelectorAll('.wb-item-chk:checked')).map((c) => Number(c.value));
      if (!ids.length) {
        showToast('Please check at least one case first.', 'error');
        return;
      }
      const verdict = document.getElementById('wb-bulk-verdict').value;
      const verification_basis = document.getElementById('wb-bulk-basis').value || null;
      const advocate_remarks = document.getElementById('wb-bulk-remarks').value.trim() || null;
      try {
        await qcApi(`/api/qc/workbench/tasks/${taskId}/bulk-verdict`, { method: 'POST', body: { item_ids: ids, verdict, verification_basis, advocate_remarks } });
        showToast(`Updated ${ids.length} selected case(s).`, 'success');
        await openWbTask(taskId);
      } catch (err) {
        showToast(err.message, 'error');
      }
    },
    async submitWbSlice(taskId) {
      try {
        const res = await qcApi(`/api/qc/workbench/tasks/${taskId}/submit`, { method: 'POST' });
        showToast(
          res.request_progress?.status === 'pending_qa_review'
            ? 'Slice submitted! All slices are 100% verified and sent to QC Advocate Admin for Final Sign-Off.'
            : 'Slice submitted successfully for QA review!',
          'success'
        );
        await loadQcWorkbench();
      } catch (err) {
        showToast(err.message, 'error');
      }
    },
    openVerificationChoiceBeforePdf() {
      const cases = collectCurrentSearchCases(true);
      const count = cases.length || collectCurrentSearchCases(false).length;
      if (!count) {
        if (typeof window.generatePDF === 'function') window.generatePDF();
        return;
      }
      showOverlay(`
        <div style="background:var(--bg-card,#fff);color:var(--text-main,#0f172a);border-radius:16px;max-width:540px;width:100%;padding:24px;box-shadow:0 24px 64px rgba(0,0,0,0.32);">
          <div style="display:inline-block;padding:3px 10px;border-radius:999px;background:#fef3c7;color:#b45309;border:1px solid #f59e0b;font-size:0.72rem;font-weight:800;letter-spacing:0.5px;margin-bottom:10px;">
            POTENTIAL NAME MATCH — VERIFICATION REQUIRED
          </div>
          <h3 style="margin:0 0 8px;font-size:1.18rem;font-weight:800;">
            Verify these ${count} record${count === 1 ? '' : 's'} with our Legal Team before generating the report?
          </h3>
          <p style="margin:0 0 18px;font-size:0.84rem;color:var(--text-sub,#475569);line-height:1.55;">
            Common names in Indian court records frequently match different individuals. Choose <strong>Yes</strong> to send this list to our Legal Advocate Team for cross-verification, or <strong>No</strong> to download the unverified PDF report at your own risk.
          </p>
          <div style="display:flex;gap:10px;flex-wrap:wrap;justify-content:flex-end;">
            <button type="button" onclick="window.wdQc.closeOverlay()" style="padding:9px 14px;border-radius:10px;border:1px solid #cbd5e1;background:#f8fafc;color:#334155;cursor:pointer;font-weight:700;">Cancel</button>
            <button type="button" onclick="window.wdQc.openNoGateModal()" style="padding:9px 16px;border-radius:10px;border:1.5px solid #f59e0b;background:#fffbeb;color:#b45309;cursor:pointer;font-weight:700;">No — Report at Own Risk</button>
            <button type="button" onclick="window.wdQc.openYesGateModal()" style="padding:9px 18px;border-radius:10px;border:none;background:#059669;color:#fff;cursor:pointer;font-weight:700;">Yes — Verify with Legal Team</button>
          </div>
        </div>`);
    },
    openYesGateModal() {
      const cases = collectCurrentSearchCases();
      const preFather = (document.getElementById('fatherNameInput')?.value || '').trim();
      const preAge = (document.getElementById('ageInput')?.value || '').trim();
      const preLoc = (document.getElementById('locationHintInput')?.value || '').trim();
      showOverlay(`
        <div style="background:var(--bg-card,#fff);color:var(--text-main,#0f172a);border-radius:14px;max-width:500px;width:100%;padding:22px;box-shadow:0 20px 60px rgba(0,0,0,0.3);">
          <div style="font-size:0.72rem;font-weight:800;color:#059669;">LEGAL ADVOCATE QC VERIFICATION</div>
          <h3 style="margin:4px 0 6px;font-size:1.15rem;font-weight:800;">Submit ${cases.length} Record(s) to Legal Team</h3>
          <p style="margin:0 0 12px;font-size:0.82rem;color:var(--text-sub,#64748b);">Optionally add identity clues so our advocates can rule out homonyms faster.</p>
          <div style="display:flex;flex-direction:column;gap:8px;">
            <input id="gate-father" type="text" value="${esc(preFather)}" placeholder="Father's / Spouse's Name (optional)" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border,#cbd5e1);" />
            <input id="gate-age" type="text" value="${esc(preAge)}" placeholder="Age / DOB (e.g. 28 or 15-08-1990)" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border,#cbd5e1);" />
            <input id="gate-addr" type="text" value="${esc(preLoc)}" placeholder="Known Address / Locality (optional)" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border,#cbd5e1);" />
            <textarea id="gate-notes" rows="2" placeholder="Additional notes (optional)" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border,#cbd5e1);"></textarea>
            <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:6px;">
              <button type="button" onclick="window.wdQc.closeOverlay()" style="padding:8px 14px;border-radius:8px;border:1px solid #cbd5e1;background:#f8fafc;color:#334155;cursor:pointer;font-weight:700;">Cancel</button>
              <button type="button" onclick="window.wdQc.submitYesGate()" style="padding:8px 16px;border-radius:8px;border:none;background:#059669;color:#fff;cursor:pointer;font-weight:700;">Confirm &amp; Send to Legal Team</button>
            </div>
          </div>
        </div>`);
    },
    async submitYesGate() {
      const cases = collectCurrentSearchCases();
      const q = (document.getElementById('nameInput')?.value || document.getElementById('searchInput')?.value || 'Search Query').trim();
      const st = (document.getElementById('stateInput')?.value || document.getElementById('stateFilter')?.value) || null;
      const dist = (document.getElementById('districtInput')?.value || document.getElementById('districtFilter')?.value) || null;
      try {
        const res = await qcApi('/api/qc/requests', {
          method: 'POST',
          body: {
            source_type: 'single_search',
            search_query: q,
            state_name: st,
            district_name: dist,
            clues: {
              father_name: document.getElementById('gate-father')?.value.trim() || undefined,
              age: document.getElementById('gate-age')?.value.trim() || undefined,
              address: document.getElementById('gate-addr')?.value.trim() || undefined,
              notes: document.getElementById('gate-notes')?.value.trim() || undefined,
            },
            cases,
          },
        });
        closeOverlay();
        const slot = document.getElementById('qc-verification-gate-slot');
        if (slot) {
          slot.innerHTML = `
            <div style="margin:12px 0 14px;padding:14px 18px;border-radius:12px;border:1.5px solid #10b981;background:rgba(16,185,129,0.08);display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;">
              <div>
                <div style="font-size:0.74rem;font-weight:800;color:#059669;">✓ SUBMITTED TO LEGAL VERIFICATION TEAM</div>
                <h3 style="margin:4px 0;font-size:1rem;">Request ${esc(res.request_code)} Received (${res.total_cases} case${res.total_cases === 1 ? '' : 's'})</h3>
                <p style="margin:0;font-size:0.84rem;opacity:0.9;">Our legal team will cross-verify these records and share the verified report to your registered email shortly.</p>
              </div>
            </div>`;
        }
      } catch (err) {
        showToast(err.message, 'error');
      }
    },
    openNoGateModal() {
      const cases = collectCurrentSearchCases();
      showOverlay(`
        <div style="background:var(--bg-card,#fff);color:var(--text-main,#0f172a);border-radius:14px;max-width:480px;width:100%;padding:22px;box-shadow:0 20px 60px rgba(0,0,0,0.3);">
          <div style="font-size:0.72rem;font-weight:800;color:#b45309;">UNVERIFIED REPORT — OWN RISK ACKNOWLEDGMENT</div>
          <h3 style="margin:4px 0 6px;font-size:1.12rem;font-weight:800;">Proceed Without Legal Verification?</h3>
          <p style="margin:0 0 12px;font-size:0.82rem;color:var(--text-sub,#64748b);">These ${cases.length} record(s) are potential name matches only and have not been verified to belong to the searched person.</p>
          <label style="display:flex;gap:8px;align-items:flex-start;padding:10px;border-radius:8px;background:rgba(245,158,11,0.08);border:1px solid rgba(245,158,11,0.35);font-size:0.8rem;cursor:pointer;margin-bottom:14px;">
            <input id="gate-risk-chk" type="checkbox" style="margin-top:3px;" />
            <span>I understand these are unverified potential name matches and accept full responsibility for using this report at my own risk.</span>
          </label>
          <div style="display:flex;justify-content:flex-end;gap:8px;">
            <button type="button" onclick="window.wdQc.closeOverlay()" style="padding:8px 14px;border-radius:8px;border:1px solid #cbd5e1;background:#f8fafc;color:#334155;cursor:pointer;font-weight:700;">Cancel</button>
            <button type="button" onclick="window.wdQc.submitNoGate()" style="padding:8px 16px;border-radius:8px;border:none;background:#d97706;color:#fff;cursor:pointer;font-weight:700;">Acknowledge &amp; Proceed</button>
          </div>
        </div>`);
    },
    async submitNoGate() {
      const chk = document.getElementById('gate-risk-chk');
      if (!chk || !chk.checked) {
        showToast('Please check the acknowledgment box first.', 'error');
        return;
      }
      const cases = collectCurrentSearchCases();
      const q = (document.getElementById('nameInput')?.value || document.getElementById('searchInput')?.value || '').trim();
      try {
        await qcApi('/api/qc/own-risk-disclaimer', { method: 'POST', body: { source_type: 'single_search', search_query: q, matched_count: cases.length } });
        closeOverlay();
        if (typeof window.generatePDF === 'function') {
          window.generatePDF();
        } else if (typeof window.generateExecutiveReport === 'function') {
          window.generateExecutiveReport();
        } else if (typeof window.exportResultsPDF === 'function') {
          window.exportResultsPDF();
        } else {
          showToast('Disclaimer logged. You may now download the unverified report.', 'info');
        }
      } catch (err) {
        showToast(err.message, 'error');
      }
    },
  };
})();

