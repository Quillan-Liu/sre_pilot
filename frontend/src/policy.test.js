/**
 * 权限策略与表单校验单元测试模块。
 * 覆盖四角色首页、租户停用时的落地页、菜单隔离、前端可见权限，
 * 以及邮箱规范化、密码策略和租户名称校验规则。
 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { home, homeFor, menu, can, roles, roleValues, email, checkPassword, checkTenantName } from './policy.js'

/**
 * 验证四类角色的默认首页、角色编码集合与中文展示名。
 * @returns {void}
 */
test('四角色首页符合权限矩阵', () => {
  assert.equal(home('PLATFORM_ADMIN'), '/platform/tenants')
  assert.equal(home('TENANT_ADMIN'), '/tenant/users')
  assert.equal(home('TENANT_USER'), '/account')
  assert.equal(home('USER'), '/account')
  assert.deepEqual(roleValues.sort(), ['PLATFORM_ADMIN', 'TENANT_ADMIN', 'TENANT_USER', 'USER'].sort())
  assert.equal(roles.PLATFORM_ADMIN, '平台管理员')
})

/**
 * 验证落地页始终只由角色决定，不因租户启用或停用而改变。
 * @returns {void}
 */
test('落地页只由角色决定，不因租户停用改变', () => {
  const active = { role: 'TENANT_ADMIN', tenant: { id: 't1', status: 'ACTIVE' } }
  const disabled = { role: 'TENANT_ADMIN', tenant: { id: 't1', status: 'DISABLED' } }
  assert.equal(homeFor(active), '/tenant/users')
  assert.equal(homeFor(disabled), '/tenant/users')
  assert.equal(homeFor({ role: 'TENANT_USER', tenant: { id: 't1', status: 'ACTIVE' } }), '/account')
  assert.equal(homeFor({ role: 'TENANT_USER', tenant: { id: 't1', status: 'DISABLED' } }), '/account')
  assert.equal(homeFor({ role: 'USER', tenant: null }), '/account')
  assert.equal(homeFor({ role: 'PLATFORM_ADMIN', tenant: null }), '/platform/tenants')
})

/**
 * 验证平台管理员菜单不混入租户入口，租户角色菜单不包含平台入口。
 * @returns {void}
 */
test('平台管理员菜单不包含租户业务入口，租户角色菜单与平台不同', () => {
  const platform = menu('PLATFORM_ADMIN').map(item => item.to)
  assert.deepEqual(platform, ['/platform/tenants', '/platform/users', '/account'])
  for (const role of ['TENANT_ADMIN', 'TENANT_USER']) {
    const items = menu(role).map(item => item.to)
    assert.deepEqual(items, ['/tenant/users', '/account'])
    assert.ok(!items.includes('/platform/tenants'))
    assert.ok(!items.includes('/platform/users'))
  }
  assert.deepEqual(menu('USER').map(item => item.to), ['/account'])
  assert.deepEqual(menu(undefined).map(item => item.to), ['/account'])
})

/**
 * 验证菜单按传入角色即时计算，角色切换后不会残留旧角色的入口。
 * @returns {void}
 */
test('菜单随角色重新计算，角色变化后不保留平台入口', () => {
  const before = menu('TENANT_USER').map(item => item.to)
  const after = menu('PLATFORM_ADMIN').map(item => item.to)
  assert.notDeepEqual(before, after)
  assert.ok(after.includes('/platform/users'))
  assert.ok(!menu('TENANT_USER').some(item => item.to.startsWith('/platform/')))
})

/**
 * 验证各权限辅助函数只放行对应角色与操作目标，并受租户状态约束。
 * @returns {void}
 */
test('权限辅助函数只隐藏无权限操作', () => {
  const platform = { role: 'PLATFORM_ADMIN', tenant: null }
  const tenantAdmin = { role: 'TENANT_ADMIN', tenant: { id: 't1', status: 'ACTIVE' } }
  const tenantUser = { role: 'TENANT_USER', tenant: { id: 't1', status: 'ACTIVE' } }
  const plain = { role: 'USER', tenant: null }
  assert.equal(can.manageTenant(platform), true)
  assert.equal(can.manageTenant(tenantAdmin), true)
  assert.equal(can.manageTenant(tenantUser), false)
  assert.equal(can.appointAdmin(platform), true)
  assert.equal(can.appointAdmin(tenantAdmin), false)
  assert.equal(can.removeMember(platform, { role: 'TENANT_USER' }), true)
  assert.equal(can.removeMember(platform, { role: 'TENANT_ADMIN' }), false)
  assert.equal(can.removeMember(tenantAdmin, { role: 'TENANT_USER' }), true)
  assert.equal(can.removeMember(tenantAdmin, { role: 'TENANT_ADMIN' }), false)
  assert.equal(can.viewMembers(tenantUser), true)
  assert.equal(can.viewMembers(plain), false)
  assert.equal(can.joinTenant(plain), true)
  assert.equal(can.joinTenant(tenantUser), false)
  assert.equal(can.leaveTenant(tenantUser), true)
  assert.equal(can.leaveTenant(tenantAdmin), false)
  assert.equal(can.tenantBusiness(tenantUser), true)
  assert.equal(can.tenantBusiness(platform), false)
  assert.equal(can.tenantAdminBusiness(tenantAdmin), true)
  assert.equal(can.tenantAdminBusiness(tenantUser), false)
  const disabled = { role: 'TENANT_ADMIN', tenant: { id: 't1', status: 'DISABLED' } }
  assert.equal(can.tenantBusiness(disabled), false)
  assert.equal(can.tenantAdminBusiness(disabled), false)
})

/**
 * 验证邮箱规范化、密码长度/字节/空字符/一致性规则及租户名称长度规则。
 * @returns {void}
 */
test('邮箱规范化、密码策略与租户名称校验', () => {
  assert.equal(email('  Name@Company.COM '), 'name@company.com')
  assert.doesNotThrow(() => checkPassword('Abcd1234', 'Abcd1234'))
  assert.doesNotThrow(() => checkPassword('  pass word  '))
  assert.throws(() => checkPassword('short'))
  assert.throws(() => checkPassword('Abcd1234', 'Abcd12345'), /不一致/)
  assert.throws(() => checkPassword('a'.repeat(65)))
  assert.throws(() => checkPassword('密码'.repeat(13)))
  assert.throws(() => checkPassword('abcd\0efgh'))
  assert.throws(() => checkPassword('a'.repeat(30) + '密'.repeat(15)))
  assert.equal(checkTenantName('  杯里商城  '), '杯里商城')
  assert.throws(() => checkTenantName('a'))
  assert.throws(() => checkTenantName('租'.repeat(101)))
})
