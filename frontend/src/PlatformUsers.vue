<!--
  平台用户管理页面组件（PlatformUsers）。
  职责：按姓名/邮箱、角色、账号状态和所属租户筛选全平台账号并分页展示，支持启用或停用账号；
  停用当前登录账号后会立即退出登录，停用其他账号只影响登录而不改变角色和租户归属。
  可见角色：仅平台管理员（由路由 meta.roles 限制）。
  主要交互：查询、清除筛选、切换页码、打开确认框并启用/停用账号。
  输入输出：无 props、无 emits；租户筛选项与账号列表均通过 api.js 加载。
-->
<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { api, user, logout } from './api.js'
import Pager from './Pager.vue'
import ConfirmDialog from './ConfirmDialog.vue'
import { roles, roleValues, time } from './policy.js'

// 账号列表状态：当前页数据、总条数、页码、加载中标记与错误信息。
const rows = ref([])
const total = ref(0)
const page = ref(1)
const loading = ref(false)
const failure = ref('')

// 筛选条件：姓名或邮箱关键字、角色、账号状态、租户 ID。
const keyword = ref('')
const role = ref('')
const status = ref('')
const tenantId = ref('')

// 租户筛选项：从平台租户接口分页汇总的名称与状态。
const tenants = ref([])
const tenantsLoading = ref(false)
const tenantsError = ref('')

// 启停账号确认框状态：目标账号、提交中标记与错误信息。
const dialogOpen = ref(false)
const pendingRow = ref(null)
const actionBusy = ref(false)
const actionError = ref('')

// 列表请求序号，用于识别并丢弃过期响应，避免旧请求覆盖新筛选结果。
let sequence = 0

/**
 * 是否至少有一个有效筛选条件。
 * 关键字按去除首尾空白后的结果判断；角色、状态、租户 ID 只要非空即视为启用。
 * @returns {boolean} 存在任一筛选条件时为 true，用于显示“清除筛选”和筛选空态。
 */
const filtersActive = computed(() => !!(keyword.value.trim() || role.value || status.value || tenantId.value))

/**
 * 当前确认框中的目标账号是否为当前登录账号。
 * @returns {boolean} 待操作账号 ID 与当前用户 ID 相同时为 true。
 */
const selfPending = computed(() => pendingRow.value?.id === user.value?.id)

/**
 * 根据待操作账号的当前状态生成确认标题文案。
 * @returns {string} 启用态账号显示“停用”，停用态账号显示“启用”；无目标时为空字符串。
 */
const pendingMessage = computed(() => {
  const row = pendingRow.value
  if (!row) return ''
  return `确认${row.status === 'ACTIVE' ? '停用' : '启用'}账号「${row.display_name}」？`
})

/**
 * 根据待操作账号状态及是否为当前账号生成风险说明。
 * 停用当前账号会退出登录；停用其他账号只使登录失效并保留角色与租户；启用则恢复登录能力。
 * @returns {string} 确认框详情文案；无目标时为空字符串。
 */
const pendingDetail = computed(() => {
  const row = pendingRow.value
  if (!row) return ''
  if (row.status === 'ACTIVE') {
    return selfPending.value
      ? '这是你当前登录的账号；停用后你的登录会话会立即失效并被退出登录。'
      : '停用后该账号无法登录，已有登录会话将失效；原角色和租户归属保留，重新启用后可再次登录。'
  }
  return '启用后该账号可重新登录，原角色和租户归属保持不变。'
})

/**
 * 读取全部租户供筛选项使用，分页拉取以避免单页上限截断。
 * 每页请求 100 条，直到返回空页或已收集数量达到接口 total；失败时清空选项并写入 tenantsError。
 * @returns {Promise<void>} 租户选项加载结束后 resolve。
 */
async function loadTenants() {
  tenantsLoading.value = true
  tenantsError.value = ''
  try {
    const all = []
    for (let p = 1; ; p++) {
      const data = await api(`/platform/tenants?page=${p}&page_size=100`)
      const items = Array.isArray(data.items) ? data.items : []
      all.push(...items)
      if (!items.length || all.length >= (Number(data.total) || 0)) break
    }
    tenants.value = all
  } catch (e) {
    tenants.value = []
    tenantsError.value = e.message
  } finally {
    tenantsLoading.value = false
  }
}

/**
 * 按筛选条件分页请求全平台账号，仅采用最新请求结果。
 * 每页 20 条；筛选参数只发送当前非空项，关键字去除首尾空白。
 * 用 sequence 丢弃过期响应；当前页为空且页码超过末页时自动改查最后一页。
 * @param {number} [number=1] - 从 1 开始的页码；非法值回退到 1。
 * @returns {Promise<void>} 当前有效请求处理结束后 resolve。
 */
async function load(number = 1) {
  const wanted = Math.max(1, Number(number) || 1)
  const id = ++sequence
  page.value = wanted
  loading.value = true
  failure.value = ''
  try {
    const query = new URLSearchParams({ page: String(wanted), page_size: '20' })
    const name = keyword.value.trim()
    if (name) query.set('keyword', name)
    if (role.value) query.set('role', role.value)
    if (status.value) query.set('status', status.value)
    if (tenantId.value) query.set('tenant_id', tenantId.value)
    const data = await api(`/platform/users?${query.toString()}`)
    if (id !== sequence) return
    const items = Array.isArray(data.items) ? data.items : []
    total.value = Number(data.total) || 0
    rows.value = items
    const lastPage = Math.max(1, Math.ceil(total.value / 20))
    if (!items.length && wanted > lastPage) {
      page.value = lastPage
      return load(lastPage)
    }
  } catch (e) {
    if (id !== sequence) return
    failure.value = e.message
  } finally {
    if (id === sequence) loading.value = false
  }
}

/**
 * 生命周期回调：组件挂载后加载租户筛选项，并查询第 1 页账号。
 * 两个请求相互独立，各自维护加载与错误状态。
 * @returns {void}
 */
onMounted(() => {
  loadTenants()
  load(1)
})

/**
 * 清除全部筛选并回到第一页。
 * 清空关键字、角色、状态和租户筛选后调用 load(1)；不等待结果。
 * @returns {void}
 */
function clearFilters() {
  keyword.value = ''
  role.value = ''
  status.value = ''
  tenantId.value = ''
  load(1)
}

/**
 * 打开启用或停用账号的确认框。
 * 记录目标账号，清空上次操作错误并显示确认框；实际请求由 confirmToggle 发起。
 * @param {object} row - 目标账号记录，需包含 id、display_name、status。
 * @returns {void}
 */
function askToggle(row) {
  actionError.value = ''
  pendingRow.value = row
  dialogOpen.value = true
}

/**
 * 切换账号状态；停用当前登录账号成功后立即退出，其余情况刷新当前页。
 * 根据目标当前状态决定请求 ACTIVE 或 DISABLED；404 视为数据过期并给出提示后刷新。
 * 其他错误保留确认框并显示 actionError；成功后关闭确认框；停用其他账号则提示并刷新当前页。
 * @returns {Promise<void>} 状态切换流程结束后 resolve。
 */
async function confirmToggle() {
  if (actionBusy.value || !pendingRow.value) return
  const row = pendingRow.value
  const nextStatus = row.status === 'ACTIVE' ? 'DISABLED' : 'ACTIVE'
  actionBusy.value = true
  actionError.value = ''
  let done = false
  let stale = false
  try {
    await api(`/platform/users/${row.id}/status`, { status: nextStatus }, 'PATCH')
    done = true
  } catch (e) {
    if (e.status === 404) {
      ElMessage.warning('账号信息已变化，已重新加载')
      stale = true
    } else {
      actionError.value = e.message
    }
  } finally {
    actionBusy.value = false
  }
  if (!done && !stale) return
  dialogOpen.value = false
  if (done && row.id === user.value?.id && nextStatus === 'DISABLED') {
    ElMessage.success('账号已停用，请重新登录')
    logout()
    return
  }
  if (done) ElMessage.success(nextStatus === 'DISABLED' ? '账号已停用' : '账号已启用')
  await load(page.value)
}

/**
 * 监听确认框开关。
 * 确认框关闭时清空待操作账号和错误，避免下次打开残留上一次目标；打开时不做处理。
 * @param {() => boolean} getter - 读取 dialogOpen 的响应式 getter。
 * @param {(value: boolean) => void} onChange - 在关闭时重置状态的回调。
 * @returns {import('vue').WatchStopHandle} 监听停止句柄，组件卸载时自动停止。
 */
watch(dialogOpen, value => {
  if (!value) {
    pendingRow.value = null
    actionError.value = ''
  }
})
</script>

<template>
  <!-- 页面标题与功能说明。 -->
  <div class="title">
    <div><small>平台管理</small><h1>平台用户</h1></div>
  </div>
  <p class="muted page-note">查看全平台账号并启停账号。停用账号只影响登录，不改变角色与租户归属；移除租户成员请在对应租户的成员页操作。</p>

  <section class="card list">
    <!-- 筛选表单：提交、搜索框清空事件与各下拉框变更都会重新查询第 1 页。 -->
    <form class="filters" @submit.prevent="load(1)">
      <input v-model="keyword" type="search" placeholder="搜索姓名或邮箱" aria-label="搜索姓名或邮箱" maxlength="254" @search="load(1)">
      <select v-model="role" aria-label="角色" @change="load(1)">
        <option value="">全部角色</option>
        <option v-for="value in roleValues" :key="value" :value="value">{{ roles[value] }}</option>
      </select>
      <select v-model="status" aria-label="账号状态" @change="load(1)">
        <option value="">全部状态</option>
        <option value="ACTIVE">已启用</option>
        <option value="DISABLED">已停用</option>
      </select>
      <select v-model="tenantId" aria-label="所属租户" :disabled="tenantsLoading" @change="load(1)">
        <option value="">全部租户</option>
        <option v-for="tenant in tenants" :key="tenant.id" :value="tenant.id">{{ tenant.name }}{{ tenant.status === 'DISABLED' ? '（已停用）' : '' }}</option>
      </select>
      <button :disabled="loading">查询</button>
      <button v-if="filtersActive" type="button" class="link" @click="clearFilters">清除筛选</button>
      <small v-if="tenantsLoading" class="muted">租户筛选项加载中…</small>
      <button v-else-if="tenantsError" type="button" class="link" @click="loadTenants">租户筛选项加载失败，重试</button>
    </form>
    <!-- 账号表格；加载中或请求失败时不渲染表体，由下方状态区接管提示。 -->
    <div class="scroll">
      <table>
        <thead>
          <tr><th>姓名</th><th>邮箱</th><th>角色</th><th>所属租户</th><th>账号状态</th><th>最近登录</th><th>操作</th></tr>
        </thead>
        <tbody v-if="!loading && !failure">
          <tr v-for="row in rows" :key="row.id">
            <td>{{ row.display_name }}<span v-if="row.id === user.id" class="muted">（我）</span></td>
            <td>{{ row.email }}</td>
            <td>{{ roles[row.role] || row.role }}</td>
            <td>
              <template v-if="row.tenant">{{ row.tenant.name }}<span v-if="row.tenant.status === 'DISABLED'" class="muted">（已停用）</span></template>
              <span v-else class="muted">暂未加入</span>
            </td>
            <td><span :class="row.status">{{ row.status === 'ACTIVE' ? '已启用' : '已停用' }}</span></td>
            <td>{{ time(row.last_login_at) }}</td>
            <td>
              <button type="button" class="link" :class="{ warn: row.status === 'ACTIVE' }" @click="askToggle(row)">{{ row.status === 'ACTIVE' ? '停用' : '启用' }}</button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <!-- 加载、失败重试与空数据状态；空数据时区分“筛选无结果”和“暂无账号”。 -->
    <p v-if="loading" class="empty">正在加载…</p>
    <p v-else-if="failure" class="empty">
      {{ failure }}
      <button type="button" @click="load(page)">重试</button>
    </p>
    <div v-else-if="!rows.length" class="empty">
      <template v-if="filtersActive">
        <p>没有符合条件的账号</p>
        <div class="empty-actions"><button type="button" @click="clearFilters">清除筛选</button></div>
      </template>
      <template v-else>
        <p>暂无账号</p>
      </template>
    </div>
    <!-- 仅在请求未失败且当前页有数据时展示分页条。 -->
    <Pager v-if="!failure && rows.length" :total="total" :page="page" :loading="loading" @change="load" />
  </section>

  <!-- 启停账号确认框；标题、说明和按钮文案均由待操作账号状态计算。 -->
  <ConfirmDialog
    v-model="dialogOpen"
    :title="pendingRow?.status === 'ACTIVE' ? '停用账号' : '启用账号'"
    :message="pendingMessage"
    :detail="pendingDetail"
    :confirm-text="pendingRow?.status === 'ACTIVE' ? '停用账号' : '启用账号'"
    :danger="pendingRow?.status === 'ACTIVE'"
    :busy="actionBusy"
    :error="actionError"
    @confirm="confirmToggle"
  />
</template>
