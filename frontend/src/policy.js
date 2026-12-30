/**
 * 权限策略与表单校验模块。
 * 集中维护四类角色的展示名、角色首页、导航菜单、前端可见操作，
 * 并提供时间格式化、邮箱规范化、密码和租户名称校验。
 * 这里的权限只用于控制界面展示，最终授权仍由服务端独立校验。
 */

/**
 * 角色编码到中文展示名的映射。
 * @type {Record<'PLATFORM_ADMIN'|'TENANT_ADMIN'|'TENANT_USER'|'USER', string>}
 */
export const roles = {
  PLATFORM_ADMIN: '平台管理员',
  TENANT_ADMIN: '租户管理员',
  TENANT_USER: '租户用户',
  USER: '普通用户',
}

/**
 * 全部角色编码列表，键顺序与 roles 一致，供角色筛选等场景遍历。
 * @type {string[]}
 */
export const roleValues = Object.keys(roles)

/**
 * 按角色选择登录后的默认页面。
 * 平台管理员进入租户管理，租户管理员进入本租户成员页，其余角色进入个人账号页。
 * @param {string|undefined} role - 当前用户角色编码。
 * @returns {string} 平台租户管理、本租户成员或个人账号页路径。
 */
export const home = role => ({ PLATFORM_ADMIN: '/platform/tenants', TENANT_ADMIN: '/tenant/users' }[role] || '/account')

/**
 * 计算登录后、根路径或越权重定向时的落地页。落地页只由角色决定；
 * 租户停用不改变成员管理权限，也不把租户管理员改送到个人账号页。
 * @param {object|null|undefined} account - 本人资料，包含 role 字段。
 * @returns {string} 角色首页路径；资料缺失时回退到个人账号页。
 */
export function homeFor(account) {
  return home(account?.role)
}

/**
 * 按当前角色计算导航菜单；平台管理权限不混入租户菜单，租户用户与租户管理员共用本租户入口。
 * @param {string|undefined} role - 当前用户角色编码。
 * @returns {Array<{to: string, label: string}>} 菜单项列表；未知角色仅返回个人账号入口。
 */
export function menu(role) {
  if (role === 'PLATFORM_ADMIN') {
    return [
      { to: '/platform/tenants', label: '租户管理' },
      { to: '/platform/users', label: '平台用户' },
      { to: '/account', label: '个人账号' },
    ]
  }
  if (role === 'TENANT_ADMIN' || role === 'TENANT_USER') {
    return [
      { to: '/tenant/users', label: '本租户成员' },
      { to: '/account', label: '个人账号' },
    ]
  }
  return [{ to: '/account', label: '个人账号' }]
}

/**
 * 前端可见操作权限；服务端仍独立校验每一步操作。
 * 仅用于隐藏无权限按钮，不代替后端授权。
 * @type {Record<string, (actor: object|null|undefined, target?: object|null) => boolean>}
 */
export const can = {
  /**
   * 管理租户资料、邀请码和移除成员：平台或租户管理员。
   * @param {object|null|undefined} actor - 当前账号，需含 role 字段。
   * @returns {boolean} 平台管理员或租户管理员为 true。
   */
  manageTenant: actor => ['PLATFORM_ADMIN', 'TENANT_ADMIN'].includes(actor?.role),
  /**
   * 任命或解除租户管理员：仅平台。
   * @param {object|null|undefined} actor - 当前账号，需含 role 字段。
   * @returns {boolean} 平台管理员为 true。
   */
  appointAdmin: actor => actor?.role === 'PLATFORM_ADMIN',
  /**
   * 移除成员：平台或租户管理员，且目标只能是租户用户。
   * @param {object|null|undefined} actor - 当前账号，需含 role 字段。
   * @param {object|null|undefined} target - 目标成员，需含 role 字段。
   * @returns {boolean} 操作者有权管理租户且目标为租户用户时为 true。
   */
  removeMember: (actor, target) =>
    ['PLATFORM_ADMIN', 'TENANT_ADMIN'].includes(actor?.role) && target?.role === 'TENANT_USER',
  /**
   * 查看成员：平台、租户管理员、租户用户。
   * @param {object|null|undefined} actor - 当前账号，需含 role 字段。
   * @returns {boolean} 属于任一可查看成员角色时为 true。
   */
  viewMembers: actor => ['PLATFORM_ADMIN', 'TENANT_ADMIN', 'TENANT_USER'].includes(actor?.role),
  /**
   * 凭邀请码加入：仅普通用户。
   * @param {object|null|undefined} actor - 当前账号，需含 role 字段。
   * @returns {boolean} 普通用户为 true。
   */
  joinTenant: actor => actor?.role === 'USER',
  /**
   * 主动退出租户：仅租户用户，管理员须先由平台解除任命。
   * @param {object|null|undefined} actor - 当前账号，需含 role 字段。
   * @returns {boolean} 租户用户为 true。
   */
  leaveTenant: actor => actor?.role === 'TENANT_USER',
  /**
   * 权限矩阵中的业务入口：仅有效租户内的租户角色。
   * @param {object|null|undefined} actor - 当前账号，需含 role 和 tenant.status。
   * @returns {boolean} 租户管理员或租户用户且租户状态为 ACTIVE 时为 true。
   */
  tenantBusiness: actor =>
    ['TENANT_ADMIN', 'TENANT_USER'].includes(actor?.role) && actor?.tenant?.status === 'ACTIVE',
  /**
   * 知识库管理与审批：仅有效租户内的租户管理员。
   * @param {object|null|undefined} actor - 当前账号，需含 role 和 tenant.status。
   * @returns {boolean} 租户管理员且租户状态为 ACTIVE 时为 true。
   */
  tenantAdminBusiness: actor => actor?.role === 'TENANT_ADMIN' && actor?.tenant?.status === 'ACTIVE',
}

/**
 * 按浏览器本地时区转换时间并采用中文 24 小时格式显示。
 * @param {string|null|undefined} value - 接口返回的时间字符串。
 * @returns {string} 格式化后的本地时间；缺失时返回占位符“—”。
 */
export const time = value => value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '—'

/**
 * 去掉邮箱两端空白并统一为小写，使提交地址与验证地址可比较。
 * @param {string} value - 原始邮箱字符串。
 * @returns {string} 去除首尾空白并转为小写后的邮箱。
 */
export const email = value => value.trim().toLowerCase()

/**
 * 检查字符数、UTF-8 字节数、空字符与两次输入的一致性。
 * 长度按 Unicode 字符计数，须为 8–64 个字符且 UTF-8 编码不超过 72 字节；
 * 密码不能包含空字符，确认密码必须与 password 完全一致。
 * @param {string} password - 待设置的密码。
 * @param {string} [repeat=password] - 确认密码，默认与 password 相同。
 * @returns {void}
 * @throws {Error} 长度、字节数、空字符或两次输入不一致时抛出带中文提示的错误。
 */
export function checkPassword(password, repeat = password) {
  const size = [...password].length
  if (size < 8 || size > 64 || new TextEncoder().encode(password).length > 72 || password.includes('\0'))
    throw Error('密码须为 8–64 个字符，最多 72 字节，不能包含空字符')
  if (password !== repeat) throw Error('两次输入的密码不一致')
}

/**
 * 校验租户名称，与后端 2–100 个字符的规则保持一致。
 * 名称在函数内部去除首尾空白，并按 Unicode 字符计数。
 * @param {string} value - 租户名称原始输入。
 * @returns {string} 去除首尾空白后的租户名称。
 * @throws {Error} 名称长度不在 2–100 个字符之间时抛出带中文提示的错误。
 */
export function checkTenantName(value) {
  const name = value.trim()
  const size = [...name].length
  if (size < 2 || size > 100) throw Error('租户名称须为 2–100 个字符')
  return name
}
