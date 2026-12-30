<!--
  登录与注册页面组件（Login）。
  职责：完成邮箱密码登录，或注册时校验邮箱格式、演示验证码、显示名、密码与可选邀请码；
  成功后保存令牌和账号资料，并按角色首页跳转。
  可见角色：未登录访客；路由守卫会把已登录用户重定向到其角色首页。
  主要交互：切换登录/注册模式、获取模拟验证码、提交表单、查看接口或页面错误。
  输入输出：无 props、无 emits；通过 api.js 与 policy.js 读写登录态并调用后端接口。
-->
<script setup>
import { ref, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { api, remember, user, takeFlash } from './api.js'
import { checkPassword, email, homeFor } from './policy.js'

const router = useRouter()

// 登录/注册模式：false 为登录，true 为注册；切换时保留邮箱并清空其他输入。
const register = ref(false)
// 登录与注册共用邮箱，以及登录模式使用的当前密码。
const address = ref('')
const currentPassword = ref('')
// 注册表单：新密码、确认密码、显示名和可选邀请码。
const newPassword = ref('')
const repeatPassword = ref('')
const displayName = ref('')
const invite = ref('')

// 模拟邮箱验证状态：verifiedFor 记录已验证的规范化邮箱，code 保存用户输入的验证码。
const code = ref('')
const verifiedFor = ref('')

// 邮箱输入框引用，用于调用浏览器原生 reportValidity 校验。
const emailField = ref(null)
// 提交中标记与页面级错误信息。
const busy = ref(false)
const error = ref('')

/**
 * 生命周期回调：组件挂载后读取并清除登录页一次性提示。
 * 提示由 401 会话失效处理写入，读取后即被清除，只展示一次。
 * @returns {void}
 */
onMounted(() => {
  const message = takeFlash()
  if (message) error.value = message
})

/**
 * 切换登录与注册模式，保留邮箱并清空其他输入及验证状态。
 * 提交期间忽略切换；切换后清空密码、显示名、邀请码、模拟验证码与错误信息。
 * @returns {void}
 */
function toggle() {
  if (busy.value) return
  register.value = !register.value
  currentPassword.value = newPassword.value = repeatPassword.value = ''
  displayName.value = invite.value = code.value = verifiedFor.value = ''
  error.value = ''
}

/**
 * 仅在浏览器内确认邮箱有效并展示演示验证码提示，不发送邮件也不调用后端。
 * 先通过邮箱输入框的原生校验；通过后把 verifiedFor 设为规范化邮箱并清空验证码输入。
 * 邮箱不合法时由浏览器原生校验阻止后续操作。
 * @returns {void}
 */
function mock() {
  if (!emailField.value?.reportValidity()) return
  verifiedFor.value = email(address.value)
  code.value = ''
  error.value = ''
}

/**
 * 修改邮箱后清除模拟验证状态，必须重新获取验证码。
 * 同时清空已输入的验证码，但保留邮箱以外其他表单内容。
 * @returns {void}
 */
function emailChanged() {
  verifiedFor.value = ''
  code.value = ''
}

/**
 * 核对注册信息，生成注册请求体。确认密码与模拟验证码只在前端校验，不进入载荷。
 * 校验顺序：邮箱格式、显示名非空且不超过 50 个字符、已获取模拟验证码且其绑定邮箱与当前邮箱一致、
 * 验证码为 123456、密码符合 checkPassword 规则。邀请码仅在有值时去除首尾空白后加入请求体。
 * @returns {{email: string, display_name: string, password: string, invite_code?: string}} 注册请求体。
 * @throws {Error} 任一字段不符合规则时抛出带中文提示的错误。
 */
function registration() {
  const account = email(address.value)
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(account)) throw Error('请输入有效的邮箱地址')
  const name = displayName.value.trim()
  if (!name) throw Error('请输入显示名')
  if ([...name].length > 50) throw Error('显示名最多 50 个字符')
  if (!verifiedFor.value) throw Error('请先点击「获取模拟验证码」')
  if (verifiedFor.value !== account) throw Error('邮箱已修改，请重新获取模拟验证码')
  if (code.value.trim() !== '123456') throw Error('模拟验证码不正确，请输入 123456')
  checkPassword(newPassword.value, repeatPassword.value)
  const body = { email: account, display_name: name, password: newPassword.value }
  const inviteCode = invite.value.trim()
  if (inviteCode) body.invite_code = inviteCode
  return body
}

/**
 * 提交登录或注册。成功后保存令牌与账号并按角色首页跳转，失败时保留输入并展示接口错误。
 * 登录前仅检查邮箱非空和密码非空；注册先调用 registration 做完整前端校验。
 * 接口返回必须同时包含 token 与 user；成功后写入会话并替换到角色首页，finally 统一解除 busy。
 * @returns {Promise<void>} 登录或注册流程结束（成功跳转，或在页面展示错误）后 resolve。
 */
async function submit() {
  if (busy.value) return
  error.value = ''
  try {
    let result
    if (register.value) {
      const body = registration()
      busy.value = true
      result = await api('/auth/register', body)
    } else {
      if (!address.value.trim()) throw Error('请输入邮箱')
      if (!currentPassword.value) throw Error('请输入密码')
      busy.value = true
      result = await api('/auth/login', { email: email(address.value), password: currentPassword.value })
    }
    if (!result?.token || !result?.user) throw Error('服务响应无效，请重试')
    remember(result.token)
    user.value = result.user
    await router.replace(homeFor(result.user))
  } catch (e) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <!-- 单卡片表单；同一邮箱字段在两种模式间复用，提交由 submit 统一处理。 -->
  <div class="login">
    <form class="card" @submit.prevent="submit">
      <small>SRE PILOT &nbsp; / &nbsp; 运维工作台</small>
      <h1>{{ register ? '注册账号' : '登录工作台' }}</h1>
      <label>邮箱
        <input ref="emailField" v-model.trim="address" type="email" required placeholder="name@company.com" autocomplete="username" maxlength="254" @input="emailChanged">
      </label>
      <template v-if="register">
        <!-- 演示验证码只做浏览器内校验，提示文案明确不会发送邮件。 -->
        <div class="mock-row">
          <button type="button" :disabled="busy" @click="mock">获取模拟验证码</button>
          <small v-if="verifiedFor" role="status">演示验证码 123456，未发送邮件</small>
          <small v-else class="muted">仅用于演示，不会发送邮件。</small>
        </div>
        <label>邮箱验证码
          <input v-model.trim="code" required inputmode="numeric" maxlength="6" autocomplete="one-time-code" placeholder="请输入上方演示验证码">
        </label>
        <label>显示名
          <input v-model.trim="displayName" required maxlength="50" autocomplete="nickname" placeholder="用于页面展示">
        </label>
        <label>密码
          <input v-model="newPassword" required type="password" autocomplete="new-password" placeholder="8–64 个字符，最多 72 字节">
        </label>
        <label>确认密码
          <input v-model="repeatPassword" required type="password" autocomplete="new-password">
        </label>
        <label>邀请码（选填）
          <input v-model.trim="invite" maxlength="64" autocomplete="off" placeholder="留空则以普通用户身份注册">
        </label>
        <small class="muted">邀请码区分大小写，与上方模拟验证码无关。</small>
      </template>
      <!-- 登录模式只需要当前密码；注册模式使用上方的新密码与确认密码。 -->
      <template v-else>
        <label>密码
          <input v-model="currentPassword" required type="password" autocomplete="current-password">
        </label>
      </template>
      <p v-if="error" role="alert">{{ error }}</p>
      <!-- 提交按钮随模式和请求状态切换文案；busy 期间禁用发送。 -->
      <button class="primary wide" :disabled="busy">{{ busy ? (register ? '注册中…' : '登录中…') : (register ? '注册并登录' : '登录') }}</button>
      <!-- 切换模式；提交期间隐藏入口，避免请求进行中改写表单状态。 -->
      <button v-if="!busy" type="button" class="link wide" @click="toggle">{{ register ? '已有账号，返回登录' : '没有账号？立即注册' }}</button>
    </form>
  </div>
</template>

<style scoped>
/* 演示验证码按钮与说明文字的行内布局。 */
.mock-row { display:flex; align-items:center; gap:12px; flex-wrap:wrap; margin-top:14px }
.mock-row small { margin:0 }
</style>
