<script setup lang="ts">
import { ref } from 'vue'

const props = defineProps<{
  disabled?: boolean
  streaming?: boolean
}>()

const emit = defineEmits<{
  (e: 'send', question: string): void
  (e: 'stop'): void
}>()

const text = ref('')
const textarea = ref<HTMLTextAreaElement | null>(null)

function submit(): void {
  const value = text.value.trim()
  if (!value || props.disabled) return
  emit('send', value)
  text.value = ''
  resize()
}

/** Enter 发送，Shift+Enter 换行。这是聊天输入框的通用约定；
 *  输入法组合期间不能触发发送（否则中文选词会误发）。 */
function onKeydown(event: KeyboardEvent): void {
  if (event.key !== 'Enter') return
  if (event.shiftKey) return
  if (event.isComposing) return
  event.preventDefault()
  submit()
}

/** 输入框随内容长高，但不超过 200px（超过就内部滚动） */
function resize(): void {
  const el = textarea.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${Math.min(el.scrollHeight, 200)}px`
}
</script>

<template>
  <!-- 输入区：半透明底而不是 bg-base-100。
       它坐在 ChatView 的 .glass-region 上，所以不需要自己再做模糊
       （底下的模糊已经做过了），只叠一层更实的填充把输入框衬托出来。 -->
  <div class="px-4 pb-4 pt-2 sm:px-6 sm:pb-5">
    <div
      class="surface-elevated mx-auto max-w-3xl rounded-2xl p-3 transition-all focus-within:border-primary/50"
    >
      <textarea
        ref="textarea"
        v-model="text"
        rows="2"
        class="scrollbar-slim max-h-[180px] w-full resize-none bg-transparent px-1.5 py-1 text-[15px] leading-relaxed outline-none placeholder:opacity-55"
        placeholder="向洛克王国知识库提问，例如：双属性精灵的克制倍率怎么算？"
        :disabled="disabled"
        @keydown="onKeydown"
        @input="resize"
      />

      <div
        class="mt-2 flex flex-wrap items-center justify-between gap-2 border-t pt-2.5"
        style="border-color: var(--hairline)"
      >
        <div class="flex flex-wrap items-center gap-2">
          <slot name="toolbar" />
        </div>

        <div class="flex items-center gap-2">
          <span class="hidden text-[11px] ink-subtle sm:inline">Enter 发送</span>
          <button
            v-if="streaming"
            type="button"
            class="btn btn-error btn-sm btn-circle"
            title="停止生成"
            @click="emit('stop')"
          >
            <span class="block h-2.5 w-2.5 rounded-[2px] bg-current" />
          </button>
          <button
            v-else
            type="button"
            class="btn btn-primary btn-sm btn-circle"
            :disabled="disabled || !text.trim()"
            title="发送"
            @click="submit"
          >
            <svg
              xmlns="http://www.w3.org/2000/svg"
              viewBox="0 0 24 24"
              fill="currentColor"
              class="h-4 w-4"
            >
              <path d="M12 4l-1.41 1.41L16.17 11H4v2h12.17l-5.58 5.59L12 20l8-8-8-8z" />
            </svg>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
