<!--
  租户成员管理页面组件（TenantMembers）。
  职责：展示当前租户名称与状态、邀请码和成员列表；管理角色可修改租户名称、查看/复制/重置邀请码、
  移除普通成员，平台管理员还可任命或解除租户管理员。
  可见角色：平台管理员（由 /platform/tenants/:tenantId/users 进入，可管理全部成员），
  租户管理员（由 /tenant/users 进入，可改名、管理邀请码并移除租户用户），
  租户用户（由 /tenant/users 进入，只读查看成员列表）。租户停用不撤销成员管理与邀请码权限。
  主要交互：刷新身份与列表、编辑租户名称、刷新/复制/重置邀请码、任命/解除管理员、移除成员、分页。
  输入输出：无 props、无 emits；通过路由参数 tenantId 与路由历史 state.tenant 获取租户上下文。
-->
<script setup>
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { api, user, refreshMe } from './api.js'
import InviteCode from './InviteCode.vue'
import Pager from './Pager.vue'
import ConfirmDialog from './ConfirmDialog.vue'
import { roles, homeFor, checkTenantName } from './policy.js'

const route = useRoute()
const router = useRouter()

/**
 * 当前页面对应的租户 ID。
 * 优先使用路由参数 tenantId；租户角色访问 /tenant/users 时回退到本人资料中的租户 ID。
 * @returns {string} 租户 ID；平台管理员刷新页面且路由尚未提供编号时可能为空字符串。
 */
const tenantId = computed(() => route.params.tenantId || user.value?.tenant?.id || '')
/**
 * 当前登录用户是否为平台管理员。
 * @returns {boolean} 角色为 PLATFORM_ADMIN 时为 true。
 */
const isPlatform = computed(() => user.value?.role === 'PLATFORM_ADMIN')
/**
 * 当前登录用户是否为租户管理员。
 * @returns {boolean} 角色为 TENANT_ADMIN 时为 true。
 */
const isAdmin = computed(() => user.value?.role === 'TENANT_ADMIN')
/**
 * 当前用户是否具备租户管理权限。
 * 平台管理员与租户管理员可编辑名称、管理邀请码并执行对应成员操作；租户用户只读。
 * @returns {boolean} 平台管理员或租户管理员为 true。
 */
const canManage = computed(() => isPlatform.value || isAdmin.value)

// 当前租户资料（id、name、status）、平台补查错误与身份核对错误。
const tenant = ref(initialTenant())
const tenantLoadError = ref('')
const identityError = ref('')

// 成员列表状态：当前页数据、总条数、页码、加载中标记与错误。
const rows = ref([])
const total = ref(0)
const page = ref(1)
const loading = ref(false)
const failure = ref('')

// 邀请码状态：当前邀请码、加载中标记、错误与邀请码组件引用（用于标题栏复制）。
const inviteCode = ref('')
const inviteLoading = ref(false)
const inviteError = ref('')
const inviteRef = ref(null)

// 成员操作确认框：提交状态、开关、待执行操作 {type,row} 与错误。
const actionBusy = ref(false)
const dialogOpen = ref(false)
const pending = ref(null)
const pendingError = ref('')

// 修改租户名称对话框：原生 dialog 引用、开关、名称输入、提交状态与错误。
const renameDialog = ref(null)
const renameOpen = ref(false)
const renameName = ref('')
const renameBusy = ref(false)
const renameError = ref('')

// 成员列表与邀请码请求序号，分别用于丢弃各自过期响应。
let sequence = 0
let inviteSequence = 0

/**
 * 当前租户是否已停用。
 * @returns {boolean} 租户状态为 DISABLED 时为 true，用于展示停用横幅。
 */
const tenantDisabled = computed(() => tenant.value?.status === 'DISABLED')
/**
 * 当前页成员中是否存在租户管理员。
 * 仅基于当前分页数据判断，供平台管理员看到“当前页未任命管理员”的提示。
 * @returns {boolean} 当前页至少有一名 TENANT_ADMIN 时为 true。
 */
const hasAdmin = computed(() => rows.value.some(row => row.role === 'TENANT_ADMIN'))

/**
 * 根据待执行操作类型生成确认框标题。
 * @returns {string} appoint/dismiss/remove/invite-reset 对应的中文标题；无待办操作时为空字符串。
 */
const pendingTitle = computed(() => {
  const p = pending.value
  if (!p) return ''
  return { appoint: '任命租户管理员', dismiss: '解除租户管理员任命', remove: '移除成员', 'invite-reset': '重置邀请码' }[p.type] || '确认操作'
})
/**
 * 展示用租户名称，资料尚未加载时回退为“当前租户”。
 * @returns {string} 当前租户名称或回退文案。
 */
const tenantName = computed(() => tenant.value?.name || '当前租户')
/**
 * 根据待执行操作生成确认框主要文案。
 * @returns {string} 包含目标成员显示名或租户名称的确认文案；无待办操作或类型未知时为空字符串。
 */
const pendingMessage = computed(() => {
  const p = pending.value
  if (!p) return ''
  if (p.type === 'appoint') return `将「${p.row.display_name}」任命为「${tenantName.value}」的租户管理员？`
  if (p.type === 'dismiss') return `确认解除「${p.row.display_name}」的租户管理员任命？`
  if (p.type === 'remove') return `确认将「${p.row.display_name}」移出「${tenantName.value}」？`
  if (p.type === 'invite-reset') return `确认重置「${tenantName.value}」的邀请码？`
  return ''
})
/**
 * 根据待执行操作生成影响说明。
 * 任命授权成员管理租户；解除后降为租户用户；移除后转为普通用户；重置后旧邀请码立即失效。
 * @returns {string} 对应操作的详细说明；无待办操作或类型未知时为空字符串。
 */
const pendingDetail = computed(() => {
  const p = pending.value
  if (!p) return ''
  if (p.type === 'appoint') return '任命后该成员可管理本租户名称、邀请码，并移除普通成员。'
  if (p.type === 'dismiss') return '解除后该账号仍是租户用户，可被再次任命。'
  if (p.type === 'remove') return '仅移除租户成员关系，账号保留并转为普通用户，之后可凭有效邀请码重新加入。'
  if (p.type === 'invite-reset') return '旧邀请码将立即失效，已有成员不受影响。'
  return ''
})
/**
 * 根据待执行操作类型生成确认按钮文案。
 * @returns {string} 对应操作按钮文案；无待办操作或类型未知时回退为“确认”。
 */
const pendingConfirmText = computed(() => {
  const p = pending.value
  if (!p) return '确认'
  return { appoint: '任命管理员', dismiss: '解除任命', remove: '移除', 'invite-reset': '重置邀请码' }[p.type] || '确认'
})
/**
 * 是否用危险样式展示确认按钮。
 * 仅移除成员和重置邀请码属于破坏性操作。
 * @returns {boolean} 待执行操作为 remove 或 invite-reset 时为 true。
 */
const pendingDanger = computed(() => pending.value?.type === 'remove' || pending.value?.type === 'invite-reset')

/**
 * 初始化当前租户资料。
 * 优先读取路由历史 state.tenant（由平台租户列表传入），仅采用 id 与当前路由一致的资料；
 * 租户角色回退为本人资料中的 tenant；平台管理员直接刷新且无历史资料时返回 null，由 loadTenant 补查。
 * @returns {{id: string, name: string, status: string}|null} 初始租户资料；无法确定时为 null。
 */
function initialTenant() {
  const passed = window.history.state?.tenant
  if (tenantId.value && passed?.id === tenantId.value) {
    return { id: passed.id, name: passed.name, status: passed.status }
  }
  if (!isPlatform.value && user.value?.tenant?.id === tenantId.value) return { ...user.value.tenant }
  return null
}

/**
 * 按平台租户列表分页查找当前租户资料，避免依赖未定义的单个租户查询接口。
 * 仅平台管理员且 tenantId 非空时执行；force 为 false 且已有同 ID 的带名称资料时跳过查询。
 * 从第 1 页起每页请求 100 条、最多检查 50 页；找到后把 id/name/status 写入 tenant。
 * 未找到或请求失败时写入 tenantLoadError，不抛出异常。
 * @param {boolean} [force=false] - 是否忽略已有租户资料并强制重新查询。
 * @returns {Promise<void>} 查询结束后 resolve。
 */
async function loadTenant(force = false) {
  if (!isPlatform.value || !tenantId.value) return
  if (!force && tenant.value?.id === tenantId.value && tenant.value?.name) return
  tenantLoadError.value = ''
  try {
    for (let p = 1; p <= 50; p++) {
      const data = await api(`/platform/tenants?page=${p}&page_size=100`)
      const items = Array.isArray(data.items) ? data.items : []
      const found = items.find(item => item.id === tenantId.value)
      if (found) {
        tenant.value = { id: found.id, name: found.name, status: found.status }
        return
      }
      if (!items.length || p * 100 >= (Number(data.total) || 0)) break
    }
    tenantLoadError.value = '未找到该租户，可能已被删除'
  } catch (e) {
    tenantLoadError.value = e.message
  }
}

/**
 * 平台直接核对当前账号；租户角色刷新本人资料，若身份或租户变化则回到可访问首页。
 * 平台管理员不调用 refreshMe；租户角色调用失败时记录非 401 错误并返回 false（401 由请求层清理）。
 * 刷新后的角色不再是租户角色或租户 ID 不匹配时，提示并跳转到该用户的新角色首页。
 * 身份有效时把本人租户资料同步到 tenant。
 * @returns {Promise<boolean>} 可以继续加载页面时为 true；无用户、身份刷新失败或已跳转时为 false。
 */
async function syncIdentity() {
  if (!user.value) return false
  if (isPlatform.value) return true
  identityError.value = ''
  try {
    await refreshMe()
  } catch (e) {
    if (e.status !== 401) identityError.value = e.message
    return false
  }
  const me = user.value
  if (!me) return false
  if (!['TENANT_ADMIN', 'TENANT_USER'].includes(me.role) || !me.tenant || me.tenant.id !== tenantId.value) {
    ElMessage.info('当前身份或租户已变化，已返回可访问页面')
    await router.replace(homeFor(me))
    return false
  }
  tenant.value = { ...me.tenant }
  return true
}

/**
 * 加载成员分页；页码超出范围时自动回到最后一页，过期响应不会覆盖新结果。
 * 每页 20 条，使用 sequence 丢弃过期响应；当前页为空且页码超过末页时递归查询最后一页。
 * 失败时写入 failure，不抛出异常。
 * @param {number} [number=1] - 从 1 开始的页码；非法值回退到 1。
 * @returns {Promise<void>} 当前有效请求处理结束后 resolve。
 */
async function load(number = 1) {
  if (!tenantId.value) return
  const wanted = Math.max(1, Number(number) || 1)
  const id = ++sequence
  page.value = wanted
  loading.value = true
  failure.value = ''
  try {
    const query = new URLSearchParams({ page: String(wanted), page_size: '20' })
    const data = await api(`/tenants/${tenantId.value}/users?${query.toString()}`)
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
 * 读取当前租户邀请码，供平台和租户管理员查看复制。
 * 仅在有管理权限且 tenantId 非空时执行；用 inviteSequence 丢弃过期响应，
 * 并在响应时再次确认管理权限仍然存在。失败时清空邀请码并写入 inviteError。
 * @returns {Promise<void>} 邀请码请求处理结束后 resolve。
 */
async function loadInvite() {
  if (!canManage.value || !tenantId.value) return
  const id = ++inviteSequence
  inviteLoading.value = true
  inviteError.value = ''
  try {
    const data = await api(`/tenants/${tenantId.value}/invite-code`)
    if (id !== inviteSequence || !canManage.value) return
    inviteCode.value = data.invite_code || ''
  } catch (e) {
    if (id !== inviteSequence) return
    inviteCode.value = ''
    inviteError.value = e.message
  } finally {
    if (id === inviteSequence) inviteLoading.value = false
  }
}

/**
 * 刷新身份、租户资料、邀请码与成员列表；租户停用不撤销成员管理和邀请码权限。
 * 成员列表加载中时直接返回，避免重复刷新；先核对身份，缺失租户 ID 时提示并回到角色首页。
 * 平台管理员强制补查租户资料；有管理权限时异步刷新邀请码；最后查询成员第 1 页。
 * @returns {Promise<void>} 身份、租户、邀请码与成员加载流程结束后 resolve。
 */
async function refresh() {
  if (loading.value) return
  if (!(await syncIdentity())) return
  if (!tenantId.value) {
    ElMessage.warning('未找到所属租户')
    await router.replace(homeFor(user.value))
    return
  }
  if (isPlatform.value) await loadTenant(true)
  if (canManage.value) loadInvite()
  await load(1)
}

/**
 * 生命周期回调：组件挂载后刷新身份、租户资料、邀请码与成员列表。
 * @returns {Promise<void>} 由 refresh 返回，刷新流程结束后 resolve。
 */
onMounted(refresh)

/**
 * 深度监听当前用户的租户资料。
 * 非平台角色且存在租户时把最新资料同步到当前页 tenant，使改名或启停状态即时显示。
 * @param {() => object|null|undefined} getter - 读取 user.value?.tenant 的响应式 getter。
 * @param {(value: object|undefined) => void} onChange - 同步租户资料的回调。
 * @returns {import('vue').WatchStopHandle} 监听停止句柄，组件卸载时自动停止。
 */
watch(() => user.value?.tenant, value => {
  if (!isPlatform.value && value) tenant.value = { ...value }
}, { deep: true })

/**
 * 监听成员操作确认框开关。
 * 关闭时清空待执行操作和错误；打开时不做处理。
 * @param {() => boolean} getter - 读取 dialogOpen 的响应式 getter。
 * @param {(value: boolean) => void} onChange - 在关闭时重置状态的回调。
 * @returns {import('vue').WatchStopHandle} 监听停止句柄，组件卸载时自动停止。
 */
watch(dialogOpen, value => {
  if (!value) {
    pending.value = null
    pendingError.value = ''
  }
})

/**
 * 监听管理权限变化。
 * 失去管理权限（被解除任命或身份变化）后，丢弃已加载的邀请码并作废进行中的邀请码请求。
 * @param {() => boolean} getter - 读取 canManage 的响应式 getter。
 * @param {(value: boolean) => void} onChange - 权限失效时清理邀请码状态的回调。
 * @returns {import('vue').WatchStopHandle} 监听停止句柄，组件卸载时自动停止。
 */
watch(canManage, value => {
  if (!value) {
    inviteSequence += 1
    inviteCode.value = ''
    inviteError.value = ''
    inviteLoading.value = false
  }
})

/**
 * 打开操作确认框，记录目标成员和操作类型。
 * type 取 appoint（任命管理员）、dismiss（解除任命）、remove（移除成员）或
 * invite-reset（重置邀请码）；重置邀请码不需要目标成员。清空上次错误并显示确认框。
 * @param {'appoint'|'dismiss'|'remove'|'invite-reset'} type - 待执行操作类型。
 * @param {object|null} [row=null] - 目标成员；invite-reset 时为空。
 * @returns {void}
 */
function ask(type, row = null) {
  pendingError.value = ''
  pending.value = { type, row }
  dialogOpen.value = true
}

/**
 * 确认任命、解除任命、移除成员或重置邀请码。404/403/409 时按约定重新加载，其他错误留在确认框内。
 * 重置邀请码调用 POST .../invite-code/reset；任命/解除调用平台角色 PATCH 接口；移除调用成员关系 DELETE 接口。
 * 404、409（ADMIN_REMOVAL_REQUIRES_DEMOTION）或 403 视为数据/权限已变化：关闭确认框、必要时刷新本人资料，
 * 重置邀请码场景重新读取邀请码或平台租户资料，其他场景重载成员列表。成功时提示并重载成员列表。
 * @returns {Promise<void>} 操作及必要的刷新流程结束后 resolve。
 */
async function confirmPending() {
  if (actionBusy.value || !pending.value) return
  const { type, row } = pending.value
  actionBusy.value = true
  pendingError.value = ''
  let done = false
  let stale = false
  try {
    if (type === 'invite-reset') {
      const data = await api(`/tenants/${tenantId.value}/invite-code/reset`, undefined, 'POST')
      inviteCode.value = data?.invite_code || ''
      inviteError.value = ''
      ElMessage.success('邀请码已重置，旧邀请码已失效')
      done = true
    } else if (type === 'appoint' || type === 'dismiss') {
      await api(`/platform/tenants/${tenantId.value}/users/${row.id}/role`, {
        role: type === 'appoint' ? 'TENANT_ADMIN' : 'TENANT_USER',
      }, 'PATCH')
      ElMessage.success(type === 'appoint' ? '已任命为租户管理员' : '已解除租户管理员任命')
      done = true
    } else if (type === 'remove') {
      await api(`/tenants/${tenantId.value}/users/${row.id}/membership`, undefined, 'DELETE')
      ElMessage.success('已移除该成员')
      done = true
    }
  } catch (e) {
    if (e.status === 404) {
      ElMessage.warning(type === 'invite-reset' ? '租户信息已变化，已重新加载' : '成员信息已变化，已重新加载名单')
      stale = true
    } else if (e.status === 409 && e.code === 'ADMIN_REMOVAL_REQUIRES_DEMOTION') {
      ElMessage.warning('该成员已是租户管理员，请先解除任命')
      stale = true
    } else if (e.status === 403) {
      ElMessage.warning(e.message || '权限不足，已重新核对当前身份')
      stale = true
    } else {
      pendingError.value = e.message
    }
  } finally {
    actionBusy.value = false
  }
  if (!done && !stale) return
  dialogOpen.value = false
  if (stale && !isPlatform.value) {
    try { await refreshMe() } catch { /* 401 已在请求层处理 */ }
  }
  if (stale && type === 'invite-reset') {
    if (canManage.value) await loadInvite()
    else if (isPlatform.value) await loadTenant(true)
    return
  }
  await load(page.value)
}

/**
 * 打开修改租户名称对话框。
 * 仅管理角色可打开；以当前租户名称预填并清空错误，等待 DOM 更新后调用原生 showModal。
 * @returns {Promise<void>} 对话框显示流程结束后 resolve。
 */
async function openRename() {
  if (!canManage.value) return
  renameName.value = tenant.value?.name || ''
  renameError.value = ''
  renameOpen.value = true
  await nextTick()
  if (renameDialog.value && !renameDialog.value.open) renameDialog.value.showModal()
}

/**
 * 关闭修改名称对话框；提交期间不关闭。
 * 非提交状态时隐藏表单并关闭仍处于打开状态的原生对话框。
 * @returns {void}
 */
function closeRename() {
  if (renameBusy.value) return
  renameOpen.value = false
  if (renameDialog.value?.open) renameDialog.value.close()
}

/**
 * 提交租户名称修改，成功后同步页面与顶部身份中的租户名称。
 * 名称先经 checkTenantName 校验；与当前名称相同时直接关闭。
 * PATCH /tenants/:id 成功后以响应名称（缺失时回退为提交名称）更新本页 tenant 与状态；
 * 非平台角色同时更新 user.tenant 的名称和状态，使顶部身份立即同步。失败时在对话框内显示错误。
 * @returns {Promise<void>} 保存流程结束后 resolve。
 */
async function submitRename() {
  if (renameBusy.value || !tenantId.value) return
  renameError.value = ''
  let name
  try { name = checkTenantName(renameName.value) } catch (e) {
    renameError.value = e.message
    return
  }
  if (name === tenant.value?.name) {
    closeRename()
    return
  }
  renameBusy.value = true
  let done = false
  try {
    const updated = await api(`/tenants/${tenantId.value}`, { name }, 'PATCH')
    const nextName = updated?.name || name
    tenant.value = { ...(tenant.value || {}), id: tenantId.value, name: nextName, status: updated?.status || tenant.value?.status }
    if (!isPlatform.value && user.value?.tenant) {
      user.value = {
        ...user.value,
        tenant: { ...user.value.tenant, name: nextName, status: updated?.status || user.value.tenant.status },
      }
    }
    ElMessage.success('租户名称已更新')
    done = true
  } catch (e) {
    renameError.value = e.message
  } finally {
    renameBusy.value = false
  }
  if (done) closeRename()
}

/**
 * 复制标题栏的邀请码，复用邀请码组件的剪贴板与手动兜底逻辑。
 * 无邀请码时直接返回；复制成功或失败提示由 InviteCode 组件负责。
 * @returns {void}
 */
function copyInvite() {
  if (!inviteCode.value) return
  inviteRef.value?.copyInvite()
}
</script>

<template>
  <!-- 标题区：展示来源（平台/本租户）、租户名称与启停状态；管理角色可改名和复制邀请码。 -->
  <div class="title">
    <div>
      <small>{{ isPlatform ? '平台管理 · 租户成员' : '本租户 · 成员' }}</small>
      <h1>
        {{ tenant?.name || '租户' }} <span class="slash">/</span> 成员
        <span v-if="tenant?.status" :class="tenant.status" class="title-tag">{{ tenant.status === 'ACTIVE' ? '已启用' : '已停用' }}</span>
      </h1>
    </div>
    <div class="actions">
      <button v-if="canManage" type="button" :disabled="!tenant?.name" @click="openRename">编辑名称</button>
      <button v-if="canManage" type="button" :disabled="!inviteCode" @click="copyInvite">复制邀请码</button>
      <button type="button" :disabled="loading" @click="refresh">{{ loading ? '刷新中…' : '刷新' }}</button>
    </div>
  </div>
  <!-- 身份核对或平台补查租户资料失败时提供重试入口。 -->
  <p v-if="identityError" class="notice-error" role="alert">
    {{ identityError }}
    <button type="button" class="link" @click="refresh">重试</button>
  </p>
  <p v-if="tenantLoadError" class="notice-error" role="alert">
    {{ tenantLoadError }}
    <button type="button" class="link" @click="loadTenant(true)">重试</button>
  </p>
  <!-- 租户停用横幅：仅暂停租户业务，成员管理、邀请码与个人账号仍可用。 -->
  <p v-if="tenantDisabled" class="notice tenant-notice" role="status">
    租户已停用：凭邀请码加入和租户业务（Agent、事故、知识库、审批）暂停；成员名单、邀请码及租户管理仍可使用。
  </p>

  <!-- 邀请码管理区：仅平台管理员和租户管理员可见，可刷新、复制或重置邀请码。 -->
  <section v-if="canManage" class="card invite-panel">
      <div class="section-head">
        <div><small>邀请成员</small><h2>租户邀请码</h2></div>
        <button type="button" class="link" :disabled="inviteLoading" @click="loadInvite">刷新邀请码</button>
      </div>
      <p v-if="inviteLoading && !inviteCode" class="muted">正在读取邀请码…</p>
      <InviteCode v-if="inviteCode" ref="inviteRef" :code="inviteCode" />
      <p v-if="inviteError" role="alert">
        {{ inviteError }}
        <button type="button" class="link" @click="loadInvite">重试</button>
      </p>
      <div class="invite-actions">
        <button v-if="inviteCode" type="button" class="warn" :disabled="inviteLoading || actionBusy" @click="ask('invite-reset')">重置邀请码</button>
      </div>
      <p class="muted small-note">邀请码区分大小写，可重复使用；重置后旧码立即失效，已有成员不受影响。</p>
  </section>

  <!-- 成员列表区：租户用户只读；平台管理员可任命、解除任命和移除，租户管理员只能移除普通成员。 -->
  <section class="card list">
      <div class="section-head list-head">
        <h2>成员</h2>
        <small class="muted">{{ canManage ? '管理本租户成员' : '只读查看本租户成员' }}</small>
      </div>
      <!-- 仅根据当前页判断是否存在管理员，平台管理员可据此提示任命。 -->
      <p v-if="isPlatform && !loading && !failure && rows.length && !hasAdmin" class="notice" role="status">
        暂未任命管理员。当前页成员中没有租户管理员；若该租户尚无管理员，可直接从下方成员中任命。
      </p>
      <!-- 成员表格；加载中或请求失败时不渲染表体，由下方状态区接管提示。 -->
      <div class="scroll">
        <table>
          <thead>
            <tr>
              <th>显示名</th>
              <th>成员 ID</th>
              <th>账号状态</th>
              <th>角色</th>
              <th v-if="canManage">操作</th>
            </tr>
          </thead>
          <tbody v-if="!loading && !failure">
            <tr v-for="row in rows" :key="row.id">
              <td>{{ row.display_name }}</td>
              <td><code class="mono">{{ row.id }}</code></td>
              <td><span :class="row.status">{{ row.status === 'ACTIVE' ? '已启用' : '已停用' }}</span></td>
              <td>{{ roles[row.role] || row.role }}</td>
              <td v-if="canManage">
                <!-- 平台管理员可对租户用户任命/移除，对租户管理员解除任命；租户管理员只能移除租户用户。 -->
                <template v-if="isPlatform">
                  <button v-if="row.role === 'TENANT_USER'" type="button" class="link" :disabled="actionBusy" @click="ask('appoint', row)">任命管理员</button>
                  <button v-if="row.role === 'TENANT_ADMIN'" type="button" class="link" :disabled="actionBusy" @click="ask('dismiss', row)">解除任命</button>
                  <button v-if="row.role === 'TENANT_USER'" type="button" class="link warn" :disabled="actionBusy" @click="ask('remove', row)">移除</button>
                  <span v-if="row.role !== 'TENANT_USER' && row.role !== 'TENANT_ADMIN'" class="muted">—</span>
                </template>
                <template v-else-if="isAdmin">
                  <button v-if="row.role === 'TENANT_USER'" type="button" class="link warn" :disabled="actionBusy" @click="ask('remove', row)">移除</button>
                  <span v-else class="muted">—</span>
                </template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <!-- 加载、失败重试与空成员状态；空成员时向管理角色展示邀请码和相关操作。 -->
      <p v-if="loading" class="empty">正在加载…</p>
      <p v-else-if="failure" class="empty">
        {{ failure }}
        <button type="button" @click="load(page)">重试</button>
      </p>
      <div v-else-if="!rows.length" class="empty">
        <p>该租户还没有成员</p>
        <template v-if="canManage">
          <p class="muted">复制邀请码，邀请用户加入后再任命管理员。</p>
          <div class="empty-actions">
            <InviteCode v-if="inviteCode" :code="inviteCode" />
            <button type="button" :disabled="loading" @click="refresh">刷新</button>
          </div>
        </template>
        <template v-else>
          <p class="muted">该租户暂时没有其他成员。</p>
          <div class="empty-actions"><button type="button" @click="refresh">刷新</button></div>
        </template>
      </div>
      <!-- 仅在请求未失败且当前页有数据时展示分页条。 -->
      <Pager v-if="!failure && rows.length" :total="total" :page="page" :loading="loading" @change="load" />
  </section>

  <!-- 修改租户名称对话框；打开时渲染表单，提交期间禁止取消关闭。 -->
  <dialog ref="renameDialog" @cancel.prevent="closeRename" @close="renameOpen = false">
    <form v-if="renameOpen" @submit.prevent="submitRename">
      <h2>修改租户名称</h2>
      <label>租户名称
        <input v-model="renameName" required minlength="2" maxlength="100" autocomplete="off">
      </label>
      <p v-if="renameError" class="dialog-error" role="alert">{{ renameError }}</p>
      <footer>
        <button type="button" :disabled="renameBusy" @click="closeRename">取消</button>
        <button class="primary" :disabled="renameBusy">{{ renameBusy ? '保存中…' : '保存' }}</button>
      </footer>
    </form>
  </dialog>

  <!-- 成员操作确认框；标题、说明、按钮文案和危险样式由待执行操作类型计算。 -->
  <ConfirmDialog
    v-model="dialogOpen"
    :title="pendingTitle"
    :message="pendingMessage"
    :detail="pendingDetail"
    :confirm-text="pendingConfirmText"
    :danger="pendingDanger"
    :busy="actionBusy"
    :error="pendingError"
    @confirm="confirmPending"
  />
</template>

<style scoped>
/* 标题中的租户状态标签与路径分隔符。 */
.title-tag { font-size: 12px; font-weight: 500; vertical-align: middle; margin-left: 6px; letter-spacing: 0 }
.slash { color: #9aacb1; font-weight: 400 }
/* 邀请码面板与成员列表的间距、标题和说明排版。 */
.invite-panel { margin-bottom: 16px }
.invite-panel h2 { margin-bottom: 8px }
.invite-actions { margin-top: 14px }
.small-note { margin: 14px 0 0; font-size: 13px }
.list-head { padding: 20px 20px 8px }
.list > .notice { margin: 0 20px 14px }
.tenant-notice { margin: 14px 0 16px }
/* 成员 ID 文本与邀请码面板内链接按钮的局部样式。 */
tbody .mono { font-weight: 400 }
.invite-panel .link { background: transparent }
</style>
