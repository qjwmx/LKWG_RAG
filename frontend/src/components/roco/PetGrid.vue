<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useRocoStore } from '@/stores/roco'
import type { Pet } from '@/api/roco-types'
import PetAvatar from './PetAvatar.vue'
import AttributeChip from './AttributeChip.vue'

const emit = defineEmits<{ (e: 'pick', pet: Pet): void }>()

const roco = useRocoStore()
const { pets, petsLoading, selectedPet, petsTotal } = storeToRefs(roco)

const keyword = ref('')
let debounce: number | null = null

onMounted(() => {
  if (!pets.value.length) roco.loadPets()
})

watch(keyword, (value) => {
  if (debounce !== null) window.clearTimeout(debounce)
  debounce = window.setTimeout(() => roco.loadPets(value.trim()), 300)
})

/** 已选精灵的详情（含六维与技能），用于顶部展开区 */
const detail = computed(() => selectedPet.value)

function pick(pet: Pet): void {
  roco.selectPet(pet.name)
  emit('pick', pet)
}

function total(pet: Pet): number {
  return Number(pet.stats?.total || 0)
}

/** 骨架屏占位数量：与真实网格列数一致，避免加载完成时布局跳动。 */
const SKELETON_COUNT = 9
</script>

<template>
  <div class="flex h-full flex-col gap-2">
    <!-- 精灵网格：左栏专注图鉴浏览，选中精灵的详细六维移至主区顶部 Hero 卡展示，彻底释放空间 -->
    <div class="scrollbar-slim min-h-0 flex-1 overflow-y-auto pr-0.5">
      <!-- 骨架屏：取代 spinner。形状与真实卡片一致，加载完成时不跳动 -->
      <div v-if="petsLoading && !pets.length" class="grid grid-cols-3 gap-2">
        <div v-for="n in SKELETON_COUNT" :key="n" class="surface flex flex-col items-center gap-1 p-2">
          <div class="skeleton h-14 w-14 rounded-full" />
          <div class="skeleton h-2.5 w-12" />
          <div class="skeleton h-2 w-8" />
        </div>
      </div>

      <div v-else-if="!pets.length" class="py-10 text-center text-xs ink-muted">
        没有符合条件的精灵，试试放宽筛选。
      </div>

      <div v-else class="grid grid-cols-3 gap-2">
        <button
          v-for="(pet, i) in pets"
          :key="pet.id"
          type="button"
          class="surface surface-interactive rise-in group flex flex-col items-center gap-0.5 p-2 text-center"
          :class="detail?.name === pet.name ? 'border-primary/70 ring-1 ring-primary/30' : ''"
          :style="{ '--i': String(i) }"
          :title="pet.name"
          @click="pick(pet)"
        >
          <PetAvatar
            :name="pet.name"
            :src="pet.image_url"
            :attribute="pet.attributes[0]"
            size="md"
            class="transition-transform duration-200 group-hover:scale-105"
          />
          <span class="mt-1 w-full truncate text-[11px] font-medium">{{ pet.name }}</span>
          <span class="flex flex-wrap justify-center gap-0.5">
            <AttributeChip
              v-for="attr in pet.attributes.slice(0, 2)"
              :key="attr"
              :type="attr"
              size="xs"
            />
          </span>
          <span class="flex items-center gap-1 text-[10px] tabular-nums ink-subtle">
            <span>{{ total(pet) }}</span>
            <span
              v-if="pet.forms && pet.forms.length > 1"
              class="tint-neutral rounded px-1 text-[9px]"
              :title="`共 ${pet.forms.length} 种形态：${pet.forms.join(' / ')}`"
            >
              {{ pet.forms.length }}形态
            </span>
          </span>
        </button>
      </div>

      <!-- 分页加载更多：支持直接浏览全库 600+ 精灵 -->
      <div
        v-if="pets.length && petsTotal > pets.length"
        class="flex flex-col items-center gap-1.5 py-3 text-center"
      >
        <p class="text-[10px] ink-subtle">
          已显示 {{ pets.length }} / 共 {{ petsTotal }} 只
        </p>
        <button
          type="button"
          class="btn btn-ghost btn-xs rounded-full border border-base-content/15 px-3 text-[11px]"
          :disabled="petsLoading"
          @click="roco.loadMorePets()"
        >
          {{ petsLoading ? '加载中…' : `加载更多（剩余 ${petsTotal - pets.length} 只）` }}
        </button>
      </div>
    </div>
  </div>
</template>
