/**
 * 前端应用入口模块。
 * 注册路由与角色访问元数据，挂载根组件，并在导航前恢复登录态、校验角色权限；
 * 同时监听登录用户变化，在身份或租户状态改变后把用户送回可访问的首页。
 */
import { createApp, watch } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import { ElMessage } from 'element-plus'
import 'element-plus/dist/index.css'
import './style.css'
import App from './App.vue'
import Login from './Login.vue'
import Account from './Account.vue'
import TenantList from './TenantList.vue'
import TenantMembers from './TenantMembers.vue'
import PlatformUsers from './PlatformUsers.vue'
import { token, user, refreshMe } from './api.js'
import { homeFor } from './policy.js'

/**
 * 单页应用路由表。
 * meta.roles 限定仅指定角色可访问；meta.start 标记根路径和兜底路径等启动路由。
 * 已登录用户访问登录页或启动路由时，统一跳转到角色首页。
 */
const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/login', name: 'login', component: Login },
    { path: '/account', name: 'account', component: Account },
    { path: '/platform/tenants', name: 'platform-tenants', component: TenantList, meta: { roles: ['PLATFORM_ADMIN'] } },
    { path: '/platform/tenants/:tenantId/users', name: 'platform-tenant-users', component: TenantMembers, meta: { roles: ['PLATFORM_ADMIN'] } },
    { path: '/platform/users', name: 'platform-users', component: PlatformUsers, meta: { roles: ['PLATFORM_ADMIN'] } },
    { path: '/tenant/users', name: 'tenant-users', component: TenantMembers, meta: { roles: ['TENANT_ADMIN', 'TENANT_USER'] } },
    { path: '/', name: 'start', meta: { start: true } },
    { path: '/:pathMatch(.*)*', name: 'fallback', meta: { start: true } },
  ],
})

/**
 * 导航前恢复登录态并校验角色，未登录进入登录页，越权重定向到角色首页。
 * 有令牌但内存中缺少用户资料时先调用 refreshMe 恢复；恢复失败且非 401 时提示错误，
 * 随后仍按未登录处理。已登录用户访问登录页、启动页或无权限页面时返回角色首页。
 * @param {import('vue-router').RouteLocationNormalized} to - 待访问的目标路由。
 * @returns {Promise<true|string|{path: string, replace: boolean}>} 放行、重定向路径或重定向位置。
 */
router.beforeEach(async to => {
  if (token() && !user.value) {
    try {
      await refreshMe()
    } catch (error) {
      if (error.status !== 401) ElMessage.error(error.message || '登录状态恢复失败，请重新登录')
    }
  }
  if (!user.value) {
    if (to.path === '/login') return true
    return { path: '/login', replace: true }
  }
  if (to.path === '/login' || to.meta.start) return homeFor(user.value)
  if (to.meta.roles && !to.meta.roles.includes(user.value.role)) {
    ElMessage.warning('无权访问该页面')
    return homeFor(user.value)
  }
  return true
})

/**
 * 登录用户变化的监视回调。
 * 角色或租户状态变化后菜单随 user 重新计算；若已无权停留当前页面则回到可访问首页。
 * @param {object|null} value - 新的登录用户资料；退出登录时为 null。
 * @returns {void}
 */
watch(user, value => {
  if (!value) return
  const route = router.currentRoute.value
  if (route.meta.roles && !route.meta.roles.includes(value.role)) {
    ElMessage.warning('当前身份已变化，已返回可访问页面')
    router.replace(homeFor(value))
  }
})

// 将路由注入根组件并挂载到 index.html 的 #app 节点。
createApp(App).use(router).mount('#app')
