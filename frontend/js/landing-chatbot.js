/* Watch Dog AI — Landing Page Guided Support Assistant (Zero-Cost Deterministic Assistant) */
(function () {
    'use strict';

    let pricing = {
        report_price_inr: 299,
        pro_price_inr: 4999,
        pro_monthly_quota: 50,
        enterprise_price_inr: 19999,
        enterprise_monthly_quota: 0,
        plan_duration_days: 30
    };

    const fmtInr = (n) => '₹' + Number(n || 0).toLocaleString('en-IN');

    async function fetchLivePricing() {
        try {
            const res = await fetch('/api/pricing?_=' + Date.now(), { cache: 'no-store' });
            if (res.ok) {
                const data = await res.json();
                if (data && data.success) pricing = data;
            }
        } catch (_) { /* fallback to defaults */ }
    }

    function scrollToSection(selector) {
        const el = document.querySelector(selector);
        if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    function openSearchTab(tabName) {
        scrollToSection('#search');
        if (typeof window.switchSearchTab === 'function') {
            window.switchSearchTab(tabName);
        }
    }

    function getBotResponse(rawText) {
        const q = (rawText || '').toLowerCase().trim();

        // 1. Pricing & Plans
        if (/(price|pricing|cost|plan|fee|charge|299|4999|4,999|19999|trial|subscription|razorpay|upi)/.test(q)) {
            const entText = pricing.enterprise_price_inr > 0
                ? `${fmtInr(pricing.enterprise_price_inr)} / ${pricing.plan_duration_days} days (Unlimited searches)`
                : 'Custom pricing (Unlimited searches + Net 30 invoicing)';
            return {
                html: `
                    <strong>Watch Dog AI Plans (INR):</strong>
                    <ul>
                        <li><strong>Pay Per Search:</strong> ${fmtInr(pricing.report_price_inr)} / report — instant single verification via UPI / Card / Razorpay.</li>
                        <li><strong>Professional:</strong> ${fmtInr(pricing.pro_price_inr)} / ${pricing.plan_duration_days} days — ${pricing.pro_monthly_quota > 0 ? pricing.pro_monthly_quota + ' full searches/month' : 'unlimited searches'}, certified PDF reports &amp; audit ledger.</li>
                        <li><strong>Enterprise:</strong> ${entText} — multi-seat RBAC, 10k batch screener &amp; REST API.</li>
                    </ul>
                    You can sign up for a <strong>Free Trial</strong> account first and upgrade anytime inside the workspace.
                `,
                actions: [
                    { label: 'View Pricing', primary: false, onClick: () => scrollToSection('#pricing') },
                    { label: 'Start Free Trial', primary: true, href: '/login?mode=signup&plan=professional' }
                ]
            };
        }

        // 2. Data Coverage & Sources
        if (/(cover|court|source|data|mca|aml|pep|rbi|defaulter|tribunal|supreme|high court|district|fir|cibil|police|criminal|civil)/.test(q)) {
            return {
                html: `
                    <strong>Live Verification Sources Covered:</strong>
                    <ul>
                        <li><strong>Indian Courts (86.4M+ records):</strong> Supreme Court, High Courts &amp; District Courts (Civil &amp; Criminal).</li>
                        <li><strong>Tribunals &amp; Defaulters:</strong> NGT Tribunal records &amp; RBI Wilful Defaulters.</li>
                        <li><strong>Corporate &amp; Global Watchlists (3.27M+):</strong> MCA Disqualified Directors (u/s 164) &amp; OpenSanctions AML/PEP watchlists.</li>
                    </ul>
                    <em>Note:</em> Offline police station FIRs (CCTNS) and private credit bureau scores (CIBIL/Equifax) are not included.
                `,
                actions: [
                    { label: 'Run a Search Now', primary: true, onClick: () => scrollToSection('#search') }
                ]
            };
        }

        // 3. How to Search / Search Types
        if (/(how|search|cnr|cin|party|company|advocate|filter|state|district|accuracy|match)/.test(q)) {
            return {
                html: `
                    <strong>How to Get the Most Accurate Results:</strong>
                    <ul>
                        <li><strong>Party Name:</strong> Enter full legal name + State (and District/Year if known) for individuals.</li>
                        <li><strong>CNR Number:</strong> Enter the 16-character Case Number Record for an exact single-case lookup.</li>
                        <li><strong>Company / CIN:</strong> Search corporate entities across courts, MCA &amp; defaulters.</li>
                        <li><strong>Advocate:</strong> Lookup cases by advocate name.</li>
                    </ul>
                    Pick a search mode below to jump right in:
                `,
                actions: [
                    { label: 'Party Search', primary: true, onClick: () => openSearchTab('party') },
                    { label: 'CNR Lookup', primary: false, onClick: () => openSearchTab('cnr') },
                    { label: 'Company / CIN', primary: false, onClick: () => openSearchTab('company') }
                ]
            };
        }

        // 4. Compliance, DPDP, Privacy, Legal, Refunds
        if (/(legal|dpdp|gdpr|privacy|refund|cancel|policy|compliance|consent|safe|secure|encrypt|rbi|iso)/.test(q)) {
            return {
                html: `
                    <strong>Compliance, Security &amp; Policies:</strong>
                    <ul>
                        <li><strong>Security:</strong> 256-bit TLS 1.3 in transit, AES-256-GCM PII encryption &amp; immutable audit logs.</li>
                        <li><strong>DPDP Act 2023:</strong> Watch Dog AI aggregates public court &amp; regulatory records on an informational basis; users are responsible for lawful purpose &amp; consent.</li>
                        <li><strong>Refunds:</strong> Covered under our transparent Refund Policy for failed/duplicate transactions.</li>
                    </ul>
                `,
                actions: [
                    { label: 'Privacy Policy', primary: false, href: '/privacy', external: true },
                    { label: 'Terms of Use', primary: false, href: '/terms', external: true },
                    { label: 'Refund Policy', primary: false, href: '/refund-policy', external: true }
                ]
            };
        }

        // 5. OTP, Login, Reports Troubleshooting
        if (/(otp|email|sms|report|download|pdf|login|sign in|paid|payment failed|receipt|invoice)/.test(q)) {
            return {
                html: `
                    <strong>Reports, OTP &amp; Login Help:</strong>
                    <ul>
                        <li><strong>Pay-Per-Search Buyers:</strong> Click <em>Login</em> → <strong>Pay-Per-Search (OTP)</strong> to verify your email and access all purchased PDF reports in <strong>My Reports</strong>.</li>
                        <li><strong>Professional / Enterprise Users:</strong> Use the <em>Pro / Enterprise Login</em> button to open the full workspace.</li>
                        <li><strong>OTP not received?</strong> Check your Spam/Promotions folder or wait 60 seconds to resend.</li>
                    </ul>
                `,
                actions: [
                    { label: 'Go to My Reports', primary: false, onClick: () => scrollToSection('#reports') },
                    { label: 'Pro / Enterprise Login', primary: true, href: '/login' },
                    { label: 'Contact Support', primary: false, onClick: () => renderLeadForm('support') }
                ]
            };
        }

        // 6. Enterprise / Sales / Demo / API / Human Support
        if (/(enterprise|api|bulk|demo|sales|contact|human|agent|support|ticket|talk|help|custom|net 30|team|bank|nbfc)/.test(q)) {
            return {
                html: `I can connect you directly with our <strong>Enterprise &amp; Support team</strong> (API access, bulk 10k screening, Net 30 invoicing, or payment assistance). Fill out the quick form below and you'll get a ticket ID right away:`,
                showForm: true,
                formTopic: /(enterprise|api|bulk|demo|sales|net 30|bank|nbfc)/.test(q) ? 'enterprise' : 'support'
            };
        }

        // Default fallback
        return {
            html: `
                I'm the <strong>Watch Dog AI Guided Assistant</strong>. I can help you with:
                <ul>
                    <li><strong>Pricing &amp; Plans</strong> (Pay-Per-Search, Professional &amp; Enterprise)</li>
                    <li><strong>Court &amp; Watchlist Coverage</strong> (Courts, MCA, AML/PEP, RBI Defaulters)</li>
                    <li><strong>How to Search</strong> (Party Name, CNR, Company/CIN)</li>
                    <li><strong>Compliance, OTP &amp; Support Tickets</strong></li>
                </ul>
                Tap any quick topic below or ask a question!
            `,
            actions: [
                { label: 'Talk to Sales / Support', primary: true, onClick: () => renderLeadForm('general') }
            ]
        };
    }

    let bodyEl = null;
    let panelEl = null;
    let inputEl = null;

    function scrollBodyToBottom() {
        if (bodyEl) bodyEl.scrollTop = bodyEl.scrollHeight;
    }

    function appendUserMessage(text) {
        const div = document.createElement('div');
        div.className = 'wd-chat-msg user';
        div.textContent = text;
        bodyEl.appendChild(div);
        scrollBodyToBottom();
    }

    function appendBotMessage(resp) {
        const wrap = document.createElement('div');
        wrap.className = 'wd-chat-msg bot';
        wrap.innerHTML = resp.html || '';

        if (resp.actions && resp.actions.length) {
            const actRow = document.createElement('div');
            actRow.className = 'wd-chat-actions';
            resp.actions.forEach((a) => {
                if (a.href) {
                    const link = document.createElement('a');
                    link.className = 'wd-chat-action-btn' + (a.primary ? ' primary' : '');
                    link.href = a.href;
                    if (a.external) {
                        link.target = '_blank';
                        link.rel = 'noopener';
                    }
                    link.textContent = a.label;
                    actRow.appendChild(link);
                } else {
                    const btn = document.createElement('button');
                    btn.type = 'button';
                    btn.className = 'wd-chat-action-btn' + (a.primary ? ' primary' : '');
                    btn.textContent = a.label;
                    btn.addEventListener('click', () => {
                        if (typeof a.onClick === 'function') a.onClick();
                    });
                    actRow.appendChild(btn);
                }
            });
            wrap.appendChild(actRow);
        }

        bodyEl.appendChild(wrap);
        if (resp.showForm) {
            renderLeadForm(resp.formTopic || 'general');
        }
        scrollBodyToBottom();
    }

    function renderLeadForm(defaultTopic) {
        const wrap = document.createElement('div');
        wrap.className = 'wd-chat-msg bot';
        wrap.innerHTML = `
            <strong>Send a Request to Watch Dog AI</strong>
            <form class="wd-chat-form">
                <select name="topic">
                    <option value="enterprise" ${defaultTopic === 'enterprise' ? 'selected' : ''}>Enterprise / Bulk API / Demo</option>
                    <option value="billing" ${defaultTopic === 'billing' ? 'selected' : ''}>Billing / Payment / Invoice</option>
                    <option value="support" ${defaultTopic === 'support' ? 'selected' : ''}>Report / OTP Technical Support</option>
                    <option value="general" ${defaultTopic === 'general' ? 'selected' : ''}>General Inquiry</option>
                </select>
                <input type="text" name="name" placeholder="Your Full Name *" required>
                <input type="email" name="email" placeholder="Work or Personal Email *" required>
                <input type="tel" name="phone" placeholder="Mobile Number (optional)">
                <textarea name="message" placeholder="How can we help you? *" required></textarea>
                <button type="submit">Submit Request</button>
                <div class="wd-chat-form-status" style="font-size:0.75rem;display:none;"></div>
            </form>
        `;
        const form = wrap.querySelector('form');
        const statusEl = wrap.querySelector('.wd-chat-form-status');
        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            const submitBtn = form.querySelector('button[type="submit"]');
            submitBtn.disabled = true;
            submitBtn.textContent = 'Submitting...';
            statusEl.style.display = 'none';
            const payload = {
                topic: form.topic.value,
                name: form.name.value.trim(),
                email: form.email.value.trim(),
                phone: form.phone.value.trim() || null,
                message: form.message.value.trim()
            };
            try {
                const res = await fetch('/api/public/support-inquiry', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                const data = await res.json();
                if (res.ok && data.success) {
                    statusEl.style.display = 'block';
                    statusEl.style.color = '#059669';
                    statusEl.textContent = data.message;
                    form.reset();
                    submitBtn.textContent = 'Submitted ✓';
                } else {
                    statusEl.style.display = 'block';
                    statusEl.style.color = '#dc2626';
                    statusEl.textContent = data.detail || 'Could not submit request. Please try again.';
                    submitBtn.disabled = false;
                    submitBtn.textContent = 'Submit Request';
                }
            } catch (_) {
                statusEl.style.display = 'block';
                statusEl.style.color = '#dc2626';
                statusEl.textContent = 'Network error. Please try again shortly.';
                submitBtn.disabled = false;
                submitBtn.textContent = 'Submit Request';
            }
            scrollBodyToBottom();
        });
        bodyEl.appendChild(wrap);
        scrollBodyToBottom();
    }

    function handleQuery(text) {
        const clean = (text || '').trim();
        if (!clean) return;
        appendUserMessage(clean);
        const resp = getBotResponse(clean);
        setTimeout(() => appendBotMessage(resp), 180);
    }

    function mountChatbot() {
        if (document.getElementById('wdChatLauncher')) return;

        const launcher = document.createElement('button');
        launcher.id = 'wdChatLauncher';
        launcher.type = 'button';
        launcher.className = 'wd-chat-launcher';
        launcher.setAttribute('aria-label', 'Open Watch Dog AI Support Assistant');
        launcher.innerHTML = `
            <span class="wd-chat-launcher-icon">
                <img src="/assets/watchdog-icon-sm.png" alt="Watch Dog AI">
                <span class="wd-chat-launcher-dot"></span>
            </span>
            <span>Ask Me</span>
        `;

        panelEl = document.createElement('aside');
        panelEl.id = 'wdChatPanel';
        panelEl.className = 'wd-chat-panel';
        panelEl.setAttribute('aria-label', 'Watch Dog AI Support Assistant');
        panelEl.innerHTML = `
            <div class="wd-chat-header">
                <div class="wd-chat-header-left">
                    <div class="wd-chat-avatar">
                        <img src="/assets/watchdog-icon-sm.png" alt="Watch Dog AI">
                    </div>
                    <div>
                        <div class="wd-chat-title">Watch Dog AI Assistant</div>
                        <div class="wd-chat-subtitle">
                            <span class="wd-chat-launcher-dot" style="width:7px;height:7px;"></span>
                            <span>Instant Guided Support</span>
                        </div>
                    </div>
                </div>
                <button type="button" id="wdChatClose" class="wd-chat-close" aria-label="Close Assistant">&times;</button>
            </div>
            <div id="wdChatBody" class="wd-chat-body"></div>
            <div class="wd-chat-chips" id="wdChatChips">
                <button type="button" class="wd-chat-chip" data-q="What are your pricing plans?">Pricing &amp; Plans</button>
                <button type="button" class="wd-chat-chip" data-q="Which courts and sources are covered?">Data Coverage</button>
                <button type="button" class="wd-chat-chip" data-q="How do I search by Party Name or CNR?">How to Search</button>
                <button type="button" class="wd-chat-chip" data-q="DPDP compliance and refund policy">DPDP &amp; Refunds</button>
                <button type="button" class="wd-chat-chip" data-q="Contact Enterprise sales or support">Sales / Support</button>
            </div>
            <form id="wdChatInputBar" class="wd-chat-input-bar">
                <input type="text" id="wdChatInput" class="wd-chat-input" placeholder="Ask about pricing, courts, OTP, API..." autocomplete="off">
                <button type="submit" class="wd-chat-send" aria-label="Send message">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round">
                        <line x1="22" y1="2" x2="11" y2="13"></line>
                        <polygon points="22 2 15 22 11 13 2 9 22 2"></polygon>
                    </svg>
                </button>
            </form>
            <div class="wd-chat-disclaimer">Informational assistant only — not legal advice.</div>
        `;

        document.body.appendChild(launcher);
        document.body.appendChild(panelEl);

        bodyEl = document.getElementById('wdChatBody');
        inputEl = document.getElementById('wdChatInput');

        let greeted = false;
        function togglePanel(forceOpen) {
            const shouldOpen = typeof forceOpen === 'boolean' ? forceOpen : !panelEl.classList.contains('is-open');
            panelEl.classList.toggle('is-open', shouldOpen);
            if (shouldOpen && !greeted) {
                greeted = true;
                appendBotMessage({
                    html: `Hi! Welcome to <strong>Watch Dog AI</strong> 👋<br>Ask me about <strong>pricing</strong>, <strong>court &amp; AML coverage</strong>, <strong>how to search</strong>, or <strong>Enterprise API access</strong>.`,
                    actions: [
                        { label: 'View Plans', primary: true, onClick: () => handleQuery('What are your pricing plans?') },
                        { label: 'Talk to Sales / Support', primary: false, onClick: () => renderLeadForm('enterprise') }
                    ]
                });
            }
            if (shouldOpen && inputEl) {
                setTimeout(() => inputEl.focus(), 120);
            }
        }

        launcher.addEventListener('click', () => togglePanel());
        document.getElementById('wdChatClose').addEventListener('click', () => togglePanel(false));

        document.getElementById('wdChatChips').addEventListener('click', (e) => {
            const chip = e.target.closest('.wd-chat-chip');
            if (!chip) return;
            handleQuery(chip.getAttribute('data-q'));
        });

        document.getElementById('wdChatInputBar').addEventListener('submit', (e) => {
            e.preventDefault();
            const val = inputEl.value.trim();
            if (!val) return;
            inputEl.value = '';
            handleQuery(val);
        });
    }

    fetchLivePricing();
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', mountChatbot);
    } else {
        mountChatbot();
    }
})();

