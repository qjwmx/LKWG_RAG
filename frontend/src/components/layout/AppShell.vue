<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { systemApi } from '@/api'
import type { HealthResult } from '@/api/types'
import ThemeToggle from './ThemeToggle.vue'
import WallpaperPicker from './WallpaperPicker.vue'
import WallpaperBackdrop from './WallpaperBackdrop.vue'
import CommandPalette from './CommandPalette.vue'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()

const health = ref<HealthResult | null>(null)
const healthDismissed = ref(false)
const paletteOpen = ref(false)

function onGlobalShortcut(event: KeyboardEvent): void {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    paletteOpen.value = !paletteOpen.value
  }
}

/**
 * 降级提示的文案。
 *
 * **不能无条件显示 ``embedding.detail``**：降级可能由嵌入服务、数据库、
 * 未配置 LLM_API_KEY 或 Redis 中的任意一个引起。固定显示嵌入那一句，
 * 会让"其实是 Redis 连不上"被误报成嵌入问题，把人往错的方向引。
 * 所以按实际失败的项挑第一条。
 */
const degradedReason = computed(() => {
  const h = health.value
  if (!h || h.status !== 'degraded') return ''
  if (!h.embedding.ok) return h.embedding.detail
  if (!h.postgres.ok) return h.postgres.detail
  if (!h.llm.ok) return h.llm.detail
  if (!h.redis.ok) return h.redis.detail
  // 各项都 ok 但状态仍是 degraded —— 典型是 hash 伪嵌入
  return h.embedding.detail
})

/** 导航项。管理后台按前缀匹配（它有多个子页），其余精确匹配。 */
const navItems = computed(() => {
  const items = [
    { to: '/strategy', label: '阵容与攻略', prefix: false },
    { to: '/chat', label: '对话', prefix: false },
    { to: '/knowledge', label: '知识库', prefix: false },
  ]
  if (auth.isAdmin) items.push({ to: '/admin/users', label: '管理后台', prefix: true })
  return items
})

function isActive(item: { to: string; prefix: boolean }): boolean {
  if (item.prefix) return route.path.startsWith('/admin')
  return route.path === item.to
}

onMounted(async () => {
  window.addEventListener('keydown', onGlobalShortcut)
  try {
    health.value = await systemApi.health()
  } catch {
    // 健康检查失败不该阻塞界面——它本身就是"用来提示问题"的
  }
})

onUnmounted(() => {
  window.removeEventListener('keydown', onGlobalShortcut)
})

async function logout(): Promise<void> {
  // 先等服务端吊销完成再跳转：否则组件可能在请求发出前就卸载，
  // 令牌没被吊销、用户却以为已经登出。
  await auth.logout()
  router.push('/login')
}
</script>

<template>
  <!-- 壁纸放在最外层，fixed 定位：不参与文档流，内层怎么滚动都不会带着它动。

       注意 .wallpaper 的 z-index 是 0，而下面的内容容器有 z-10——
       必须显式抬起来，否则 fixed 层会盖住内容。

       ★ 内容区**不整体做玻璃**：那样等于又回到"一整块全屏模糊"，
       壁纸照样被糊掉。毛玻璃由各结构元素自己做——
       顶栏是 .glass-chrome，各页的侧栏/内容区各自带 .glass-region。 -->
  <div class="relative flex h-full flex-col">
    <WallpaperBackdrop />

    <div class="relative z-10 flex min-h-0 flex-1 flex-col">
      <!-- 顶栏：glass-chrome（= 结构层玻璃）。
           它是 sticky 的，正文会从下面滚过去，所以必须真的模糊，
           否则文字会清晰地穿过顶栏。 -->
      <header
        class="glass-chrome sticky top-0 z-20 shrink-0 border-b"
        style="border-color: var(--hairline)"
      >
      <div
        class="mx-auto flex max-w-[1600px] items-center justify-between gap-2 px-3 sm:gap-3 sm:px-6"
        style="height: var(--shell-header-h)"
      >
        <!-- 左侧品牌：克制极简 -->
        <RouterLink to="/strategy" class="flex shrink-0 items-center gap-2.5">
          <div
            class="brand-badge flex h-7 w-7 items-center justify-center rounded-lg text-xs font-bold tracking-tight"
          >
            洛
          </div>
          <span class="hidden text-[15px] font-semibold tracking-tight sm:inline">
            洛克王国
            <span class="font-normal ink-subtle">· 世界</span>
          </span>
        </RouterLink>

        <!-- 居中分段胶囊导航（Apple / Notion 极简风，窄屏横向滚动防挤压） -->
        <nav
          class="bg-base-content/[0.05] scrollbar-slim inline-flex max-w-full items-center gap-0.5 overflow-x-auto rounded-full p-1"
          aria-label="主导航"
        >
          <RouterLink
            v-for="item in navItems"
            :key="item.to"
            :to="item.to"
            class="shrink-0 whitespace-nowrap rounded-full px-2.5 py-1 text-xs transition-all sm:px-4 sm:text-[13px]"
            :class="
              isActive(item)
                ? 'bg-base-100 text-base-content font-semibold shadow-xs'
                : 'ink-subtle hover:text-base-content'
            "
          >
            {{ item.label }}
          </RouterLink>
        </nav>

        <!-- 右侧工具：极简图标化 + 全端可用的 Ctrl+K 快捷搜索入口 -->
        <div class="flex shrink-0 items-center gap-1 sm:gap-1.5">
          <button
            type="button"
            class="bg-base-content/[0.05] hover:bg-base-content/[0.09] inline-flex items-center gap-2 rounded-full p-1.5 text-xs transition-colors lg:px-3 lg:py-1"
            title="全局搜索精灵与快捷操作（Ctrl+K）"
            aria-label="全局搜索精灵"
            @click="paletteOpen = true"
          >
            <svg
              xmlns="http://www.w3.org/2000/svg"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              class="h-3.5 w-3.5 ink-subtle"
            >
              <circle cx="11" cy="11" r="7" />
              <path d="M20 20l-3.5-3.5" stroke-linecap="round" />
            </svg>
            <span class="hidden ink-muted lg:inline">搜精灵</span>
            <kbd class="tint-neutral hidden rounded px-1 py-px text-[10px] lg:inline">Ctrl K</kbd>
          </button>
          <WallpaperPicker />
          <ThemeToggle />
          <div class="dropdown dropdown-end">
            <button type="button" tabindex="0" class="btn btn-ghost btn-sm gap-2 rounded-full pl-1.5 pr-2.5">
              <span
                class="tint-primary text-primary flex h-6 w-6 items-center justify-center rounded-full text-[11px] font-semibold"
              >
                {{ (auth.displayName || 'U').slice(0, 1).toUpperCase() }}
              </span>
              <span class="hidden text-xs font-medium md:inline">{{ auth.displayName }}</span>
              <span
                v-if="auth.isAdmin"
                class="tint-primary text-primary rounded px-1 text-[10px] font-medium"
                title="管理员（root）：可管理全部文档与用户"
              >
                root
              </span>
            </button>
            <ul
              tabindex="0"
              class="dropdown-content menu glass-panel rounded-box z-30 mt-2 w-48 p-2 shadow-lg"
            >
              <li class="menu-title text-xs">{{ auth.user?.username }}</li>
              <li><button type="button" @click="logout">退出登录</button></li>
            </ul>
          </div>
        </div>
      </div>

      <!-- 降级提示：任一项依赖异常时都要让用户知道（文案按实际原因取） -->
      <div
        v-if="degradedReason && !healthDismissed"
        class="tint-warning flex items-center gap-2 px-3 py-1.5 text-xs ink-warning"
      >
        <span class="flex-1">{{ degradedReason }}</span>
        <button type="button" class="btn btn-ghost btn-xs" @click="healthDismissed = true">
          知道了
        </button>
      </div>
    </header>

      <main class="flex min-h-0 flex-1 flex-col">
        <slot />
      </main>
    </div>

    <CommandPalette :open="paletteOpen" @close="paletteOpen = false" />
  </div>
</template>
