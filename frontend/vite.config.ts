import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

// The object form keeps the browser's Host header (no changeOrigin), so the
// backend's same-origin check still sees, and still judges, the real page.
const backend = '127.0.0.1:8080';

export default defineConfig({
  plugins: [react(), tailwindcss()],
  // The backend's Content-Security-Policy has no data: fonts, so inline nothing.
  build: { assetsInlineLimit: 0, chunkSizeWarningLimit: 1200 },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': { target: `http://${backend}` },
      '/ws': { target: `ws://${backend}`, ws: true },
    },
  },
});
