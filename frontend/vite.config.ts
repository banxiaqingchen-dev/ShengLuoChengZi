import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'
import { fileURLToPath, URL } from 'node:url'

export default defineConfig({
  plugins: [vue(), tailwindcss()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    assetsDir: 'assets',
  },
  server: {
    // 显式绑 127.0.0.1：默认 localhost 在 Windows 上可能只监听 IPv6(::1)，
    // 会导致用 127.0.0.1 访问失败，也和后端地址不一致
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      // 开发态把 /api 转发到后端 7860，避免 CORS 与端口硬编码。
      // http-proxy 默认不缓冲响应体，SSE 进度帧可直接透传。
      '/api': {
        target: 'http://127.0.0.1:7860',
        changeOrigin: true,
      },
    },
  },
})
