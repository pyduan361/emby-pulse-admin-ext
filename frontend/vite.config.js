import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 开发期把接口、旧版页面与静态资源代理到后端（默认本地 uvicorn 10307）
const TARGET = process.env.VITE_API_TARGET || 'http://127.0.0.1:10307'

export default defineConfig({
  // 挂在后端 /ui/ 下，与旧版 Jinja 页面并行，便于分阶段迁移
  base: '/ui/',
  plugins: [vue()],
  server: {
    port: 5173,
    proxy: {
      '/api': { target: TARGET, changeOrigin: true },
      '/static': { target: TARGET, changeOrigin: true },
      '/login': { target: TARGET, changeOrigin: true },
      '/logout': { target: TARGET, changeOrigin: true }
    }
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
    target: 'es2019',
    cssCodeSplit: true
  }
})
