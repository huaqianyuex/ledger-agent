import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      // 用 127.0.0.1 而不是 localhost：localhost 在 Windows 上会先解析到 ::1，
      // 而后端 uvicorn 只绑定 IPv4(0.0.0.0)，IPv6 那一次必然被拒，
      // 报错就变成难读的 AggregateError [ECONNREFUSED] (internalConnectMultiple)。
      // 写死 IPv4 后，后端没起时报的就是清清楚楚的 ECONNREFUSED 127.0.0.1:8000。
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
      '/uploads': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
})
