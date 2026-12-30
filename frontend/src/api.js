/**
 * 账号中心 API 与会话模块。
 * 统一封装版本化接口请求、当前标签页内的令牌与登录态管理、一次性提示，
 * 以及 401/403 等会话错误的统一处理，供登录页和所有业务页面复用。
 */
import { ref } from 'vue'

/**
 * 当前登录用户资料。
 * 未登录或登录态失效时为 null；角色、租户状态变化后，菜单和路由守卫会据此重新计算。
 * @type {import('vue').Ref<object|null>}
 */
export const user = ref(null)

// 当前标签页的登录令牌与一次性提示存储键，避免不同标签页共享登录态。
const TOKEN_KEY = 'pilot.token'
const FLASH_KEY = 'pilot.flash'

/**
 * 读取当前标签页保存的登录凭据。
 * @returns {string|null} 已保存的 JWT；尚未登录时为 null。
 */
export const token = () => sessionStorage.getItem(TOKEN_KEY)

/**
 * 覆盖当前标签页的登录令牌，用于登录、加入、退出或改密后的后续请求。
 * @param {string} value - 服务端签发的 JWT。
 * @returns {void}
 */
export function remember(value) {
  sessionStorage.setItem(TOKEN_KEY, value)
}

/**
 * 记录一条仅用于登录页展示的提示，避免在整页跳转中丢失。
 * @param {string} message - 待展示的提示文案。
 * @returns {void}
 */
export function flash(message) {
  try { sessionStorage.setItem(FLASH_KEY, message) } catch { /* 浏览器禁用存储时忽略 */ }
}

/**
 * 取出并清除登录页提示。
 * @returns {string|null} 待展示的提示；没有提示时为 null。
 */
export function takeFlash() {
  const message = sessionStorage.getItem(FLASH_KEY)
  sessionStorage.removeItem(FLASH_KEY)
  return message
}

/**
 * 清除当前标签页的令牌和内存中的账号信息，不改变服务端归属。
 * @returns {void}
 */
export function clearSession() {
  sessionStorage.removeItem(TOKEN_KEY)
  user.value = null
}

/**
 * 主动退出登录，仅清理当前标签页的令牌并回到登录页，不改变租户归属。
 * @returns {void}
 */
export function logout() {
  sessionStorage.removeItem(FLASH_KEY)
  clearSession()
  if (location.pathname !== '/login') location.replace('/login')
}

/**
 * 处理受保护请求的 401：清理登录态并留下重新登录提示。
 * @returns {void}
 */
function sessionExpired() {
  clearSession()
  flash('登录状态已失效，请重新登录')
  if (location.pathname !== '/login') location.replace('/login')
}

/**
 * 业务错误码到前端固定提示的映射，命中时优先于服务端返回的 message。
 * @type {Record<string, string>}
 */
const fixedMessages = {
  EMAIL_ALREADY_EXISTS: '该邮箱已注册，请直接登录',
  INVALID_INVITE_CODE: '邀请码不可用，请向管理员确认',
  ADMIN_REMOVAL_REQUIRES_DEMOTION: '请先解除该成员的租户管理员任命',
  TENANT_DISABLED: '租户已停用，租户业务暂停',
}

/**
 * 重新读取本人资料，供路由守卫恢复登录态、403 后核对身份以及成员页身份同步使用。
 * @returns {Promise<object|null>} 更新后的本人资料；接口无内容时为 null，401 时登录态已被清理。
 * @throws {Error} 请求失败时抛出；非 401 错误由调用方决定如何提示。
 */
export async function refreshMe() {
  const me = await api('/auth/me')
  if (me) user.value = me
  return me
}

/**
 * 向版本化接口发送请求。登录和注册不带令牌；其余请求携带当前标签页令牌。
 * 受保护请求 401 时清理登录态；403 时后台重新核对本人资料；无内容响应返回 null。
 * 请求超过 15 秒会中止；没有响应体但状态不是 204 时按无效响应处理。
 * @param {string} path - 相对接口路径，不包含 `/api/v1` 前缀。
 * @param {object|null} [body] - 可选 JSON 请求体；null 或 undefined 表示不发送请求体。
 * @param {string} [method] - HTTP 方法；省略时有请求体用 POST，否则用 GET。
 * @returns {Promise<unknown>} 解析后的 JSON；204 等无内容响应返回 null。
 * @throws {Error} 网络失败、超时、非 2xx、业务错误或响应无效时抛出；
 * HTTP 错误对象附带 status 和可选的业务码 code。
 */
export async function api(path, body, method = body ? 'POST' : 'GET') {
  const current = ['/auth/login', '/auth/register'].includes(path) ? null : token()
  const headers = {}
  if (current) headers.Authorization = 'Bearer ' + current
  if (body !== undefined && body !== null) headers['Content-Type'] = 'application/json'
  let response
  try {
    response = await fetch('/api/v1' + path, {
      method,
      headers,
      body: body === undefined || body === null ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(15000),
    })
  } catch {
    throw Error('服务连接失败，请稍后重试')
  }
  const data = await response.json().catch(() => null)
  if (!response.ok) {
    if (response.status === 401 && current && current === token()) sessionExpired()
    if (response.status === 403 && current && current === token() && path !== '/auth/me') {
      refreshMe().catch(() => {})
    }
    const code = data?.code
    const message = fixedMessages[code] || data?.message || '请求失败，请稍后重试'
    throw Object.assign(Error(message), { status: response.status, code })
  }
  if (data == null && response.status !== 204) throw Error('服务响应无效，请重试')
  return data
}
