<!--
  分页条组件（Pager）。
  职责：展示总条数与当前页/总页数，提供上一页、下一页按钮。
  可见角色：无角色限制，由列表页面在存在数据且请求未失败时使用。
  主要交互：点击上一页/下一页向父组件抛出 change 事件；加载中或到达边界时禁用对应按钮。
  输入输出：props 为 total、page、pageSize、loading；emits 为 change(number)。
-->
<script setup>
import { computed } from 'vue'

/**
 * 分页组件属性。
 * - total：数据总条数，用于计算总页数和展示总数。
 * - page：当前页码，从 1 开始，由父组件控制。
 * - pageSize：每页条数，用于计算总页数。
 * - loading：请求进行中时禁用翻页按钮。
 */
const props = defineProps({
  total: { type: Number, default: 0 },
  page: { type: Number, default: 1 },
  pageSize: { type: Number, default: 20 },
  loading: Boolean,
})

/**
 * 分页事件声明。
 * change：请求切换到目标页码，参数为从 1 开始的页码，由父组件负责加载数据。
 */
const emit = defineEmits(['change'])

/**
 * 计算总页数，至少为 1 页，避免空数据时显示 0 页。
 * @returns {number} 根据 total 与 pageSize 向上取整后的总页数。
 */
const pages = computed(() => Math.max(1, Math.ceil(props.total / props.pageSize)))
</script>

<template>
  <!-- 上一页/下一页通过 change 事件把目标页码交给父组件，本组件不自行修改 page。 -->
  <footer class="pager">
    共 {{ total }} 条
    <button type="button" :disabled="page <= 1 || loading" @click="emit('change', page - 1)">上一页</button>
    <span>{{ page }} / {{ pages }}</span>
    <button type="button" :disabled="page >= pages || loading" @click="emit('change', page + 1)">下一页</button>
  </footer>
</template>
