<!--
  个人账号页面组件（Account）。
  职责：展示个人资料、角色与租户状态，支持修改显示名和密码、刷新资料；
  普通用户可凭邀请码加入租户，租户用户可退出租户，租户管理员可查看本租户邀请码。
  可见角色：所有已登录角色；加入租户区仅普通用户可见，租户身份区仅租户用户与租户管理员可见，
  邀请码仅租户管理员可见，退出租户按钮仅租户用户可见。
  主要交互：保存资料、修改密码、加入/退出租户、复制邀请码、刷新资料、退出登录。
  输入输出：无 props、无 emits；通过 api.js 的 user 与接口函数同步登录态。
-->
<script setup>
import { ref, onMounted } from 'vue'
import { ElMessage } from 'element-plus'
import { user, api, remember, refreshMe, logout } from './api.js'
import InviteCode from './InviteCode.vue'
import ConfirmDialog from './ConfirmDialog.vue'
import { checkPassword, roles, time } from './policy.js'

// 个人资料区：显示名输入、保存中标记与行内错误。
const displayName = ref(user.value?.display_name || '')
const profileBusy = ref(false)
const profileError = ref('')

// 修改密码表单：原密码、新密码、确认密码及提交状态。
const oldPassword = ref('')
const newPassword = ref('')
const repeatPassword = ref('')
const passwordBusy = ref(false)
const passwordError = ref('')

// 普通用户加入租户：邀请码输入、提交状态与错误。
const invite = ref('')
const joinBusy = ref(false)
const joinError = ref('')

// 租户管理员邀请码区：当前邀请码、加载状态与错误。
const tenantCode = ref('')
const codeLoading = ref(false)
const codeError = ref('')

// 顶部资料刷新状态与刷新错误。
const refreshing = ref(false)
const refreshError = ref('')

// 退出租户确认框的打开状态、提交状态与错误。
const leaveOpen = ref(false)
const leaveBusy = ref(false)
const leaveError = ref('')

/**
 * 重新读取本人资料，同步顶部姓名、角色、租户状态及租户管理员可见的邀请码。
 * 已有刷新请求时直接返回；成功后更新 displayName，并在租户管理员身份下重新读取邀请码，
 * 其他角色清空邀请码与错误。非 401 失败写入 refreshError，401 交由请求层清理并跳转。
 * @returns {Promise<void>} 刷新流程结束后 resolve。
 */
async function reload() {
  if (refreshing.value) return
  refreshing.value = true
  refreshError.value = ''
  try {
    const me = await refreshMe()
    displayName.value = me.display_name || ''
    if (me.role === 'TENANT_ADMIN') await loadTenantCode()
    else {
      tenantCode.value = ''
      codeError.value = ''
    }
  } catch (e) {
    if (e.status !== 401) refreshError.value = e.message
  } finally {
    refreshing.value = false
  }
}

/**
 * 生命周期回调：组件挂载后立即刷新本人资料与邀请码。
 * @returns {Promise<void>} 由 reload 返回，完成首次加载后 resolve。
 */
onMounted(reload)

/**
 * 读取租户管理员本租户的当前邀请码，供个人页查看和复制。
 * 仅当前用户为租户管理员且已有租户 ID 时发起请求；失败时清空邀请码并写入 codeError。
 * @returns {Promise<void>} 读取流程结束后 resolve。
 */
async function loadTenantCode() {
  if (user.value?.role !== 'TENANT_ADMIN' || !user.value.tenant?.id) return
  codeLoading.value = true
  codeError.value = ''
  try {
    tenantCode.value = (await api(`/tenants/${user.value.tenant.id}/invite-code`)).invite_code || ''
  } catch (e) {
    tenantCode.value = ''
    codeError.value = e.message
  } finally {
    codeLoading.value = false
  }
}

/**
 * 修改本人显示名，成功后用返回的资料同步顶部姓名。
 * 先校验显示名非空且不超过 50 个 Unicode 字符；与当前显示名相同则不发送请求。
 * 成功后合并接口返回的用户字段并提示；失败时保留输入并写入 profileError。
 * @returns {Promise<void>} 保存流程结束后 resolve。
 */
async function saveProfile() {
  if (profileBusy.value) return
  const name = displayName.value.trim()
  profileError.value = ''
  if (!name) {
    profileError.value = '请输入显示名'
    return
  }
  if ([...name].length > 50) {
    profileError.value = '显示名最多 50 个字符'
    return
  }
  if (name === user.value.display_name) return
  profileBusy.value = true
  try {
    const updated = await api('/auth/me', { display_name: name }, 'PATCH')
    user.value = { ...user.value, ...updated }
    displayName.value = user.value.display_name
    ElMessage.success('资料已更新')
  } catch (e) {
    profileError.value = e.message
  } finally {
    profileBusy.value = false
  }
}

/**
 * 修改本人密码。成功后立即用接口返回的新令牌替换当前标签页令牌，并清空密码输入。
 * 校验原密码非空、新密码符合 checkPassword 规则且不同于原密码；响应必须包含新 token。
 * 若响应同时携带 user 则一并更新当前用户资料；失败时保留输入并写入 passwordError。
 * @returns {Promise<void>} 改密流程结束后 resolve。
 */
async function changePassword() {
  if (passwordBusy.value) return
  passwordError.value = ''
  try {
    if (!oldPassword.value) throw Error('请输入原密码')
    checkPassword(newPassword.value, repeatPassword.value)
    if (newPassword.value === oldPassword.value) throw Error('新密码不能与原密码相同')
    passwordBusy.value = true
    const result = await api('/auth/change-password', {
      old_password: oldPassword.value,
      new_password: newPassword.value,
    })
    if (!result?.token) throw Error('服务响应无效，请重新登录')
    remember(result.token)
    if (result.user) user.value = result.user
    oldPassword.value = newPassword.value = repeatPassword.value = ''
    ElMessage.success('密码已修改')
  } catch (e) {
    passwordError.value = e.message
  } finally {
    passwordBusy.value = false
  }
}

/**
 * 普通用户凭邀请码加入租户。成功后替换令牌和账号资料，菜单随之改为租户用户菜单。
 * 邀请码去除首尾空白后必须非空；接口响应必须同时包含 token 与 user。
 * 成功后清空邀请码输入及管理员邀请码状态，失败时保留输入并写入 joinError。
 * @returns {Promise<void>} 加入流程结束后 resolve。
 */
async function joinTenant() {
  if (joinBusy.value) return
  const code = invite.value.trim()
  joinError.value = ''
  if (!code) {
    joinError.value = '请输入租户邀请码'
    return
  }
  joinBusy.value = true
  try {
    const result = await api('/auth/join-tenant', { invite_code: code })
    if (!result?.token || !result?.user) throw Error('服务响应无效，请重试')
    remember(result.token)
    user.value = result.user
    invite.value = ''
    tenantCode.value = ''
    codeError.value = ''
    ElMessage.success('已加入租户')
  } catch (e) {
    joinError.value = e.message
  } finally {
    joinBusy.value = false
  }
}

/**
 * 打开退出租户确认框。
 * 清空上次错误并显示确认框；实际退出请求由确认后的 leaveTenant 执行。
 * @returns {void}
 */
function openLeave() {
  leaveError.value = ''
  leaveOpen.value = true
}

/**
 * 租户用户主动退出租户。成功后替换令牌和账号资料并转为普通用户菜单，不清理登录态。
 * POST 请求不携带请求体，响应必须同时包含 token 与 user；成功后清空邀请码、加入表单状态并关闭确认框。
 * 失败时保留确认框并把错误写入 leaveError。
 * @returns {Promise<void>} 退出流程结束后 resolve。
 */
async function leaveTenant() {
  if (leaveBusy.value) return
  leaveBusy.value = true
  leaveError.value = ''
  try {
    const result = await api('/auth/leave-tenant', undefined, 'POST')
    if (!result?.token || !result?.user) throw Error('服务响应无效，请重试')
    remember(result.token)
    user.value = result.user
    tenantCode.value = ''
    codeError.value = ''
    leaveOpen.value = false
    invite.value = ''
    joinError.value = ''
    ElMessage.success('已退出租户')
  } catch (e) {
    leaveError.value = e.message
  } finally {
    leaveBusy.value = false
  }
}
</script>

<template>
  <!-- 仅在已有登录用户时渲染个人账号内容。 -->
  <template v-if="user">
    <div class="title">
      <div><small>个人账号</small><h1>{{ user.display_name }}</h1></div>
      <div class="actions">
        <!-- 刷新本人资料与租户管理员邀请码；请求中禁用。 -->
        <button type="button" :disabled="refreshing" @click="reload">{{ refreshing ? '刷新中…' : '刷新资料' }}</button>
        <!-- 退出当前标签页的登录态并回到登录页。 -->
        <button type="button" class="link" @click="logout">退出登录</button>
      </div>
    </div>
    <p v-if="refreshError" class="notice-error" role="alert">
      {{ refreshError }}
      <button type="button" class="link" @click="reload">重试</button>
    </p>
    <div class="account">
      <div class="stack">
        <!-- 个人资料与显示名修改：邮箱、角色、账号状态、租户归属和关键时间只读展示。 -->
        <section class="card">
          <h2>个人资料</h2>
          <dl>
            <dt>邮箱</dt><dd>{{ user.email }}</dd>
            <dt>角色</dt><dd>{{ roles[user.role] }}</dd>
            <dt>账号状态</dt>
            <dd><span :class="user.status">{{ user.status === 'ACTIVE' ? '已启用' : '已停用' }}</span></dd>
            <dt>所属租户</dt>
            <dd>
              <template v-if="user.tenant">
                {{ user.tenant.name }}
                <span :class="user.tenant.status">{{ user.tenant.status === 'ACTIVE' ? '已启用' : '已停用' }}</span>
                <p v-if="user.tenant.status === 'DISABLED'" class="warn-text">租户已停用：凭邀请码加入与租户业务暂停；个人资料、改密及退出登录仍可使用。</p>
              </template>
              <template v-else>暂未加入</template>
            </dd>
            <dt>最近登录</dt><dd>{{ time(user.last_login_at) }}</dd>
            <dt>注册时间</dt><dd>{{ time(user.created_at) }}</dd>
          </dl>
          <form class="rename" @submit.prevent="saveProfile">
            <label>显示名
              <input v-model="displayName" required maxlength="50" autocomplete="nickname">
            </label>
            <button class="primary" :disabled="profileBusy || !displayName.trim() || displayName.trim() === user.display_name">{{ profileBusy ? '保存中…' : '保存资料' }}</button>
          </form>
          <p v-if="profileError" role="alert">{{ profileError }}</p>
        </section>

        <!-- 普通用户专属：凭租户管理员分享的邀请码加入租户。 -->
        <section v-if="user.role === 'USER'" class="card">
          <h2>加入租户</h2>
          <p class="muted">输入租户管理员分享的邀请码，加入后成为租户用户；每个账号最多属于一个租户。</p>
          <form @submit.prevent="joinTenant">
            <label>租户邀请码
              <input v-model.trim="invite" required maxlength="64" autocomplete="off" placeholder="向租户管理员获取邀请码">
            </label>
            <p v-if="joinError" role="alert">{{ joinError }}</p>
            <button class="primary" :disabled="joinBusy || !invite.trim()">{{ joinBusy ? '加入中…' : '加入租户' }}</button>
          </form>
        </section>

        <!-- 租户角色专属：展示所属租户；管理员可查看邀请码，租户用户可主动退出。 -->
        <section v-if="user.role === 'TENANT_ADMIN' || user.role === 'TENANT_USER'" class="card">
          <h2>租户与成员身份</h2>
          <dl>
            <dt>所属租户</dt>
            <dd>
              {{ user.tenant?.name }}
              <span v-if="user.tenant" :class="user.tenant.status">{{ user.tenant.status === 'ACTIVE' ? '已启用' : '已停用' }}</span>
              <p v-if="user.tenant?.status === 'DISABLED'" class="warn-text">租户已停用：凭邀请码加入与租户业务暂停；成员页面仍可使用。</p>
            </dd>
          </dl>
          <template v-if="user.role === 'TENANT_ADMIN'">
            <p class="muted">租户管理员需先由平台解除任命，才能退出租户。</p>
            <p>租户邀请码</p>
            <InviteCode v-if="tenantCode" :code="tenantCode" />
            <span v-else-if="codeLoading" class="muted">正在读取邀请码…</span>
            <span v-else-if="!codeError" class="muted">暂无邀请码</span>
            <button v-if="codeError" type="button" class="link" @click="loadTenantCode">重新获取</button>
            <p v-if="codeError" role="alert">{{ codeError }}</p>
            <p class="link-row"><RouterLink class="link" to="/tenant/users">前往本租户成员页管理邀请码和成员</RouterLink></p>
          </template>
          <template v-if="user.role === 'TENANT_USER'">
            <p class="muted">退出后账号保留并转为普通用户，之后可凭新的有效邀请码加入其他租户。</p>
            <button type="button" class="warn" :disabled="leaveBusy" @click="openLeave">退出租户</button>
          </template>
        </section>
      </div>

      <!-- 修改密码表单；成功后由后端轮换令牌，当前标签页自动替换为新令牌。 -->
      <section class="card">
        <h2>修改密码</h2>
        <form @submit.prevent="changePassword">
          <label>原密码
            <input v-model="oldPassword" required type="password" autocomplete="current-password">
          </label>
          <label>新密码
            <input v-model="newPassword" required type="password" autocomplete="new-password" placeholder="8–64 个字符，最多 72 字节">
          </label>
          <label>确认新密码
            <input v-model="repeatPassword" required type="password" autocomplete="new-password">
          </label>
          <p v-if="passwordError" role="alert">{{ passwordError }}</p>
          <button class="primary wide" :disabled="passwordBusy">{{ passwordBusy ? '保存中…' : '保存新密码' }}</button>
        </form>
        <small class="muted">修改成功后当前标签页自动使用新令牌，其他已登录会话需重新登录。</small>
      </section>
    </div>

    <!-- 退出租户确认框；确认后由 leaveTenant 发起请求并负责关闭。 -->
    <ConfirmDialog
      v-model="leaveOpen"
      title="退出租户"
      :message="`确认退出「${user.tenant?.name || ''}」？`"
      detail="退出后账号保留并转为普通用户，需要新的有效邀请码才能重新加入。"
      confirm-text="退出租户"
      danger
      :busy="leaveBusy"
      :error="leaveError"
      @confirm="leaveTenant"
    />
  </template>
</template>
