import vue from '@vitejs/plugin-vue'
import { defineConfig, loadEnv } from 'vite'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), 'ASTRAOPS_')
  const target = env.ASTRAOPS_BACKEND_URL || 'http://127.0.0.1:8000'
  // Preserve the browser's Host so the API can keep validating same-origin requests.
  const route = { target, changeOrigin: false }
  const proxy = { '/api/': route, '/docs': route, '/openapi.json': route }

  return {
    plugins: [vue()],
    server: { host: '127.0.0.1', port: 5173, strictPort: true, proxy },
    preview: { host: '127.0.0.1', port: 4173, strictPort: true, proxy },
  }
})
