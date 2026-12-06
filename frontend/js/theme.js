// Brainlynsearch AI — Shared Dark / Light Theme Controller
(function () {
    function getSavedTheme() {
        return localStorage.getItem('brainlyn_theme') || localStorage.getItem('theme') || 'dark';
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

    function applyBrainlynTheme(theme) {
        const t = theme === 'light' ? 'light' : 'dark';
        document.documentElement.setAttribute('data-theme', t);
        localStorage.setItem('brainlyn_theme', t);
        localStorage.setItem('theme', t);

        const icons = document.querySelectorAll('#themeToggleIcon, .brainlyn-theme-icon');
        const labels = document.querySelectorAll('#themeToggleLabel, .brainlyn-theme-label');
        icons.forEach(el => { el.textContent = t === 'light' ? '🌙' : '☀️'; });
        labels.forEach(el => { el.textContent = t === 'light' ? 'Dark' : 'Light'; });
        syncChartsWithTheme(t);
    }

    window.syncChartsWithTheme = syncChartsWithTheme;

    window.applyBrainlynTheme = applyBrainlynTheme;
    window.toggleBrainlynTheme = function () {
        const cur = document.documentElement.getAttribute('data-theme') || 'dark';
        applyBrainlynTheme(cur === 'light' ? 'dark' : 'light');
    };

    // Apply immediately to prevent flash
    applyBrainlynTheme(getSavedTheme());

    document.addEventListener('DOMContentLoaded', function () {
        applyBrainlynTheme(getSavedTheme());

        // Inject toggle pill automatically on pages that don't already define #themeToggleBtn
        if (!document.getElementById('themeToggleBtn')) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.id = 'themeToggleBtn';
            btn.className = 'brainlyn-theme-pill';
            btn.title = 'Switch Light / Dark Theme';
            btn.onclick = window.toggleBrainlynTheme;
            const cur = getSavedTheme();
            btn.innerHTML = `<span class="brainlyn-theme-icon">${cur === 'light' ? '🌙' : '☀️'}</span><span class="brainlyn-theme-label">${cur === 'light' ? 'Dark' : 'Light'}</span>`;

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

