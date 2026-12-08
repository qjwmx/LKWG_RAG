<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { rocoApi } from '@/api/roco'
import type { Pet } from '@/api/roco-types'
import { useAuthStore } from '@/stores/auth'
import { useRocoStore } from '@/stores/roco'
import { useTheme } from '@/composables/useTheme'
import PetAvatar from '@/components/roco/PetAvatar.vue'
import AttributeChip from '@/components/roco/AttributeChip.vue'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ (e: 'close'): void }>()

const router = useRouter()
const auth = useAuthStore()
const roco = useRocoStore()
const { theme, toggle: toggleTheme } = useTheme()
const isDark = computed(() => theme.value === 'business')

const query = ref('')
const inputEl = ref<HTMLInputElement | null>(null)
const pets = ref<Pet[]>([])
const loading = ref(false)
const activeIndex = ref(0)
let debounceTimer: number | null = null

interface QuickAction {
  id: string
  label: string
  hint: string
  run: () => void
}

const quickActions = computed<QuickAction[]>(() => {
  const actions: QuickAction[] = [
    {
      id: 'nav-strategy',
      label: '前往「阵容与攻略」',
      hint: '图鉴筛选 · 阵容反查 · AI 攻略',
      run: () => void router.push('/strategy'),
    },
    {
      id: 'nav-chat',
      label: '前往「机制问答」',
      hint: '快速 / 深度混合检索对话',
      run: () => void router.push('/chat'),
    },
    {
      id: 'nav-knowledge',
      label: '前往「知识库管理」',
      hint: '上传文档 · 查看切片',
      run: () => void router.push('/knowledge'),
    },
    {
      id: 'toggle-theme',
      label: isDark.value ? '切换到浅色主题（lofi）' : '切换到深色主题（business）',
      hint: '主题外观',
      run: () => toggleTheme(),
    },
  ]
  if (auth.isAdmin) {
    actions.push({
      id: 'nav-admin',
      label: '前往「管理后台」',
      hint: '用户审批 · 观测追踪',
      run: () => void router.push('/admin/users'),
    })
  }
  const q = query.value.trim().toLowerCase()
  if (!q) return actions
  return actions.filter(
    (a) => a.label.toLowerCase().includes(q) || a.hint.toLowerCase().includes(q),
  )
})

type PaletteItem =
  | { kind: 'pet'; pet: Pet }
  | { kind: 'action'; action: QuickAction }

const flatItems = computed<PaletteItem[]>(() => [
  ...pets.value.map((pet): PaletteItem => ({ kind: 'pet', pet })),
  ...quickActions.value.map((action): PaletteItem => ({ kind: 'action', action })),
])

watch(
  () => props.open,
  async (opened) => {
    if (opened) {
      query.value = ''
      pets.value = []
      activeIndex.value = 0
      await nextTick()
      inputEl.value?.focus()
    }
  },
)

watch(query, (val) => {
  activeIndex.value = 0
  if (debounceTimer !== null) window.clearTimeout(debounceTimer)
  const trimmed = val.trim()
  if (!trimmed) {
    pets.value = []
    loading.value = false
    return
  }
  loading.value = true
  debounceTimer = window.setTimeout(async () => {
    try {
      const res = await rocoApi.pets({ keyword: trimmed, limit: 8 })
      if (query.value.trim() === trimmed) {
        pets.value = res.pets || []
      }
    } catch {
      pets.value = []
    } finally {
      loading.value = false
    }
  }, 160)
})

async function selectPet(pet: Pet): Promise<void> {
  emit('close')
  if (router.currentRoute.value.path !== '/strategy') {
    await router.push('/strategy')
  }
  await roco.selectPet(pet.name)
  await roco.loadLineupsByPet(pet.name)
}

function executeItem(item: PaletteItem): void {
  if (item.kind === 'pet') {
    void selectPet(item.pet)
  } else {
    emit('close')
    item.action.run()
  }
}

function onKeydown(event: KeyboardEvent): void {
  if (!props.open) return
  if (event.key === 'Escape') {
    event.preventDefault()
    emit('close')
    return
  }
  const len = flatItems.value.length
  if (!len) return
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    activeIndex.value = (activeIndex.value + 1) % len
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    activeIndex.value = (activeIndex.value - 1 + len) % len
  } else if (event.key === 'Enter') {
    event.preventDefault()
    const current = flatItems.value[activeIndex.value]
    if (current) executeItem(current)
  }
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onUnmounted(() => window.removeEventListener('keydown', onKeydown))
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-50 flex items-start justify-center bg-black/30 px-4 pt-[12vh] backdrop-blur-xs"
      @click.self="emit('close')"
    >
      <div
        class="glass-panel surface-elevated rise-in w-full max-w-xl overflow-hidden rounded-2xl shadow-2xl"
        role="dialog"
        aria-label="快捷命令面板"
      >
        <!-- 搜索栏 -->
        <div
          class="flex items-center gap-2.5 border-b px-4 py-3"
          style="border-color: var(--hairline)"
        >
          <svg
            xmlns="http://www.w3.org/2000/svg"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
            class="h-4 w-4 shrink-0 ink-subtle"
          >
            <circle cx="11" cy="11" r="7" />
            <path d="M20 20l-3.5-3.5" stroke-linecap="round" />
          </svg>
          <input
            ref="inputEl"
            v-model="query"
            type="text"
            class="flex-1 bg-transparent text-sm outline-none placeholder:opacity-55"
            placeholder="搜索精灵直达阵容，或输入页面名称快速跳转…"
          />
          <span v-if="loading" class="loading loading-spinner loading-xs ink-subtle" />
          <kbd class="tint-neutral rounded px-1.5 py-0.5 text-[10px]">ESC</kbd>
        </div>

        <!-- 结果列表 -->
        <div class="scrollbar-slim max-h-[52vh] overflow-y-auto p-2">
          <div v-if="!flatItems.length" class="py-10 text-center text-xs ink-muted">
            没有匹配的精灵或快捷操作
          </div>

          <template v-else>
            <!-- 精灵结果 -->
            <div v-if="pets.length" class="mb-2">
              <div class="px-2.5 py-1 text-[10px] font-medium uppercase tracking-wider ink-subtle">
                精灵图鉴（回车查阵容）
              </div>
              <button
                v-for="(pet, i) in pets"
                :key="pet.id"
                type="button"
                class="flex w-full items-center gap-3 rounded-xl px-2.5 py-2 text-left transition-colors"
                :class="activeIndex === i ? 'bg-base-content/10' : 'hover:bg-base-content/5'"
                @mouseenter="activeIndex = i"
                @click="selectPet(pet)"
              >
                <PetAvatar
                  :name="pet.name"
                  :src="pet.image_url"
                  :attribute="pet.attributes[0]"
                  size="sm"
                />
                <div class="min-w-0 flex-1">
                  <div class="flex items-center gap-1.5">
                    <span class="truncate text-sm font-medium">{{ pet.name }}</span>
                    <span class="text-[10px] tabular-nums ink-subtle">#{{ pet.no }}</span>
                  </div>
                  <div class="mt-0.5 flex flex-wrap gap-1">
                    <AttributeChip
                      v-for="attr in pet.attributes.slice(0, 2)"
                      :key="attr"
                      :type="attr"
                      size="xs"
                    />
                  </div>
                </div>
                <span class="text-xs font-medium tabular-nums ink-muted">
                  {{ pet.stats?.total ?? '-' }}
                </span>
              </button>
            </div>

            <!-- 快捷导航与动作 -->
            <div v-if="quickActions.length">
              <div class="px-2.5 py-1 text-[10px] font-medium uppercase tracking-wider ink-subtle">
                快捷操作
              </div>
              <button
                v-for="(action, j) in quickActions"
                :key="action.id"
                type="button"
                class="flex w-full items-center justify-between gap-3 rounded-xl px-3 py-2.5 text-left transition-colors"
                :class="
                  activeIndex === pets.length + j ? 'bg-base-content/10' : 'hover:bg-base-content/5'
                "
                @mouseenter="activeIndex = pets.length + j"
                @click="executeItem({ kind: 'action', action })"
              >
                <span class="text-sm font-medium">{{ action.label }}</span>
                <span class="text-[11px] ink-subtle">{{ action.hint }}</span>
              </button>
            </div>
          </template>
        </div>

        <!-- 底部按键提示 -->
        <div
          class="flex items-center justify-between border-t px-4 py-2 text-[10px] ink-subtle"
          style="border-color: var(--hairline)"
        >
          <span>↑↓ 选择 · Enter 确认</span>
          <span>Ctrl + K 随时唤起</span>
        </div>
      </div>
    </div>
  </Teleport>
</template>
