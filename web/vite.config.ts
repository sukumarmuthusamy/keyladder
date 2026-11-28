/// <reference types="vitest/config" />
import { fileURLToPath, URL } from 'node:url';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

const gateway = process.env.KEYLADDER_DEV_GATEWAY ?? 'http://127.0.0.1:8787';

// The dashboard is served by the Python gateway on the same origin, so every
// API call is relative. In dev, Vite proxies the gateway's surfaces through.
const proxied = { target: gateway, changeOrigin: false, ws: false } as const;

export default defineConfig({
  base: '/',
  plugins: [react()],
  resolve: {
    alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      '/admin': proxied,
      '/v1': proxied,
      // Regex keys so the SPA route "/status" etc. are never captured; only /health and /health/*.
      '^/health(/.*)?$': proxied,
      '/version': proxied,
    },
  },
  preview: { host: '127.0.0.1', port: 4173, strictPort: true },
  build: {
    outDir: '../src/keyladder/static/app',
    emptyOutDir: true,
    target: 'es2022',
    sourcemap: false,
    assetsInlineLimit: 0, // no data: URIs; keeps a strict CSP (img-src 'self') workable
    reportCompressedSize: true,
    chunkSizeWarningLimit: 250,
    rolldownOptions: {
      output: {
        // Stable, cache-friendly vendor chunks; app code stays split per route.
        codeSplitting: {
          groups: [
            {
              name(id: string) {
                if (!id.includes('node_modules')) return null;
                if (/node_modules[\\/](react|react-dom|scheduler)[\\/]/.test(id))
                  return 'vendor-react';
                if (id.includes('react-router')) return 'vendor-router';
                if (id.includes('@dnd-kit')) return 'vendor-dnd';
                return 'vendor';
              },
            },
          ],
        },
      },
    },
  },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    include: ['src/**/*.test.{ts,tsx}'],
    css: { modules: { classNameStrategy: 'non-scoped' } },
    restoreMocks: true,
  },
});
