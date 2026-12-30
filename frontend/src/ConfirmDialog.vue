<!--
  通用确认对话框组件（ConfirmDialog）。
  职责：以原生 dialog 展示标题、确认说明、可选详情与错误，并在提交期间锁定关闭操作。
  可见角色：无固定角色限制，由调用页面通过 v-model 控制；停用账号、移除成员等危险操作复用本组件。
  主要交互：确认时抛出 confirm，取消或原生关闭时把 v-model 置为 false；busy 为 true 时禁止取消和确认。
  输入输出：props 见下方属性声明；emits 为 update:modelValue(boolean) 与 confirm()。
-->
<script setup>
import { ref, watch, nextTick } from 'vue'

/**
 * 确认对话框属性。
 * - modelValue：是否打开，支持 v-model。
 * - title：对话框标题。
 * - message：主要确认文案。
 * - detail：可选的补充说明，空字符串时不显示。
 * - confirmText：确认按钮文案。
 * - cancelText：取消按钮文案。
 * - danger：是否使用危险操作按钮样式。
 * - busy：提交中标记；为 true 时按钮禁用并禁止关闭。
 * - error：父组件传入的提交错误，非空时以 alert 角色显示。
 */
const props = defineProps({
  modelValue: Boolean,
  title: { type: String, default: '确认操作' },
  message: { type: String, default: '' },
  detail: { type: String, default: '' },
  confirmText: { type: String, default: '确认' },
  cancelText: { type: String, default: '取消' },
  danger: Boolean,
  busy: Boolean,
  error: { type: String, default: '' },
})

/**
 * 确认对话框事件。
 * - update:modelValue：请求父组件更新打开状态，参数为 boolean。
 * - confirm：用户确认操作，不携带参数；请求执行与关闭由父组件负责。
 */
const emit = defineEmits(['update:modelValue', 'confirm'])

// 原生 dialog 元素引用，用于调用 showModal/close 同步打开状态。
const dialog = ref(null)

/**
 * 同步原生对话框的打开状态，保证父组件设置 modelValue 后立即显示。
 * 等待下一次 DOM 更新后操作 dialog：打开时优先 showModal，不支持时设置 open 属性；
 * 关闭时调用原生 close。元素尚未渲染时安全返回。
 * @param {boolean} value - 是否应当打开对话框。
 * @returns {Promise<void>} DOM 更新和状态同步完成后 resolve。
 */
async function sync(value) {
  await nextTick()
  const el = dialog.value
  if (!el) return
  if (value && !el.open) {
    if (typeof el.showModal === 'function') el.showModal()
    else el.setAttribute('open', '')
  } else if (!value && el.open) {
    el.close()
  }
}

/**
 * 监听 props.modelValue，并立即同步一次原生 dialog 状态。
 * @param {() => boolean} getter - 读取属性 modelValue 的响应式 getter。
 * @param {(value: boolean) => Promise<void>} onChange - 同步打开状态的回调。
 * @returns {import('vue').WatchStopHandle} 监听停止句柄，组件卸载时自动停止。
 */
watch(() => props.modelValue, sync, { immediate: true })

/**
 * 取消操作；提交期间禁止关闭。
 * @returns {void}
 */
function cancel() {
  if (props.busy) return
  emit('update:modelValue', false)
}

/**
 * 确认操作，由父组件执行请求并负责关闭对话框。
 * busy 为 true 时忽略本次确认，否则只抛出 confirm 事件。
 * @returns {void}
 */
function confirm() {
  if (props.busy) return
  emit('confirm')
}
</script>

<template>
  <!-- 表单仅在打开时渲染；取消与关闭事件回写 v-model，提交交给父组件处理。 -->
  <dialog ref="dialog" @cancel.prevent="cancel" @close="emit('update:modelValue', false)">
    <form v-if="modelValue" method="dialog" @submit.prevent="confirm">
      <h2>{{ title }}</h2>
      <p class="confirm-message">{{ message }}</p>
      <p v-if="detail" class="hint">{{ detail }}</p>
      <p v-if="error" class="dialog-error" role="alert">{{ error }}</p>
      <footer>
        <button type="button" :disabled="busy" @click="cancel">{{ cancelText }}</button>
        <button class="primary" :class="{ danger }" :disabled="busy">{{ busy ? '提交中…' : confirmText }}</button>
      </footer>
    </form>
  </dialog>
</template>

<style scoped>
/* 确认正文的间距与长文本换行。 */
.confirm-message { margin: 14px 0 0; overflow-wrap: anywhere; }
</style>
