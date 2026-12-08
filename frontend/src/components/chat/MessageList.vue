<script setup lang="ts">
import { ref, toRef, watch } from 'vue'
import type { ChatMessage, SourceDoc } from '@/api/types'
import { useAutoScroll } from '@/composables/useAutoScroll'
import ChatMessageItem from './ChatMessage.vue'

const props = defineProps<{
  messages: ChatMessage[]
  streaming: boolean
  userName: string
}>()

const emit = defineEmits<{
  (e: 'open-source', source: SourceDoc): void
  (e: 'feedback', payload: { message: ChatMessage; rating: 'helpful' | 'needs_improvement' }): void
  (e: 'ask', question: string): void
}>()

const container = ref<HTMLElement | null>(null)
// 用消息数组本身作为滚动触发源：长度变化（新消息）与内容变化（流式追加）都会触发
const { showJumpButton, scrollToBottom, attach } = useAutoScroll(container, toRef(props, 'messages'))

watch(container, (el) => {
  if (el) attach()
})

// 推荐问题**必须能被库里的资料回答**。
// 这三份机制文档（属性克制 / 性格与个体值 / PvP 基础规则）是随项目提供的，
// 所以下面每个问题都对应其中一段——点了就有答案，不会一上来就"资料不足"。
const starters = [
  '双属性精灵的克制倍率怎么算？',
  '机械系为什么被叫做肉盾属性？',
  '物攻手应该选什么性格？',
  '一套 PvP 阵容通常需要哪几种角色？',
]
</script>

<template>
  <div class="relative flex-1 overflow-hidden">
    <div ref="container" class="scrollbar-slim h-full overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-3xl">
        <!-- Apple / Notion / Perplexity 极简欢迎页：大留白 + 清晰排版 -->
        <div
          v-if="!messages.length"
          class="surface-elevated rise-in mt-8 flex flex-col items-center justify-center px-6 py-12 text-center sm:mt-14 sm:px-10 sm:py-14"
        >
          <div
            class="brand-badge mb-5 flex h-12 w-12 items-center justify-center rounded-2xl text-xl font-bold"
          >
            洛
          </div>
          <h2 class="text-2xl font-semibold tracking-tight sm:text-[28px]">
            {{ userName ? `${userName}，想了解什么机制？` : '洛克王国机制问答' }}
          </h2>
          <p class="mt-2 max-w-md text-sm leading-relaxed ink-muted">
            基于已入库文档进行向量 + 词法混合检索，回答附带可溯源的原文片段。
          </p>

          <div class="mt-8 grid w-full max-w-2xl gap-2.5 sm:grid-cols-2">
            <button
              v-for="(starter, i) in starters"
              :key="starter"
              type="button"
              class="surface surface-interactive rise-in group flex items-center justify-between gap-3 rounded-xl px-4 py-3.5 text-left text-[13px] font-medium"
              :style="{ '--i': String(i) }"
              @click="emit('ask', starter)"
            >
              <span class="leading-snug">{{ starter }}</span>
              <span
                class="ink-subtle shrink-0 text-xs transition-transform duration-150 group-hover:translate-x-0.5 group-hover:text-primary"
              >
                →
              </span>
            </button>
          </div>
        </div>

        <ChatMessageItem
          v-for="message in messages"
          :key="message.id"
          :message="message"
          @open-source="(source) => emit('open-source', source)"
          @feedback="(payload) => emit('feedback', payload)"
        />
      </div>
    </div>

    <!-- 用户往上翻时出现"回到底部"，而不是把他拽回去 -->
    <Transition
      enter-active-class="transition duration-150"
      enter-from-class="opacity-0 translate-y-2"
      leave-active-class="transition duration-150"
      leave-to-class="opacity-0 translate-y-2"
    >
      <button
        v-if="showJumpButton"
        type="button"
        class="btn btn-circle btn-sm border-base-300 bg-base-100 absolute bottom-4 left-1/2 -translate-x-1/2 shadow-md"
        title="回到底部"
        @click="scrollToBottom(true)"
      >
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="h-4 w-4">
          <path d="M12 16l-6-6h12l-6 6z" />
        </svg>
      </button>
    </Transition>
  </div>
</template>
