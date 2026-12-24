<script setup lang="ts">
import { computed, ref } from 'vue'
import { rocoApi } from '@/api/roco'
import type { GraphLineupCandidate, GraphQueryResult, Pet } from '@/api/roco-types'
import AttributeChip from './AttributeChip.vue'
import { attributeStyle } from './visual'

const props = defineProps<{
  selectedPet: Pet | null
  lineupType: 'pvp' | 'pve'
}>()

const emit = defineEmits<{
  (e: 'select-pet', name: string): void
  (e: 'open-lineup', lineupId: string): void
}>()

const COUNTER_TYPES = ['冰', '火', '水', '草', '龙', '电', '地', '武', '机械', '光', '恶', '幽']
const TACTICAL_TAGS = [
  '先手',
  '提速控速',
  '减伤应对',
  '回复续航',
  '脱离中转',
  '驱散净化',
  '能量操控',
  '免疫天气',
]
const SPEED_OPTIONS = [
  { value: 0, label: '不限速度' },
  { value: 100, label: '≥ 100' },
  { value: 110, label: '≥ 110' },
  { value: 120, label: '≥ 120' },
  { value: 130, label: '≥ 130' },
]

const PRESETS = [
  {
    label: '冰系高速联防',
    query: '既能联防冰系、速度超过120、又常和寂灭骨龙组队的精灵',
  },
  {
    label: '脱离中转回能',
    query: '推荐几个能脱离中转顺便回能量、或者带先手减伤应对的精灵',
  },
  {
    label: '水系高速反制',
    query: '速度超过120且能克制水系的精灵',
  },
  {
    label: '火系续航联防',
    query: '既能反制火系又带回复续航能力的联防精灵',
  },
]

const queryText = ref('')
const selectedCounterType = ref('')
const selectedSpeed = ref(0)
const selectedTags = ref<string[]>([])
const bindAnchor = ref(true)

const loading = ref(false)
const errorMsg = ref('')
const result = ref<GraphQueryResult | null>(null)

function toggleTag(tag: string): void {
  const idx = selectedTags.value.indexOf(tag)
  if (idx >= 0) {
    selectedTags.value.splice(idx, 1)
  } else {
    selectedTags.value.push(tag)
  }
}

const composedQuery = computed(() => {
  const manual = queryText.value.trim()
  if (manual) return manual
  const parts: string[] = []
  if (selectedCounterType.value) parts.push(`反制联防${selectedCounterType.value}系`)
  if (selectedSpeed.value > 0) parts.push(`速度超过${selectedSpeed.value}`)
  if (selectedTags.value.length) parts.push(`具备${selectedTags.value.join('、')}能力`)
  if (bindAnchor.value && props.selectedPet?.name) {
    parts.push(`和${props.selectedPet.name}组队搭配`)
  }
  return parts.join('，')
})

async function runQuery(override?: string): Promise<void> {
  const q = (override ?? composedQuery.value).trim()
  if (!q) {
    errorMsg.value = '请输入查询描述，或点选下方反制属性 / 战术标签。'
    return
  }
  if (override) {
    queryText.value = override
  }
  loading.value = true
  errorMsg.value = ''
  try {
    result.value = await rocoApi.graphQuery({
      q,
      target_pet: bindAnchor.value && props.selectedPet ? props.selectedPet.name : '',
      lineup_type: props.lineupType,
      top_pets: 8,
      top_lineups: 4,
    })
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : '图谱检索失败，请稍后重试'
  } finally {
    loading.value = false
  }
}

function clearFilters(): void {
  queryText.value = ''
  selectedCounterType.value = ''
  selectedSpeed.value = 0
  selectedTags.value = []
  result.value = null
  errorMsg.value = ''
}

function openLineup(lu: GraphLineupCandidate): void {
  emit('open-lineup', lu.id)
}
</script>

<template>
  <div class="mx-auto max-w-6xl space-y-4">
    <!-- 顶部图谱查询构建器 -->
    <section class="surface-elevated space-y-3.5 p-4 sm:p-5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 class="text-sm font-semibold">领域知识图谱多跳反制 & 配队雷达</h2>
          <p class="mt-0.5 text-[11px] ink-muted">
            融合属性克制 × 补盲技能 × 有效出手权（先手/提速） × 8 类 PvP 战术功能 × 实战配招共现（PPR 多跳激活）
          </p>
        </div>
        <button
          v-if="queryText || selectedCounterType || selectedSpeed || selectedTags.length || result"
          type="button"
          class="btn btn-ghost btn-xs"
          @click="clearFilters"
        >
          重置条件
        </button>
      </div>

      <!-- 自然语言输入 -->
      <form class="flex flex-col gap-2 sm:flex-row" @submit.prevent="runQuery()">
        <input
          v-model="queryText"
          type="text"
          class="input input-sm flex-1"
          placeholder="例如：既能联防冰系、速度超过120、又常和寂灭骨龙组队的精灵（留空则按下方标签组合查询）"
        />
        <button
          type="submit"
          class="btn btn-primary btn-sm shrink-0"
          :disabled="loading || !composedQuery"
        >
          <span v-if="loading" class="loading loading-spinner loading-xs" />
          <span>{{ loading ? '图谱推理中…' : '多跳检索' }}</span>
        </button>
      </form>

      <!-- 一键示例（紧凑短胶囊，悬停可见完整问句） -->
      <div class="flex flex-wrap items-center gap-1.5 text-[11px]">
        <span class="ink-subtle">快捷示例：</span>
        <button
          v-for="preset in PRESETS"
          :key="preset.label"
          type="button"
          class="tint-neutral hover:border-primary/40 rounded-full border border-transparent px-2.5 py-0.5 transition-colors"
          :title="preset.query"
          @click="runQuery(preset.query)"
        >
          {{ preset.label }}
        </button>
      </div>

      <!-- 结构化快捷组合条件 -->
      <div class="border-base-content/10 space-y-2.5 border-t pt-3">
        <!-- 反制目标属性：复用全站 18 色验算色板 -->
        <div class="flex flex-wrap items-center gap-1.5">
          <span class="w-16 shrink-0 text-[11px] font-medium ink-muted">反制属性</span>
          <button
            v-for="t in COUNTER_TYPES"
            :key="t"
            type="button"
            class="attr-chip cursor-pointer px-2 py-0.5 transition-all"
            :class="selectedCounterType === t ? 'attr-chip-active shadow-xs' : 'hover:opacity-90'"
            :style="attributeStyle(t)"
            @click="selectedCounterType = selectedCounterType === t ? '' : t"
          >
            {{ t }}系
          </button>
        </div>

        <!-- 战术功能标签 -->
        <div class="flex flex-wrap items-center gap-1.5">
          <span class="w-16 shrink-0 text-[11px] font-medium ink-muted">战术功能</span>
          <button
            v-for="tag in TACTICAL_TAGS"
            :key="tag"
            type="button"
            class="rounded-full border px-2.5 py-0.5 text-[11px] transition-colors"
            :class="
              selectedTags.includes(tag)
                ? 'tint-primary border-primary/50 text-primary font-medium'
                : 'border-base-content/15 ink-muted hover:text-base-content'
            "
            @click="toggleTag(tag)"
          >
            {{ tag }}
          </button>
        </div>

        <!-- 速度线 & 锚点绑定 -->
        <div class="flex flex-wrap items-center gap-3">
          <div class="flex flex-wrap items-center gap-1.5">
            <span class="w-16 shrink-0 text-[11px] font-medium ink-muted">有效速度</span>
            <button
              v-for="opt in SPEED_OPTIONS"
              :key="opt.value"
              type="button"
              class="rounded-full border px-2.5 py-0.5 text-[11px] transition-colors"
              :class="
                selectedSpeed === opt.value
                  ? 'tint-primary border-primary/50 text-primary font-medium'
                  : 'border-base-content/15 ink-muted hover:text-base-content'
              "
              @click="selectedSpeed = opt.value"
            >
              {{ opt.label }}
            </button>
          </div>

          <label
            v-if="selectedPet"
            class="ml-auto flex cursor-pointer items-center gap-1.5 text-[11px] ink-muted"
          >
            <input v-model="bindAnchor" type="checkbox" class="checkbox checkbox-xs checkbox-primary" />
            <span>绑定「{{ selectedPet.name }}」为协同锚点</span>
          </label>
        </div>
      </div>

      <p v-if="errorMsg" class="text-xs ink-error">{{ errorMsg }}</p>
    </section>

    <!-- 检索结果 -->
    <template v-if="result">
      <div v-if="!result.triggered || !result.pets.length" class="surface p-6 text-center text-xs ink-muted">
        未命中符合全部条件的图谱候选精灵，试试放宽速度门槛或减少叠加标签。
      </div>

      <template v-else>
        <!-- 候选精灵卡片网格 -->
        <section class="space-y-2.5">
          <div class="surface flex flex-wrap items-center justify-between gap-2 px-3.5 py-2 text-xs">
            <span class="font-medium">
              图谱推荐候选精灵（{{ result.pets.length }} 只，按 PPR 多跳相关性排序）
            </span>
            <span class="text-[11px] ink-subtle">点击精灵卡片可切换到该精灵的图鉴与投稿阵容</span>
          </div>

          <div class="grid gap-3 md:grid-cols-2">
            <article
              v-for="(pet, idx) in result.pets"
              :key="pet.name"
              class="surface surface-interactive rise-in flex cursor-pointer flex-col gap-2.5 p-4"
              :style="{ '--i': String(idx) }"
              @click="emit('select-pet', pet.name)"
            >
              <div class="flex flex-wrap items-center gap-2">
                <span class="tint-primary text-primary rounded px-1.5 py-0.5 text-[10px] font-semibold tabular-nums">
                  #{{ idx + 1 }}
                </span>
                <h3 class="text-sm font-semibold">{{ pet.name }}</h3>
                <div class="flex items-center gap-1">
                  <AttributeChip
                    v-for="attr in pet.attributes"
                    :key="attr"
                    :type="attr"
                    size="xs"
                  />
                </div>
                <div class="ml-auto flex items-center gap-2 text-[11px] tabular-nums">
                  <span class="ink-muted">总和 {{ pet.stats_total }}</span>
                  <span
                    class="rounded-full px-2 py-0.5 font-medium"
                    :class="pet.speed_via_skill ? 'tint-neutral ink-info' : 'tint-neutral'"
                    :title="pet.speed_via_skill ? '基础速度未直接达标，凭先手或提速技能越过速度线' : '基础速度'"
                  >
                    速 {{ pet.stats_spd
                    }}<template v-if="pet.speed_via_skill"> → 效≈{{ pet.effective_spd }}</template>
                  </span>
                </div>
              </div>

              <!-- 推理路径 -->
              <ul class="space-y-1 text-xs leading-relaxed ink-muted">
                <li v-for="(r, i) in pet.reasons" :key="i" class="flex items-start gap-1.5">
                  <span class="mt-1.5 h-1 w-1 shrink-0 rounded-full bg-primary/70" />
                  <span>{{ r }}</span>
                </li>
              </ul>

              <!-- 实战高频配招 -->
              <div
                v-if="pet.top_used_skills?.length"
                class="border-base-content/10 flex flex-wrap items-center gap-1.5 border-t pt-2 text-[10px]"
              >
                <span class="ink-subtle">实战常见配招：</span>
                <span
                  v-for="sk in pet.top_used_skills"
                  :key="sk.name"
                  class="tint-neutral rounded px-1.5 py-0.5"
                >
                  {{ sk.name }} ({{ sk.count }}套)
                </span>
              </div>
            </article>
          </div>
        </section>

        <!-- 关联投稿阵容 -->
        <section v-if="result.lineups.length" class="space-y-2">
          <div class="surface px-3.5 py-2 text-xs font-medium">
            图谱关联投稿阵容（{{ result.lineups.length }} 套）
          </div>
          <div class="grid gap-2.5 md:grid-cols-2">
            <button
              v-for="lu in result.lineups"
              :key="lu.id"
              type="button"
              class="surface surface-interactive flex flex-col items-start gap-1.5 p-3.5 text-left"
              @click="openLineup(lu)"
            >
              <div class="flex w-full items-center justify-between gap-2">
                <span class="truncate text-xs font-semibold">{{ lu.title }}</span>
                <span v-if="lu.blood_magic" class="tint-neutral shrink-0 rounded px-1.5 py-0.5 text-[10px] ink-muted">
                  {{ lu.blood_magic }}
                </span>
              </div>
              <p class="text-[11px] leading-relaxed ink-muted">
                成员：{{ lu.member_names.join('、') }}
              </p>
            </button>
          </div>
        </section>

        <!-- 强制保留数据口径声明 -->
        <div class="surface ink-subtle px-3.5 py-2 text-[11px]">
          {{ result.notice }}
        </div>
      </template>
    </template>
  </div>
</template>
