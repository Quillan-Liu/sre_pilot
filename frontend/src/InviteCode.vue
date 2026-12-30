<!--
  邀请码展示与复制组件（InviteCode）。
  职责：展示租户邀请码；优先使用浏览器剪贴板 API 复制，不可用时选中原文并提示手动复制。
  可见角色：平台管理员、租户管理员（或父页面传入邀请码的其他调用方）；无邀请码时显示占位文案。
  主要交互：点击“复制邀请码”；父组件可通过模板 ref 调用暴露的 copyInvite 方法。
  输入输出：prop code 为邀请码字符串；无 emits，复制结果通过页面提示和 manual 状态反馈。
-->
<script setup>
import { ref, watch } from 'vue'
import { ElMessage } from 'element-plus'

/**
 * 组件属性。
 * code：当前租户邀请码，空字符串表示暂无邀请码。
 */
const props = defineProps({ code: { type: String, default: '' } })

// 邀请码文本节点引用，用于剪贴板不可用时选中原文。
const codeEl = ref(null)
// 是否已进入手动复制兜底状态；父组件传入新邀请码后会自动清除。
const manual = ref(false)

/**
 * 监听父组件传入的邀请码变化。
 * 邀请码更新时收起手动复制提示，恢复正常的复制入口。
 * @param {() => string} getter - 读取 props.code 的响应式 getter。
 * @param {() => void} onChange - 把 manual 重置为 false 的回调。
 * @returns {import('vue').WatchStopHandle} 监听停止句柄，组件卸载时由 Vue 自动停止。
 */
watch(() => props.code, () => { manual.value = false })

/**
 * 选中邀请码原文，便于浏览器禁止剪贴板 API 时手动复制。
 * 读取组件内的 code 元素并创建 DOM Range 全选其文本；元素不存在或浏览器不支持选择 API 时直接返回。
 * @returns {void}
 */
function selectCode() {
  const el = codeEl.value
  if (!el) return
  const selection = window.getSelection?.()
  if (!selection) return
  const range = document.createRange()
  range.selectNodeContents(el)
  selection.removeAllRanges()
  selection.addRange(range)
}

/**
 * 在用户点击后用剪贴板 API 复制邀请码；不可用时选中原文并提示手动复制。
 * 先检查 props.code 与 navigator.clipboard.writeText 是否可用；成功时清除 manual 并提示已复制，
 * 失败时进入 manual 状态、全选邀请码并给出警告，由 catch 捕获剪贴板写入错误。
 * @returns {Promise<void>} 复制流程完成（成功或已进入手动兜底）后 resolve。
 */
async function copyInvite() {
  if (!props.code) return
  try {
    if (!navigator.clipboard?.writeText) throw Error('clipboard unavailable')
    await navigator.clipboard.writeText(props.code)
    manual.value = false
    ElMessage.success('邀请码已复制')
  } catch {
    manual.value = true
    selectCode()
    ElMessage.warning('浏览器不允许自动复制，已选中邀请码，请手动复制')
  }
}

// 暴露 copyInvite，供租户成员页通过模板 ref 触发标题栏的复制按钮。
defineExpose({ copyInvite })
</script>

<template>
  <!-- 有邀请码时展示原文、复制按钮及可选的手动复制提示；否则展示占位文案。 -->
  <span v-if="code" class="invite-code">
    <code ref="codeEl">{{ code }}</code>
    <button type="button" @click="copyInvite">复制邀请码</button>
    <small v-if="manual" class="code-hint" role="status">浏览器不允许自动复制，请选中上方邀请码手动复制（已尝试全选）。</small>
  </span>
  <span v-else class="muted">暂无邀请码</span>
</template>

<style scoped>
/* 邀请码行内布局、代码文本样式与手动复制提示。 */
.invite-code { display:inline-flex;align-items:center;flex-wrap:wrap;gap:10px;max-width:100% }
code { user-select:all;overflow-wrap:anywhere;color:#086650;font-size:15px }
button { padding:4px 9px;color:#086650 }
.code-hint { flex-basis:100%; color:#b33c2e; font-weight:400 }
</style>
