<script setup lang="ts">
import { computed, ref } from 'vue'
import type { ChatMessage, SourceDoc } from '@/api/types'
import MarkdownBody from './MarkdownBody.vue'

const props = defineProps<{ message: ChatMessage }>()
const emit = defineEmits<{
  (e: 'open-source', source: SourceDoc): void
  (e: 'feedback', payload: { message: ChatMessage; rating: 'helpful' | 'needs_improvement' }): void
}>()

const isUser = computed(() => props.message.role === 'user')
const showActions = computed(
  () => !isUser.value && !!props.message.qa_log_id && !props.message.streaming,
)
const copied = ref(false)

async function copyAnswer(): Promise<void> {
  if (!props.message.content) return
  try {
    await navigator.clipboard.writeText(props.message.content)
    copied.value = true
    window.setTimeout(() => {
      copied.value = false
    }, 1800)
  } catch {
    // 剪贴板不可用时静默忽略
  }
}

const time = computed(() => {
  if (!props.message.created_at) return ''
  const date = new Date(props.message.created_at)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
})

const cragBadge = computed(() => {
  const c = props.message.crag
  if (!c) return null
  const tags: string[] = []
  if (c.grade === 'correct') {
    tags.push(c.has_domain_context ? '图鉴/图谱直出' : '证据充分')
  } else if (c.grade === 'ambiguous') {
    tags.push('证据偏弱')
  } else {
    tags.push('本地无命中')
  }
  if (c.retried) tags.push('已重写重检')
  if (c.web_fallback) tags.push('联网兜底')
  const inkClass =
    c.grade === 'correct'
      ? 'ink-success'
      : c.grade === 'ambiguous'
        ? 'ink-warning'
        : 'ink-info'
  const pct = Math.round((c.confidence || 0) * 100)
  return {
    text: `CRAG · ${tags.join(' · ')}`,
    inkClass,
    title: `${c.reason}（置信度 ${pct}%）`,
  }
})
</script>

<template>
  <!-- Perplexity / Notion 杂志式阅读排版：用户提问像章节标题，来源横排置顶，正文大留白可读 -->
  <article
    class="rise-in py-3"
    :data-role="isUser ? 'user' : 'assistant'"
  >
    <!-- 用户提问：清爽标题卡片 -->
    <div v-if="isUser" class="surface flex items-start justify-between gap-3 px-4 py-3">
      <p class="whitespace-pre-wrap break-words text-[16px] font-semibold leading-snug tracking-tight">
        {{ message.content }}
      </p>
      <time v-if="time" class="shrink-0 pt-0.5 text-[11px] ink-subtle">{{ time }}</time>
    </div>

    <!-- 助手回答：来源置顶 + 编辑级正文卡片 -->
    <div v-else class="space-y-3">
      <!-- Perplexity 风格来源横排卡片 -->
      <div v-if="message.source_docs?.length" class="space-y-1.5">
        <div class="flex items-center gap-2 px-1 text-[11px] font-medium ink-muted">
          <span>参考来源（{{ message.source_docs.length }}）</span>
          <span class="text-[10px] font-normal ink-subtle">点击查看原文高亮片段</span>
        </div>
        <div class="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
          <button
            v-for="(source, idx) in message.source_docs"
            :key="`${source.document_id}-${source.chunk_index}`"
            type="button"
            class="surface surface-interactive group flex flex-col items-start gap-1 p-2.5 text-left"
            @click="emit('open-source', source)"
          >
            <div class="flex w-full items-center gap-1.5">
              <span class="tint-primary text-primary rounded px-1.5 py-px text-[10px] font-semibold tabular-nums">
                {{ idx + 1 }}
              </span>
              <span class="truncate text-xs font-medium transition-colors group-hover:text-primary">
                {{ source.title }}
              </span>
            </div>
            <p v-if="source.snippet" class="line-clamp-2 text-[11px] leading-relaxed ink-subtle">
              {{ source.snippet }}
            </p>
          </button>
        </div>
      </div>

      <!-- 正文主卡片 -->
      <div
        class="surface px-5 py-4 sm:px-6 sm:py-5"
        :class="message.error ? 'tint-error' : ''"
      >
        <div class="mb-3 flex flex-wrap items-center gap-2 text-[11px] ink-subtle">
          <span class="brand-badge flex h-5 w-5 items-center justify-center rounded-md text-[10px] font-bold">
            AI
          </span>
          <span class="font-medium text-base-content">回答</span>
          <span v-if="message.question_type" class="tint-neutral rounded-full px-2 py-px text-[10px]">
            {{ message.question_type }}
          </span>
          <span
            v-if="cragBadge"
            class="tint-neutral rounded-full px-2 py-px text-[10px] font-medium"
            :class="cragBadge.inkClass"
            :title="cragBadge.title"
          >
            {{ cragBadge.text }}
          </span>
          <time v-if="time" class="ml-auto">{{ time }}</time>
        </div>

        <div v-if="message.error" class="text-sm">
          <p class="font-medium ink-error">回答失败</p>
          <p class="mt-1 text-xs opacity-80">{{ message.error }}</p>
        </div>

        <MarkdownBody
          v-else
          :content="message.content"
          :streaming="message.streaming"
        />

        <div
          v-if="message.streaming && !message.content"
          class="flex items-center gap-2 py-2 text-sm ink-muted"
        >
          <span class="loading loading-dots loading-sm" />
          <span>正在检索知识库并整理回答…</span>
        </div>

        <p v-if="message.web_error" class="mt-3 text-[11px] ink-info">
          {{ message.web_error }}
        </p>

        <!-- 底部安静的操作栏 -->
        <div
          v-if="showActions"
          class="mt-4 flex flex-wrap items-center gap-1 border-t pt-2.5"
          style="border-color: var(--hairline)"
        >
          <button
            type="button"
            class="btn btn-ghost btn-xs gap-1 rounded-full"
            :class="{ 'ink-success': copied }"
            @click="copyAnswer"
          >
            {{ copied ? '已复制' : '复制' }}
          </button>
          <button
            type="button"
            class="btn btn-ghost btn-xs gap-1 rounded-full"
            :class="{ 'ink-success': message.feedback === 'helpful' }"
            :disabled="!!message.feedback"
            @click="emit('feedback', { message, rating: 'helpful' })"
          >
            有帮助
          </button>
          <button
            type="button"
            class="btn btn-ghost btn-xs gap-1 rounded-full"
            :class="{ 'ink-warning': message.feedback === 'needs_improvement' }"
            :disabled="!!message.feedback"
            @click="emit('feedback', { message, rating: 'needs_improvement' })"
          >
            需改进
          </button>
          <span v-if="message.feedback" class="ml-1 text-[11px] ink-muted">已记录反馈</span>
        </div>
      </div>

      <!-- 网络来源（独立分组） -->
      <div v-if="message.web_sources?.length" class="space-y-1.5">
        <div class="flex flex-wrap items-baseline gap-1.5 px-1 text-[11px] font-medium ink-muted">
          <span>网络来源</span>
          <span class="text-[10px] font-normal ink-warning">外部内容 · 未经验证 · 仅供补充参考</span>
        </div>
        <ul class="grid gap-2 sm:grid-cols-2">
          <li v-for="source in message.web_sources" :key="source.url" class="surface p-3">
            <a
              :href="source.url"
              target="_blank"
              rel="noopener noreferrer nofollow"
              class="text-primary text-[13px] font-medium hover:underline"
            >
              {{ source.title }}
            </a>
            <p class="mt-1 line-clamp-2 text-[11px] ink-muted">{{ source.snippet }}</p>
            <p class="mt-1 truncate text-[10px] ink-subtle">{{ source.url }}</p>
          </li>
        </ul>
      </div>
    </div>
  </article>
</template>
