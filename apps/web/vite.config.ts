import { defineConfig, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';
import { shouldInjectQuickstartAuth } from './quickstartProxy.ts';

/**
 * Defense in depth for the in-memory role/session credentials: the
 * production bundle may only run same-origin scripts, talk to the
 * same-origin /api prefix and the public Binance ticker socket, and
 * load no objects/frames. Injected at build time only, so Vite dev
 * HMR (inline preamble, dev websocket) is unaffected. A deployment
 * should still send the equivalent response headers (frame-ancestors
 * cannot be set from a meta tag).
 */
const CONTENT_SECURITY_POLICY = [
  "default-src 'self'",
  "script-src 'self'",
  "style-src 'self' 'unsafe-inline'",
  "connect-src 'self' wss://stream.binance.com:9443",
  "img-src 'self' data:",
  "font-src 'self' data:",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
].join('; ');

function contentSecurityPolicy(): Plugin {
  return {
    name: 'osiris-content-security-policy',
    apply: 'build',
    transformIndexHtml: {
      order: 'post',
      handler: () => [{
        tag: 'meta',
        attrs: {
          'http-equiv': 'Content-Security-Policy',
          content: CONTENT_SECURITY_POLICY,
        },
        injectTo: 'head-prepend',
      }],
    },
  };
}

export default defineConfig({
  plugins: [react(), contentSecurityPolicy()],
  build: {
    // Never ship source maps: they would expose source (and any
    // accidentally embedded values) to anyone who can load the page.
    sourcemap: false,
    rollupOptions: {
      output: {
        // React changes far less often than dashboard code. Keeping it
        // in its own chunk lets repeat visits reuse the cached vendor
        // file when only app code changed, instead of re-downloading
        // React inside the shared app chunk on every deploy.
        manualChunks: (id: string) =>
          /node_modules\/(react|react-dom|scheduler)\//.test(id)
            ? 'vendor-react'
            : undefined,
      },
      // angel.html included so it ships under the same CSP meta above;
      // its script/style live in src/angel.ts + src/angel.css (no inline).
      input: ['index.html', 'admin.html', 'angel.html'],
    },
  },
  server: {
    proxy: {
      '/api': {
        target: process.env.OSIRIS_API_TARGET || 'http://127.0.0.1:8000',
        changeOrigin: true,
        rewrite: path => path.replace(/^\/api/, ''),
        // Quickstart auto-connect: when quickstart minted the analyst
        // token, inject it here, server-side in the dev proxy only.
        // The token never reaches the browser bundle, URL, or storage;
        // a manual Authorization header always wins. Production builds
        // have no dev proxy, so this cannot ship. See quickstartProxy.ts.
        configure: proxy => {
          proxy.on('proxyReq', (proxyReq, req) => {
            const token = shouldInjectQuickstartAuth({
              env: process.env,
              target: process.env.OSIRIS_API_TARGET || 'http://127.0.0.1:8000',
              remoteAddress: req.socket?.remoteAddress,
              authorization: req.headers.authorization,
              origin: req.headers.origin,
            });
            if (token) proxyReq.setHeader('Authorization', `Bearer ${token}`);
          });
        },
      },
    },
  },
});
