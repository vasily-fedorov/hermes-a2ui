import {defineConfig} from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  build: {
    // Собранный клиент живёт внутри python-пакета: сервер отдаёт его по «/».
    outDir: '../hermes_a2ui/web/dist',
    emptyOutDir: true,
  },
  server: {
    // Туннель приходит с чужим Host — иначе vite отдаёт 403.
    allowedHosts: true,
    proxy: {
      '/awp': {
        target: process.env.A2UI_URL || 'http://127.0.0.1:8090',
        changeOrigin: true,
      },
    },
  },
});
