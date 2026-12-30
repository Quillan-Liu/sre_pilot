/**
 * Vite 构建与本地开发服务器配置模块。
 * 启用 Vue 单文件组件编译插件，并把开发环境下的 /api 前缀请求代理到本地后端。
 */
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  // 解析 .vue 单文件组件并启用 Vue 的模板与脚本编译能力。
  plugins: [vue()],
  // 仅在开发服务器生效：把 /api 请求转发到本地运行的后端服务。
  server: { proxy: { '/api': 'http://127.0.0.1:8000' } },
})
