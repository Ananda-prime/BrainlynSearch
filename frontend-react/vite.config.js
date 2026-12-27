import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const FRONTEND_DIR = path.resolve(__dirname, '../frontend');
const BACKEND = process.env.VITE_BACKEND_URL || 'http://127.0.0.1:8000';

const MIME_TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.svg': 'image/svg+xml',
  '.webp': 'image/webp',
  '.ico': 'image/x-icon',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
};

const INTERCEPTOR_SCRIPT = `
<script>
const originalFetch = window.fetch;
window.fetch = async function(...args) {
    let [resource, config] = args;
    if (!config) config = {};
    if (!config.headers) config.headers = {};
    if (!config.credentials) config.credentials = "same-origin";
    const token = localStorage.getItem("access_token") || sessionStorage.getItem("access_token") || localStorage.getItem("token") || sessionStorage.getItem("token");
    if (token) {
        if (config.headers instanceof Headers) config.headers.set("Authorization", \`Bearer \${token}\`);
        else if (Array.isArray(config.headers)) config.headers.push(["Authorization", \`Bearer \${token}\`]);
        else config.headers["Authorization"] = \`Bearer \${token}\`;
    }
    const response = await originalFetch(resource, config);
    if (response.status === 401) {
        localStorage.removeItem("access_token");
        sessionStorage.removeItem("access_token");
        localStorage.removeItem("token");
        sessionStorage.removeItem("token");
        document.cookie = "access_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax";
        window.location.replace("/?session=expired");
    }
    return response;
};
</script>`;

const BFCACHE_SCRIPT = `
<script>
window.addEventListener("pageshow", function(event) {
    if (event.persisted) {
        fetch("/api/me", { credentials: "same-origin" }).then(function(res) {
            if (res.status === 401) window.location.replace("/login");
        }).catch(function() {});
    }
});
</script>`;

const ROUTE_MAP = {
  '/': { file: 'watchdogAI_webapp.html', protected: false },
  '/login': { file: 'login.html', protected: false },
  '/login.html': { file: 'login.html', protected: false },
  '/app': { file: 'index.html', protected: true },
  '/index.html': { file: 'index.html', protected: true },
  '/dashboard': { file: 'user_dashboard.html', protected: true },
  '/user_dashboard.html': { file: 'user_dashboard.html', protected: true },
  '/report': { file: 'dashboard.html', protected: false },
  '/dashboard.html': { file: 'dashboard.html', protected: false },
  '/privacy': { file: 'privacy.html', protected: false },
  '/terms': { file: 'terms.html', protected: false },
};

function watchDogFrontendServerPlugin() {
  return {
    name: 'watchdog-frontend-server',
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        const rawUrl = req.url || '/';
        const qIdx = rawUrl.indexOf('?');
        const pathname = qIdx >= 0 ? rawUrl.slice(0, qIdx) : rawUrl;
        const query = qIdx >= 0 ? rawUrl.slice(qIdx) : '';

        // 1. Serve favicon & legal_bg directly from frontend/assets
        if (pathname === '/favicon.ico') {
          const fav = path.join(FRONTEND_DIR, 'assets', 'watchdog-icon-sm.png');
          if (fs.existsSync(fav)) {
            res.setHeader('Content-Type', 'image/png');
            res.setHeader('Cache-Control', 'public, max-age=86400');
            fs.createReadStream(fav).pipe(res);
            return;
          }
        }
        if (pathname === '/legal_bg.png') {
          const bg = path.join(FRONTEND_DIR, 'assets', 'legal_bg.png');
          if (fs.existsSync(bg)) {
            res.setHeader('Content-Type', 'image/png');
            res.setHeader('Cache-Control', 'public, max-age=86400');
            fs.createReadStream(bg).pipe(res);
            return;
          }
        }

        // 2. Serve /css/*, /js/*, /assets/* directly from frontend/ (zero backend load!)
        if (pathname.startsWith('/css/') || pathname.startsWith('/js/') || pathname.startsWith('/assets/')) {
          const safeRel = path.normalize(pathname).replace(/^(\.\.[/\\])+/, '');
          const absPath = path.join(FRONTEND_DIR, safeRel);
          if (absPath.startsWith(FRONTEND_DIR) && fs.existsSync(absPath) && fs.statSync(absPath).isFile()) {
            const ext = path.extname(absPath).toLowerCase();
            res.setHeader('Content-Type', MIME_TYPES[ext] || 'application/octet-stream');
            res.setHeader('Cache-Control', 'public, max-age=300');
            fs.createReadStream(absPath).pipe(res);
            return;
          }
        }

        // 3. Serve exact Watch Dog AI HTML pages directly from frontend/
        const entry = ROUTE_MAP[pathname];
        if (entry) {
          if (entry.protected) {
            const cookieHdr = req.headers.cookie || '';
            if (!cookieHdr.includes('access_token=')) {
              res.statusCode = 302;
              res.setHeader('Location', `/login${query}`);
              res.end();
              return;
            }
          }
          const htmlPath = path.join(FRONTEND_DIR, entry.file);
          if (fs.existsSync(htmlPath)) {
            let html = fs.readFileSync(htmlPath, 'utf-8');
            if (entry.protected) {
              html = html.replace('<head>', `<head>${BFCACHE_SCRIPT}`);
              html = html.replace('</body>', `${INTERCEPTOR_SCRIPT}</body>`);
            }
            res.statusCode = 200;
            res.setHeader('Content-Type', 'text/html; charset=utf-8');
            res.setHeader('Cache-Control', 'no-store, no-cache, must-revalidate');
            res.end(html);
            return;
          }
        }

        next();
      });
    },
  };
}

export default defineConfig({
  plugins: [watchDogFrontendServerPlugin(), react()],
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': { target: BACKEND, changeOrigin: false, secure: false },
      '/search': { target: BACKEND, changeOrigin: false, secure: false },
      '/suggest': { target: BACKEND, changeOrigin: false, secure: false },
      '/upload-screener': { target: BACKEND, changeOrigin: false, secure: false },
      '/orders': { target: BACKEND, changeOrigin: false, secure: false },
      '/download-screener-report': { target: BACKEND, changeOrigin: false, secure: false },
      '/download-complete-screener-report': { target: BACKEND, changeOrigin: false, secure: false },
      '/robots.txt': { target: BACKEND, changeOrigin: false, secure: false },
      '/sitemap.xml': { target: BACKEND, changeOrigin: false, secure: false },
      '/llms.txt': { target: BACKEND, changeOrigin: false, secure: false },
    },
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
  },
});
