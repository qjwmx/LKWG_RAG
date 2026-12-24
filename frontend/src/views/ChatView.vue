<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { storeToRefs } from 'pinia'
import { useChatStore } from '@/stores/chat'
import { useAuthStore } from '@/stores/auth'
import { useKnowledgeStore } from '@/stores/knowledge'
import type { ChatMessage, SourceDoc } from '@/api/types'
import AppShell from '@/components/layout/AppShell.vue'
import SessionDrawer from '@/components/layout/SessionDrawer.vue'
import MessageList from '@/components/chat/MessageList.vue'
import ChatComposer from '@/components/chat/ChatComposer.vue'
import PipelineProgress from '@/components/chat/PipelineProgress.vue'
import WebToggle from '@/components/chat/WebToggle.vue'
import ChunkViewer from '@/components/knowledge/ChunkViewer.vue'

const chat = useChatStore()
const auth = useAuthStore()
const knowledge = useKnowledgeStore()

// storeToRefs 而不是解构：直接解构 store 会丢掉响应性
const {
  messages,
  sessions,
  sessionId,
  category,
  isStreaming,
  sessionsLoading,
  agents,
  useWeb,
  fastMode,
  webAvailable,
} = storeToRefs(chat)

const drawerOpen = ref(false)
const activeSource = ref<SourceDoc | null>(null)

onMounted(async () => {
  await Promise.all([
    chat.loadSessions(),
    knowledge.loadCategories().catch(() => undefined),
    // 联网可用性：决定「联网搜索」按钮能不能点。
    // 失败不报错——按钮显示不可用即可，不该打扰用户。
    chat.loadWebStatus(),
  ])
})

async function onSend(question: string): Promise<void> {
  await chat.send(question)
  // 新会话要出现在侧栏里，所以答完刷新一次列表
  await chat.loadSessions().catch(() => undefined)
}

async function onSelectSession(id: string): Promise<void> {
  await chat.openSession(id)
  drawerOpen.value = false
}

async function onNewSession(): Promise<void> {
  chat.newSession()
  drawerOpen.value = false
}

async function onRemoveSession(id: string): Promise<void> {
  await chat.deleteSession(id)
}

async function onFeedback(payload: {
  message: ChatMessage
  rating: 'helpful' | 'needs_improvement'
}): Promise<void> {
  try {
    await chat.submitFeedback(payload.message, payload.rating)
  } catch {
    // 反馈失败不打断对话，静默即可——它是可选操作
  }
}

function onOpenSource(source: SourceDoc): void {
  activeSource.value = source
}
</script>

<template>
  <AppShell>
    <!-- daisyUI drawer：侧栏与内容必须是同一个 drawer 下的兄弟节点，
         这是该组件最常见的踩坑点（放错层级会导致侧栏盖不住内容）。 -->
    <div class="drawer lg:drawer-open h-full min-h-0 flex-1 overflow-hidden">
      <input id="session-drawer" v-model="drawerOpen" type="checkbox" class="drawer-toggle" />

      <!-- drawer-content 是"内容区"这一结构层：用 glass-region，
           让消息列表压在磨砂玻璃上而不是直接压在壁纸上。 -->
      <div
        class="drawer-content glass-region flex h-full min-h-0 flex-col"
      >
        <!-- 移动端才显示的开抽屉按钮 -->
        <div
          class="flex items-center gap-2 border-b px-3 py-2 lg:hidden"
          style="border-color: var(--hairline)"
        >
          <label for="session-drawer" class="btn btn-ghost btn-sm btn-square drawer-button">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="h-4 w-4">
              <path d="M3 6h18v2H3V6zm0 5h18v2H3v-2zm0 5h18v2H3v-2z" />
            </svg>
          </label>
          <span class="text-sm ink-muted">历史会话</span>
        </div>

        <!-- 五 Agent 检索进度：只在作答过程中出现 -->
        <PipelineProgress :agents="agents" :active="isStreaming" />

        <MessageList
          :messages="messages"
          :streaming="isStreaming"
          :user-name="auth.displayName"
          @open-source="onOpenSource"
          @feedback="onFeedback"
          @ask="onSend"
        />

        <!-- Perplexity 风格一体化悬浮指令框：分类、快/慢模式、联网全部收进底部工具栏，释放上方大留白 -->
        <ChatComposer
          :streaming="isStreaming"
          @send="onSend"
          @stop="chat.stopStreaming()"
        >
          <template #toolbar>
            <div class="bg-base-content/[0.05] inline-flex shrink-0 gap-0.5 rounded-full p-0.5">
              <button
                type="button"
                class="rounded-full px-2.5 py-0.5 text-[11px] transition-all"
                :class="
                  fastMode ? 'bg-base-100 font-semibold shadow-2xs' : 'ink-subtle hover:text-base-content'
                "
                :disabled="isStreaming"
                title="单次混合检索直出正文，响应更快"
                @click="fastMode = true"
              >
                快速
              </button>
              <button
                type="button"
                class="rounded-full px-2.5 py-0.5 text-[11px] transition-all"
                :class="
                  !fastMode ? 'bg-base-100 font-semibold shadow-2xs' : 'ink-subtle hover:text-base-content'
                "
                :disabled="isStreaming"
                title="五 Agent 拆解 + 并行检索 + 复核"
                @click="fastMode = false"
              >
                深度
              </button>
            </div>

            <select
              v-model="category"
              class="select select-xs bg-base-content/[0.05] rounded-full border-0 text-[11px]"
              title="知识检索范围"
            >
              <option
                v-for="option in knowledge.categories?.filter_options || ['全部']"
                :key="option"
                :value="option"
              >
                范围：{{ option }}
              </option>
            </select>

            <WebToggle v-model="useWeb" :available="webAvailable" :disabled="isStreaming" />
          </template>
        </ChatComposer>
      </div>

      <!-- 侧栏：桌面端常驻，移动端作为抽屉（限定 h-full 防止 daisyUI 默认 100vh 顶出视口） -->
      <div class="drawer-side z-30 h-full">
        <label for="session-drawer" class="drawer-overlay" @click="drawerOpen = false" />
        <SessionDrawer
          :sessions="sessions"
          :current-id="sessionId"
          :loading="sessionsLoading"
          :is-admin="auth.isAdmin"
          @select="onSelectSession"
          @create="onNewSession"
          @remove="onRemoveSession"
        />
      </div>
    </div>

    <ChunkViewer
      v-if="activeSource"
      :source="activeSource"
      @close="activeSource = null"
    />
  </AppShell>
</template>
