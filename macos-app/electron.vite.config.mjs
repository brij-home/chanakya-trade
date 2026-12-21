import { defineConfig, externalizeDepsPlugin } from 'electron-vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  main: {
    plugins: [externalizeDepsPlugin()],
  },
  preload: {
    plugins: [externalizeDepsPlugin()],
  },
  renderer: {
    plugins: [react()],
    server: {
      watch: {
        usePolling: true,
        interval: 100,
      },
      headers: {
        'Cache-Control': 'no-store, no-cache, must-revalidate',
      },
      hmr: {
        overlay: true,
        clientPort: 5173,
      },
      proxy: {
        '/api': {
          target: 'http://127.0.0.1:8765',
          changeOrigin: true,
          ws: true,
        },
        '/ws': {
          target: 'ws://127.0.0.1:8765',
          ws: true,
          changeOrigin: true,
        },
        '/skills': {
          target: 'http://127.0.0.1:8765',
          changeOrigin: true,
        },
        '/stream': {
          target: 'http://127.0.0.1:8765',
          changeOrigin: true,
        },
        '/auth': {
          target: 'http://127.0.0.1:8765',
          changeOrigin: true,
        },
        '/broker-login': {
          target: 'http://127.0.0.1:8765',
          changeOrigin: true,
        },
        '/mstock': {
          target: 'http://127.0.0.1:8765',
          changeOrigin: true,
        },
        '/health': {
          target: 'http://127.0.0.1:8765',
          changeOrigin: true,
        },
      },
    },
    css: {
      postcss: './postcss.config.js',
    },
    build: {
      target: 'esnext',
      chunkSizeWarningLimit: 1000,
      rollupOptions: {
        output: {
          manualChunks: {
            'vendor-react': ['react', 'react-dom'],
            'vendor-charts': ['lightweight-charts'],
            'vendor-icons': ['lucide-react'],
          },
        },
      },
    },
  },
})
