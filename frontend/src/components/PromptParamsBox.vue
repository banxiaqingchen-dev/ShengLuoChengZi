<script setup lang="ts">
/**
 * 提示词参数面板。提示词正文永不下发，用户能改的只有这几项开关。
 * 三个链路（Key 笔记 / 精校 / 面试素材）各自独立，互不影响。
 * 组件自己取参数、自己存，父组件不需要关心数据流。
 */
import { t } from '@/i18n'
import { computed, onMounted, ref } from 'vue'
import { api } from '../api/client'
import type { PromptParamField, PromptParamSection } from '../api/types'
import WsButton from './WsButton.vue'
import WsSelect from './WsSelect.vue'
import WsSwitch from './WsSwitch.vue'

type Section = 'note' | 'polish' | 'interview'

const props = withDefaults(
  defineProps<{
    section: Section
    title?: string
  }>(),
  { title: '生成偏好' },
)

const emit = defineEmits<{ saved: [] }>()

const sec = ref<PromptParamSection | null>(null)
const busy = ref(false)
const tip = ref('')

const summary = computed(
  () => sec.value?.summary.map((s) => `${s.label}：${s.value}`).join('　') ?? '',
)

function options(f: PromptParamField) {
  return Object.entries(f.options ?? {}).map(([value, label]) => ({ value, label }))
}

function textOf(f: PromptParamField) {
  return String(sec.value?.values[f.key] ?? '')
}

function setText(f: PromptParamField, v: string) {
  if (sec.value) sec.value.values[f.key] = v
}

function checked(f: PromptParamField, key: string) {
  const list = (sec.value?.values[f.key] ?? []) as string[]
  return list.includes(key)
}

function toggle(f: PromptParamField, key: string) {
  const s = sec.value
  if (!s) return
  const list = [...((s.values[f.key] ?? []) as string[])]
  const i = list.indexOf(key)
  if (i >= 0) list.splice(i, 1)
  else list.push(key)
  s.values[f.key] = list
}

async function load() {
  try {
    const res = await api.promptParams()
    sec.value = res.sections.find((s) => s.section === props.section) ?? null
  } catch {
    sec.value = null
  }
}

async function save() {
  const s = sec.value
  if (!s) return
  busy.value = true
  tip.value = ''
  try {
    const res = await api.savePromptParams(props.section, { ...s.values })
    sec.value = res.sections.find((x) => x.section === props.section) ?? s
    emit('saved')
    tip.value = t('已保存，下次生成生效')
  } catch (e) {
    tip.value = e instanceof Error ? e.message : t('保存失败')
  } finally {
    busy.value = false
  }
}

onMounted(load)
</script>

<template>
  <details v-if="sec" class="mt-3 rounded-xl border border-line bg-surface-2 px-4 py-3">
    <summary class="cursor-pointer text-meta text-ink-1 select-none">
      {{ t(title) }}
    </summary>
    <div class="mt-3 space-y-3">
      <div v-for="f in sec.fields" :key="f.key" class="flex flex-wrap items-center gap-x-3 gap-y-2">
        <span class="w-20 shrink-0 text-meta text-ink-2">{{ t(f.label) }}</span>
        <WsSelect
          v-if="f.type === 'enum'"
          v-model="sec.values[f.key]"
          :options="options(f)"
          width="sm"
        />
        <div v-else-if="f.type === 'multi'" class="flex flex-wrap gap-2">
          <button
            v-for="(label, key) in f.options"
            :key="key"
            type="button"
            class="rounded-full border px-3 py-1 text-meta transition-colors"
            :class="
              checked(f, String(key))
                ? 'border-accent bg-accent/12 text-accent'
                : 'border-line bg-surface text-ink-2 hover:border-line-strong'
            "
            @click="toggle(f, String(key))"
          >
            {{ label }}
          </button>
        </div>
        <WsSwitch v-else-if="f.type === 'bool'" v-model="sec.values[f.key]" :label="t(f.label)" />
        <input
          v-else
          :value="textOf(f)"
          type="text"
          class="h-10 w-full max-w-md rounded-lg border border-line bg-surface px-4 text-body text-ink-1 outline-none hover:border-line-strong"
          :placeholder="f.hint"
          @input="setText(f, ($event.target as HTMLInputElement).value)"
        />
        <span v-if="f.type !== 'text'" class="text-meta text-ink-3">{{ f.hint }}</span>
      </div>
      <div class="flex flex-wrap items-center gap-3">
        <WsButton size="sm" :loading="busy" @click="save()">{{ t('保存偏好') }}</WsButton>
        <span class="text-meta text-ink-3">{{ tip || summary }}</span>
      </div>
    </div>
  </details>
</template>
