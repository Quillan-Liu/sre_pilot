<!--
  平台租户管理页面组件（TenantList）。
  职责：按名称搜索并分页展示租户，支持创建租户、修改租户名称、启用/停用租户、进入租户成员页；
  创建成功后展示新租户邀请码横幅，直到用户手动收起。
  可见角色：仅平台管理员（由路由 meta.roles 限制）。
  主要交互：查询/清除筛选、创建、编辑、启停租户、复制邀请码、进入成员页、分页。
  输入输出：无 props、无 emits；租户与邀请码数据通过 api.js 读写。
-->
<script setup>
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { api } from './api.js'
import InviteCode from './InviteCode.vue'
import Pager from './Pager.vue'
import ConfirmDialog from './ConfirmDialog.vue'
import { time, checkTenantName } from './policy.js'

const router = useRouter()

// 租户列表状态：当前页数据、总条数、页码、加载中标记与错误。
const rows = ref([])
const total = ref(0)
const page = ref(1)
const loading = ref(false)
const failure = ref('')
// 名称搜索关键字。
const keyword = ref('')

// 创建成功横幅：保存刚创建的租户（含邀请码）；用户可手动收起。
const created = ref(null)

// 创建/改名表单对话框引用、开关、模式（create/rename）、输入、目标、错误与提交状态。
const formDialog = ref(null)
const formOpen = ref(false)
const formMode = ref('create')
const formName = ref('')
const formTarget = ref(null)
const formError = ref('')
const formBusy = ref(false)

// 启用/停用租户确认框：开关、目标租户、提交状态与错误。
const dialogOpen = ref(false)
const pendingRow = ref(null)
const actionBusy = ref(false)
const actionError = ref('')

// 列表请求序号，用于丢弃过期响应。
let sequence = 0

/**
 * 根据待操作租户的当前状态生成启停确认文案。
 * @returns {string} 启用态租户显示“停用”，停用态租户显示“启用”；无目标时为空字符串。
 */
const pendingMessage = computed(() => {
  const row = pendingRow.value
  if (!row) return ''
  return `确认${row.status === 'ACTIVE' ? '停用' : '启用'}「${row.name}」？`
})

/**
 * 生成启停租户的影响说明。
 * 停用只暂停租户业务，成员仍可登录个人账号；启用恢复业务访问但不自动启用停用的成员账号。
 * @returns {string} 确认框详情文案；无目标时为空字符串。
 */
const pendingDetail = computed(() => {
  const row = pendingRow.value
  if (!row) return ''
  return row.status === 'ACTIVE'
    ? '停用后，成员仍可登录个人账号，租户业务将暂停；可随时重新启用租户。'
    : '启用后恢复租户业务访问；已停用的成员账号不会随之启用。'
})

/**
 * 生成确认按钮文案。
 * @returns {string} 启用态租户为“停用租户”，否则为“启用租户”。
 */
const pendingConfirmText = computed(() => pendingRow.value?.status === 'ACTIVE' ? '停用租户' : '启用租户')

/**
 * 按名称搜索并分页加载租户；仅最新请求可更新页面，页码超出范围时回到最后一页。
 * 每页 20 条；关键字去除首尾空白后作为 keyword 参数。用 sequence 丢弃过期响应。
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
    const data = await api(`/platform/tenants?${query.toString()}`)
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
 * 生命周期回调：组件挂载后加载第 1 页租户列表。
 * @returns {void}
 */
onMounted(() => load(1))

/**
 * 清除名称搜索并回到第一页。
 * @returns {void}
 */
function clearFilter() {
  keyword.value = ''
  load(1)
}

/**
 * 打开创建租户对话框，仅填写名称。
 * 重置为创建模式，清空名称、目标租户与错误，再等待表单对话框显示。
 * @returns {Promise<void>} 表单对话框显示流程完成后 resolve。
 */
async function openCreate() {
  formMode.value = 'create'
  formTarget.value = null
  formName.value = ''
  formError.value = ''
  await showForm()
}

/**
 * 打开修改租户名称对话框。
 * 以目标租户当前名称预填输入框，清空错误后显示表单。
 * @param {object} row - 目标租户，需包含 id 和 name。
 * @returns {Promise<void>} 表单对话框显示流程完成后 resolve。
 */
async function openRename(row) {
  formMode.value = 'rename'
  formTarget.value = row
  formName.value = row.name || ''
  formError.value = ''
  await showForm()
}

/**
 * 显示表单对话框。
 * 先把 formOpen 置为 true，等待 DOM 渲染后调用原生 dialog.showModal；
 * 若对话框已打开则不重复调用。
 * @returns {Promise<void>} DOM 更新与对话框打开操作完成后 resolve。
 */
async function showForm() {
  formOpen.value = true
  await nextTick()
  if (formDialog.value && !formDialog.value.open) formDialog.value.showModal()
}

/**
 * 关闭表单对话框；提交期间不关闭。
 * 非提交状态时把 formOpen 置为 false，并关闭仍处于打开状态的原生对话框。
 * @returns {void}
 */
function closeForm() {
  if (formBusy.value) return
  formOpen.value = false
  if (formDialog.value?.open) formDialog.value.close()
}

/**
 * 提交创建或改名。创建成功后关闭弹窗、清空搜索并回到第一页，同时展示可手动收起的邀请码横幅。
 * 名称先经 checkTenantName 校验；改名且名称未变化时直接关闭。
 * 创建调用 POST /platform/tenants，改名调用 PATCH /tenants/:id。404 时提示并按当前页重载；
 * 创建成功保存返回的租户到 created 横幅并清空关键字后查第 1 页；
 * 改名成功同步当前行和 created 横幅（若为同一租户）后重载当前页。其他失败保留弹窗并显示错误。
 * @returns {Promise<void>} 提交及必要的列表刷新结束后 resolve。
 */
async function submitForm() {
  if (formBusy.value) return
  formError.value = ''
  let name
  try { name = checkTenantName(formName.value) } catch (e) {
    formError.value = e.message
    return
  }
  if (formMode.value === 'rename' && name === formTarget.value?.name) {
    closeForm()
    return
  }
  formBusy.value = true
  let result = null
  let notFound = false
  try {
    result = formMode.value === 'create'
      ? await api('/platform/tenants', { name })
      : await api(`/tenants/${formTarget.value.id}`, { name }, 'PATCH')
  } catch (e) {
    formError.value = e.message
    if (e.status === 404) notFound = true
  } finally {
    formBusy.value = false
  }
  if (notFound) {
    ElMessage.warning('租户信息已变化，已重新加载')
    closeForm()
    await load(page.value)
    return
  }
  if (!result) return
  if (formMode.value === 'create') {
    created.value = result
    keyword.value = ''
    closeForm()
    await load(1)
  } else {
    const nextName = result.name || name
    const row = rows.value.find(item => item.id === formTarget.value?.id)
    if (row) row.name = nextName
    if (created.value?.id === formTarget.value?.id) created.value = { ...created.value, name: nextName }
    ElMessage.success('租户名称已更新')
    closeForm()
    await load(page.value)
  }
}

/**
 * 进入指定租户的成员页，并在路由历史中携带租户资料，刷新时再按编号补查。
 * 通过命名路由 platform-tenant-users 跳转，把 tenantId 放在 params，
 * 并在 history.state.tenant 中传递 id、name、status、invite_code 供成员页首屏使用。
 * @param {object} row - 租户记录，需包含 id、name、status、invite_code。
 * @returns {void}
 */
function enterMembers(row) {
  router.push({
    name: 'platform-tenant-users',
    params: { tenantId: row.id },
    state: { tenant: { id: row.id, name: row.name, status: row.status, invite_code: row.invite_code } },
  })
}

/**
 * 打开启用或停用租户的确认框。
 * 记录目标租户并清空上次错误；实际请求由 confirmStatus 发起。
 * @param {object} row - 目标租户，需包含 id、name、status。
 * @returns {void}
 */
function askStatus(row) {
  actionError.value = ''
  pendingRow.value = row
  dialogOpen.value = true
}

/**
 * 切换租户状态。停用提示成员仍可登录个人账号、租户业务暂停；成功后刷新列表。
 * 根据目标状态 PATCH 为 DISABLED 或 ACTIVE；404 给出数据变化提示并刷新，
 * 其他错误保留确认框并显示 actionError；成功时提示、关闭确认框并重载当前页。
 * @returns {Promise<void>} 状态切换及列表刷新结束后 resolve。
 */
async function confirmStatus() {
  if (actionBusy.value || !pendingRow.value) return
  const row = pendingRow.value
  const status = row.status === 'ACTIVE' ? 'DISABLED' : 'ACTIVE'
  actionBusy.value = true
  actionError.value = ''
  let done = false
  let stale = false
  try {
    await api(`/platform/tenants/${row.id}/status`, { status }, 'PATCH')
    ElMessage.success(status === 'DISABLED' ? '租户已停用' : '租户已启用')
    done = true
  } catch (e) {
    if (e.status === 404) {
      ElMessage.warning('租户信息已变化，已重新加载')
      stale = true
    } else {
      actionError.value = e.message
    }
  } finally {
    actionBusy.value = false
  }
  if (!done && !stale) return
  dialogOpen.value = false
  await load(page.value)
}

/**
 * 监听启停确认框开关。
 * 关闭时清空待操作租户与错误，避免下次打开残留；打开时不做处理。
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
  <!-- 页面标题与创建入口；创建入口同时出现在标题栏和空列表状态中。 -->
  <div class="title">
    <div><small>平台管理</small><h1>租户管理</h1></div>
    <button type="button" class="primary" @click="openCreate">＋ 创建租户</button>
  </div>

  <!-- 创建成功横幅：展示新租户邀请码，可进入成员页或手动收起。 -->
  <section v-if="created" class="card invite-banner" role="status">
    <div class="banner-main">
      <strong>已创建「{{ created.name }}」</strong>
      <InviteCode :code="created.invite_code" />
      <small class="muted">邀请码已自动生成，复制后分享给受邀人；新租户暂未任命管理员。</small>
    </div>
    <div class="banner-actions">
      <button type="button" @click="enterMembers(created)">查看成员</button>
      <button type="button" class="link" @click="created = null">收起</button>
    </div>
  </section>

  <section class="card list">
    <!-- 名称搜索表单；提交与搜索框清空事件都会查询第 1 页。 -->
    <form class="filters" @submit.prevent="load(1)">
      <input v-model="keyword" type="search" placeholder="搜索租户名称" aria-label="搜索租户名称" maxlength="100" @search="load(1)">
      <button :disabled="loading">查询</button>
      <button v-if="keyword.trim()" type="button" class="link" @click="clearFilter">清除筛选</button>
    </form>
    <!-- 租户表格；加载中或请求失败时不渲染表体，由下方状态区接管提示。 -->
    <div class="scroll">
      <table>
        <thead>
          <tr><th>租户名称</th><th>状态</th><th>租户邀请码</th><th>创建时间</th><th>操作</th></tr>
        </thead>
        <tbody v-if="!loading && !failure">
          <tr v-for="row in rows" :key="row.id">
            <td>{{ row.name }}</td>
            <td><span :class="row.status">{{ row.status === 'ACTIVE' ? '已启用' : '已停用' }}</span></td>
            <td><InviteCode :code="row.invite_code" /></td>
            <td>{{ time(row.created_at) }}</td>
            <td>
              <button type="button" class="link" @click="enterMembers(row)">成员</button>
              <button type="button" class="link" @click="openRename(row)">编辑</button>
              <button type="button" class="link" :class="{ warn: row.status === 'ACTIVE' }" @click="askStatus(row)">{{ row.status === 'ACTIVE' ? '停用' : '启用' }}</button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <!-- 加载、失败重试与空数据状态；空数据时区分搜索无结果和尚未创建租户。 -->
    <p v-if="loading" class="empty">正在加载…</p>
    <p v-else-if="failure" class="empty">
      {{ failure }}
      <button type="button" @click="load(page)">重试</button>
    </p>
    <div v-else-if="!rows.length" class="empty">
      <template v-if="keyword.trim()">
        <p>没有找到名称包含「{{ keyword.trim() }}」的租户</p>
        <div class="empty-actions"><button type="button" @click="clearFilter">清除筛选</button></div>
      </template>
      <template v-else>
        <p>还没有租户</p>
        <p class="muted">创建租户后系统会自动生成邀请码，无需先添加管理员或成员。</p>
        <div class="empty-actions"><button type="button" class="primary" @click="openCreate">创建租户</button></div>
      </template>
    </div>
    <!-- 仅在请求未失败且当前页有数据时展示分页条。 -->
    <Pager v-if="!failure && rows.length" :total="total" :page="page" :loading="loading" @change="load" />
  </section>

  <!-- 创建/改名共用表单对话框；打开时渲染表单，提交期间禁止取消关闭。 -->
  <dialog ref="formDialog" @cancel.prevent="closeForm" @close="formOpen = false">
    <form v-if="formOpen" @submit.prevent="submitForm">
      <h2>{{ formMode === 'create' ? '创建租户' : '修改租户名称' }}</h2>
      <label>租户名称
        <input v-model="formName" required minlength="2" maxlength="100" autocomplete="off" placeholder="例如：杯里商城">
      </label>
      <small v-if="formMode === 'create'" class="muted">只填写租户名称；系统会自动生成邀请码，暂不创建管理员或成员。</small>
      <p v-if="formError" class="dialog-error" role="alert">{{ formError }}</p>
      <footer>
        <button type="button" :disabled="formBusy" @click="closeForm">取消</button>
        <button class="primary" :disabled="formBusy">{{ formBusy ? (formMode === 'create' ? '创建中…' : '保存中…') : (formMode === 'create' ? '创建' : '保存') }}</button>
      </footer>
    </form>
  </dialog>

  <!-- 启停租户确认框；文案和危险样式由待操作租户状态计算。 -->
  <ConfirmDialog
    v-model="dialogOpen"
    :title="pendingRow?.status === 'ACTIVE' ? '停用租户' : '启用租户'"
    :message="pendingMessage"
    :detail="pendingDetail"
    :confirm-text="pendingConfirmText"
    :danger="pendingRow?.status === 'ACTIVE'"
    :busy="actionBusy"
    :error="actionError"
    @confirm="confirmStatus"
  />
</template>

<style scoped>
/* 创建成功横幅：浅绿色背景、主内容与操作区的弹性布局。 */
.invite-banner { display:flex; gap:16px; align-items:flex-start; flex-wrap:wrap; margin-bottom:16px; padding:18px; background:#edf9f4; border-color:#abdcca; overflow-wrap:anywhere }
.banner-main { display:grid; gap:8px; flex:1; min-width:min(320px,100%) }
.banner-actions { display:flex; gap:8px; align-items:center; flex-wrap:wrap }
.banner-actions .link { background:transparent }
</style>
