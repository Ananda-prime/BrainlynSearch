// Brainlynsearch AI — Shared Dark / Light Theme Controller
(function () {
    function getSavedTheme() {
        return localStorage.getItem('brainlyn_theme') || localStorage.getItem('theme') || 'light';
    }

    function syncChartsWithTheme(theme) {
        if (typeof Chart === 'undefined') return;
        const isLight = theme === 'light';
        const tickColor = isLight ? '#334155' : '#94a3b8';
        const gridColor = isLight ? '#e2e8f0' : 'rgba(255, 255, 255, 0.06)';
        const donutBorder = isLight ? '#ffffff' : '#1e293b';

        Chart.defaults.color = tickColor;
        Chart.defaults.borderColor = gridColor;

        const instances = Chart.instances ? Object.values(Chart.instances) : [];
        instances.forEach(chart => {
            if (!chart || !chart.options) return;
            if (chart.options.scales) {
                Object.values(chart.options.scales).forEach(scale => {
                    if (scale.ticks) scale.ticks.color = tickColor;
                    if (scale.grid && scale.grid.display !== false) scale.grid.color = gridColor;
                });
            }
            if (chart.options.plugins && chart.options.plugins.legend && chart.options.plugins.legend.labels) {
                chart.options.plugins.legend.labels.color = tickColor;
            }
            if (chart.config && chart.config.type === 'doughnut' && chart.data && chart.data.datasets) {
                chart.data.datasets.forEach(ds => { ds.borderColor = donutBorder; });
            }
            try { chart.update('none'); } catch (e) {}
        });
    }

    const MOON_SVG = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"></path></svg>`;
    const SUN_SVG = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"></circle><path d="M12 2v2"></path><path d="M12 20v2"></path><path d="m4.93 4.93 1.41 1.41"></path><path d="m17.66 17.66 1.41 1.41"></path><path d="M2 12h2"></path><path d="M20 12h2"></path><path d="m6.34 17.66-1.41 1.41"></path><path d="m19.07 4.93-1.41 1.41"></path></svg>`;

    function applyBrainlynTheme(theme) {
        const t = theme === 'light' ? 'light' : 'dark';
        document.documentElement.setAttribute('data-theme', t);
        localStorage.setItem('brainlyn_theme', t);
        localStorage.setItem('theme', t);

        const icons = document.querySelectorAll('#themeToggleIcon, .brainlyn-theme-icon');
        icons.forEach(el => { el.innerHTML = t === 'light' ? MOON_SVG : SUN_SVG; });
        const toggleBtn = document.getElementById('themeToggleBtn');
        if (toggleBtn) {
            const tip = t === 'light' ? 'Switch to Dark Theme' : 'Switch to Light Theme';
            toggleBtn.title = tip;
            toggleBtn.setAttribute('aria-label', tip);
        }
        const cb = document.getElementById('themeToggleCheckbox');
        if (cb) cb.checked = (t === 'light');
        document.querySelectorAll('img[src*="watchdog-icon"]').forEach(img => {
            img.src = t === 'light' ? '/assets/watchdog-icon.png' : '/assets/watchdog-icon-dark.png';
        });
        syncChartsWithTheme(t);
    }

    window.syncChartsWithTheme = syncChartsWithTheme;

    window.applyBrainlynTheme = applyBrainlynTheme;
    window.toggleBrainlynTheme = function () {
        const cur = document.documentElement.getAttribute('data-theme') || 'light';
        applyBrainlynTheme(cur === 'light' ? 'dark' : 'light');
    };

    // Apply immediately to prevent flash
    applyBrainlynTheme(getSavedTheme());

    document.addEventListener('DOMContentLoaded', function () {
        applyBrainlynTheme(getSavedTheme());

        // Inject icon-only toggle button automatically on pages that don't already define a theme toggle
        if (!document.getElementById('themeToggleBtn') && !document.getElementById('themeToggleCheckbox')) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.id = 'themeToggleBtn';
            btn.className = 'brainlyn-theme-pill';
            const cur = getSavedTheme();
            const tip = cur === 'light' ? 'Switch to Dark Theme' : 'Switch to Light Theme';
            btn.title = tip;
            btn.setAttribute('aria-label', tip);
            btn.onclick = window.toggleBrainlynTheme;
            btn.innerHTML = `<span class="brainlyn-theme-icon">${cur === 'light' ? MOON_SVG : SUN_SVG}</span>`;

            const navActions = document.querySelector('.top-nav-actions');
            if (navActions) {
                navActions.style.display = 'flex';
                navActions.style.alignItems = 'center';
                navActions.style.gap = '12px';
                navActions.insertBefore(btn, navActions.firstChild);
            } else {
                btn.style.position = 'fixed';
                btn.style.top = '16px';
                btn.style.right = '18px';
                btn.style.zIndex = '9999';
                document.body.appendChild(btn);
            }
        }
    });
})();

