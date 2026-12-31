<script setup lang="ts">
/**
 * 带搜索的下拉选择。
 *
 * 原生 select 塞不进输入框，任务一多只能靠滚动找，所以自己写一个。
 * 触发按钮定高 32px，和任务栏里其它控件平齐；展开后浮层第一行固定是搜索框，
 * 下面才是选项，键盘上下 / Enter / Esc 全程可用。
 *
 * 搜索规则：不区分大小写做子串匹配，空格分词后按 AND 组合
 * （输入「AI 核心」只留同时含这两个词的项）。命中字符在选项里高亮，
 * 让人看得出这一项为什么被留下。不做拼音首字母检索，中文直接匹配原文。
 */
import { t } from '@/i18n'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'

export interface SearchOption {
  value: string
  label: string
  /** 右侧徽标：笔记 / 精校 / 面试。没有就不占位 */
  badges?: string[]
}

const props = withDefaults(
  defineProps<{
    options: SearchOption[]
    placeholder?: string
    emptyText?: string
    disabled?: boolean
    /** 浮层最大高度，超出后在浮层内部滚动 */
    maxHeight?: number
  }>(),
  {
    placeholder: '请选择',
    emptyText: '没有匹配的项',
    disabled: false,
    maxHeight: 320,
  },
)

const model = defineModel<string>({ default: '' })

const emit = defineEmits<{ change: [value: string] }>()

// 多个实例同时存在时 id 不能撞，用序号加随机后缀
const uid = `ws-ss-${Math.random().toString(36).slice(2, 8)}`

const rootRef = ref<HTMLElement | null>(null)
const inputRef = ref<HTMLInputElement | null>(null)
const listRef = ref<HTMLElement | null>(null)

const open = ref(false)
const term = ref('')
const activeIndex = ref(0)

const current = computed(() =>
  props.options.find((o) => String(o.value) === String(model.value)),
)

/** 空格分词，全小写；直接对原文做子串匹配 */
const tokens = computed(() =>
  term.value.trim().toLowerCase().split(/\s+/).filter(Boolean),
)

const filtered = computed(() => {
  const words = tokens.value
  if (!words.length) return props.options
  return props.options.filter((o) => {
    const hay = t(o.label).toLowerCase()
    return words.every((w) => hay.includes(w))
  })
})

/** 把 label 切成命中 / 未命中片段 */
function splitLabel(label: string): { text: string; hit: boolean }[] {
  const words = tokens.value
  if (!words.length) return [{ text: label, hit: false }]

  const lower = label.toLowerCase()
  const marks = new Array<boolean>(label.length).fill(false)
  for (const w of words) {
    let pos = 0
    for (;;) {
      const at = lower.indexOf(w, pos)
      if (at < 0) break
      for (let i = at; i < at + w.length && i < marks.length; i += 1) marks[i] = true
      pos = at + w.length
    }
  }

  const parts: { text: string; hit: boolean }[] = []
  for (let i = 0; i < label.length; i += 1) {
    const last = parts[parts.length - 1]
    if (last && last.hit === marks[i]) last.text += label[i]
    else parts.push({ text: label[i], hit: marks[i] })
  }
  return parts
}

const rows = computed(() =>
  filtered.value.map((option) => ({ option, parts: splitLabel(t(option.label)) })),
)

const activeId = computed(() =>
  rows.value.length ? `${uid}-opt-${activeIndex.value}` : undefined,
)

/** 输入变化后命中项重排，游标回到第一条 */
watch(term, () => {
  activeIndex.value = 0
  void nextTick(scrollActive)
})

// 选中值被外部改动时（例如载入默认任务），游标跟着走
watch(
  () => model.value,
  () => {
    if (open.value) syncActiveToModel()
  },
)

function syncActiveToModel(): void {
  const at = filtered.value.findIndex((o) => String(o.value) === String(model.value))
  activeIndex.value = at >= 0 ? at : 0
  void nextTick(scrollActive)
}

async function openPanel(): Promise<void> {
  if (props.disabled || open.value) return
  open.value = true
  term.value = ''
  syncActiveToModel()
  await nextTick()
  inputRef.value?.focus()
}

function close(restoreFocus = false): void {
  if (!open.value) return
  open.value = false
  term.value = ''
  if (restoreFocus) rootRef.value?.querySelector<HTMLElement>('button')?.focus()
}

function toggle(): void {
  if (open.value) close()
  else void openPanel()
}

function pick(option: SearchOption): void {
  model.value = String(option.value)
  emit('change', String(option.value))
  close(true)
}

function clearTerm(): void {
  term.value = ''
  inputRef.value?.focus()
}

/** 只滚浮层内部，不用 scrollIntoView 的默认行为，避免把整页拖走 */
function scrollActive(): void {
  const el = listRef.value?.querySelector<HTMLElement>('[data-active="true"]')
  if (!el || !listRef.value) return
  const lr = listRef.value.getBoundingClientRect()
  const er = el.getBoundingClientRect()
  if (er.top < lr.top) listRef.value.scrollTop -= lr.top - er.top
  else if (er.bottom > lr.bottom) listRef.value.scrollTop += er.bottom - lr.bottom
}

function onKeydown(e: KeyboardEvent): void {
  const n = rows.value.length
  if (e.key === 'ArrowDown') {
    e.preventDefault()
    if (!n) return
    activeIndex.value = (activeIndex.value + 1) % n
    void nextTick(scrollActive)
  } else if (e.key === 'ArrowUp') {
    e.preventDefault()
    if (!n) return
    activeIndex.value = (activeIndex.value - 1 + n) % n
    void nextTick(scrollActive)
  } else if (e.key === 'Enter') {
    e.preventDefault()
    const row = rows.value[activeIndex.value]
    if (row) pick(row.option)
  } else if (e.key === 'Escape') {
    e.preventDefault()
    close(true)
  } else if (e.key === 'Tab') {
    // 让焦点自然移出，浮层跟着收起
    close()
  }
}

/** 点在组件外面就收起。用捕获阶段，避免被子元素的 stopPropagation 吃掉 */
function onDocPointerDown(e: MouseEvent): void {
  if (!open.value) return
  if (rootRef.value && !rootRef.value.contains(e.target as Node)) close()
}

onMounted(() => document.addEventListener('mousedown', onDocPointerDown, true))
onBeforeUnmount(() => document.removeEventListener('mousedown', onDocPointerDown, true))
</script>

<template>
  <div ref="rootRef" class="relative">
    <button
      type="button"
      role="combobox"
      aria-haspopup="listbox"
      :aria-expanded="open"
      :aria-controls="`${uid}-list`"
      :disabled="disabled"
      class="ws-focus-ring flex h-8 w-full items-center gap-2 rounded-md border bg-surface px-2 text-left text-body"
      :class="[
        open ? 'border-accent' : 'border-line hover:border-line-strong',
        disabled ? 'cursor-not-allowed opacity-45' : '',
      ]"
      @click="toggle"
      @keydown.down.prevent="openPanel()"
      @keydown.up.prevent="openPanel()"
      @keydown.enter.prevent="openPanel()"
    >
      <span class="min-w-0 flex-1 truncate" :class="current ? 'text-ink-1' : 'text-ink-3'">
        {{ current ? t(current.label) : t(placeholder) }}
      </span>
      <svg
        class="h-4 w-4 shrink-0 text-ink-3 transition-transform duration-150"
        :class="open ? 'rotate-180' : ''"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        stroke-width="1.6"
        stroke-linecap="round"
        stroke-linejoin="round"
        aria-hidden="true"
      >
        <path d="m6 9 6 6 6-6" />
      </svg>
    </button>

    <div
      v-if="open"
      class="absolute top-full left-0 z-50 mt-1 w-max min-w-full max-w-[min(720px,calc(100vw-2rem))] overflow-hidden rounded-lg border border-line bg-surface shadow-lg"
    >
      <div class="flex items-center gap-2 border-b border-line px-2">
        <svg
          class="h-4 w-4 shrink-0 text-ink-3"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="1.6"
          stroke-linecap="round"
          stroke-linejoin="round"
          aria-hidden="true"
        >
          <circle cx="11" cy="11" r="7" />
          <path d="m20 20-3.5-3.5" />
        </svg>
        <input
          ref="inputRef"
          v-model="term"
          type="text"
          role="searchbox"
          autocomplete="off"
          :aria-controls="`${uid}-list`"
          :aria-activedescendant="activeId"
          class="h-8 w-full min-w-0 bg-transparent text-body text-ink-1 outline-none placeholder:text-ink-3"
          :placeholder="t('搜索 {p1} 项', { p1: options.length })"
          @keydown="onKeydown"
        />
        <button
          v-if="term"
          type="button"
          class="shrink-0 rounded-sm p-1 text-ink-3 hover:text-ink-1"
          :aria-label="t('清空搜索')"
          @click="clearTerm"
        >
          <svg
            class="h-4 w-4"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="1.6"
            stroke-linecap="round"
            stroke-linejoin="round"
            aria-hidden="true"
          >
            <path d="M18 6 6 18M6 6l12 12" />
          </svg>
        </button>
      </div>

      <ul
        :id="`${uid}-list`"
        ref="listRef"
        role="listbox"
        :aria-label="t(placeholder)"
        class="overflow-y-auto py-1"
        :style="{ maxHeight: `${maxHeight}px` }"
      >
        <li v-if="!rows.length" class="px-2 py-2 text-meta text-ink-3">
          {{ t(emptyText) }}
        </li>
        <li
          v-for="(row, i) in rows"
          :id="`${uid}-opt-${i}`"
          :key="row.option.value"
          role="option"
          :aria-selected="String(row.option.value) === String(model)"
          :data-active="i === activeIndex"
          class="flex cursor-pointer items-center gap-2 px-2 py-2 text-body"
          :class="[
            i === activeIndex ? 'bg-hover' : '',
            String(row.option.value) === String(model) ? 'text-accent' : 'text-ink-1',
          ]"
          @mouseenter="activeIndex = i"
          @click="pick(row.option)"
        >
          <span class="min-w-0 flex-1 truncate">
            <template v-for="(part, k) in row.parts" :key="k">
              <mark v-if="part.hit" class="rounded-sm bg-accent-soft text-accent">{{
                part.text
              }}</mark>
              <template v-else>{{ part.text }}</template>
            </template>
          </span>
          <span
            v-for="b in row.option.badges ?? []"
            :key="b"
            class="shrink-0 rounded-sm bg-subtle px-1 text-meta text-ink-3"
          >
            {{ t(b) }}
          </span>
          <svg
            v-if="String(row.option.value) === String(model)"
            class="h-4 w-4 shrink-0 text-accent"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="1.8"
            stroke-linecap="round"
            stroke-linejoin="round"
            aria-hidden="true"
          >
            <path d="m5 12 5 5L20 7" />
          </svg>
        </li>
      </ul>
    </div>
  </div>
</template>
