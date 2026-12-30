<!--
  应用外壳组件（App）。
  职责：展示品牌标识、按角色生成的主导航、当前用户身份与租户状态、退出登录入口，
  在租户停用时展示全局提示，并通过路由视图渲染当前页面。
  可见角色：所有页面都会挂载本组件；导航项随登录用户的角色变化，租户停用提示对相关角色可见。
  主要交互：点击导航切换页面、点击“退出登录”清理当前标签页会话并返回登录页。
  输入输出：无 props、无自身 emits；通过 api.js 的 user 与 policy.js 的 menu 计算界面状态。
-->
<script setup>
import { computed } from 'vue'
import { user, logout } from './api.js'
import { menu, roles } from './policy.js'

/**
 * 根据当前登录用户的角色计算导航菜单项。
 * 依赖 user.value.role，登录、退出、加入/退出租户或角色变化后自动重新计算。
 * @returns {Array<{to: string, label: string}>} 当前角色可见的菜单项列表。
 */
const items = computed(() => menu(user.value?.role))
</script>
<template>
  <header>
    <div class="wrap bar">
      <!-- 品牌标识，图标仅作装饰，对辅助技术隐藏。 -->
      <strong class="brand">
        <svg width="32" height="32" viewBox="0 0 32 32" aria-hidden="true">
          <rect width="32" height="32" rx="9" fill="#086650"/>
          <path d="M5 17h5l4-8 4 14 4-8h5" stroke="white" stroke-width="2.4" stroke-linejoin="round" fill="none"/>
        </svg>SRE Pilot
      </strong>
      <!-- 登录后显示主导航、账号身份、角色与租户状态；未登录时不渲染。 -->
      <template v-if="user">
        <nav aria-label="主菜单">
          <RouterLink v-for="item in items" :key="item.to" :to="item.to">{{ item.label }}</RouterLink>
        </nav>
        <span class="identity">
          {{ user.display_name }} · {{ roles[user.role] }}<template v-if="user.tenant"> · {{ user.tenant.name }}<template v-if="user.tenant.status === 'DISABLED'">（已停用）</template></template>
        </span>
        <!-- 直接绑定 api.js 的 logout，负责清理当前标签页登录态并跳转登录页。 -->
        <button type="button" class="link" @click="logout">退出登录</button>
      </template>
    </div>
  </header>
  <!-- 租户停用时的全局横幅；成员页与个人账号仍可访问。 -->
  <p v-if="user?.tenant?.status === 'DISABLED'" class="wrap tenant-banner" role="status">租户已停用：凭邀请码加入与租户业务暂停；成员页面与个人账号仍可使用。</p>
  <!-- 路由页面出口；以路径作为 key，使不同路径间的同一组件重新挂载并按新路由加载数据。 -->
  <main class="wrap"><RouterView :key="$route.path"/></main>
</template>
