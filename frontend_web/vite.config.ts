import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// Ports are fixed by default; the demo launcher may set TRAVELMIND_DEMO_BACKEND_PORT / TRAVELMIND_DEMO_FRONTEND_PORT (loopback only).
const port = (name: string, fallback: number) => {
  const value = Number(process.env[name])
  return Number.isInteger(value) && value >= 1024 && value <= 65535 ? value : fallback
}

const proxy = {
  '^/api(?:/|$)': {
    target: `http://127.0.0.1:${port('TRAVELMIND_DEMO_BACKEND_PORT', 8000)}`,
    rewrite: (path: string) => path.replace(/^\/api(?=\/|$)/, '') || '/',
  },
}

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: { host: '127.0.0.1', port: port('TRAVELMIND_DEMO_FRONTEND_PORT', 5173), strictPort: true, cors: false, proxy },
  preview: { host: '127.0.0.1', port: 4173, strictPort: true, cors: false, proxy },
})
