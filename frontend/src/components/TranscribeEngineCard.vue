<script setup lang="ts">
/**
 * 转写引擎卡（转写页 / 批量任务页共用，只有一种形态）。
 *
 * 批量任务页曾经有一套 mode="select" 的独立形态（引擎不启停、模型直接下拉），
 * 结果同一台机器上出现两套模型口径。现在统一成这一张卡：
 * 服务启停、下载模型、选择转写模型弹窗都在这里，模型只认站点全局默认模型。
 *
 * 启停按钮与提示行的文案一律按时序判：
 *   空闲   -> 「启动服务」，状态行「服务未启动」
 *   启动中 -> 「启动服务」转圈 + 「正在启动引擎，就绪后按钮会变成停止服务」，状态行仍是「服务未启动」
 *   刚成功 -> 「已启动」勾闪 1200ms，状态行翻成「服务运行中」
 *   运行中 -> 「停止服务」红底，状态行「服务运行中」
 *   停止中 -> 「停止服务」转圈 + 「正在停止服务」
 * 不能拿「是否在服役」反推提示文案：启动成功的最后半秒 serving 已经翻真，
 * 按 serving 判会冒出「正在停止服务」，看着像点启动却变成了停止。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'

import { t } from '@/i18n'
import WsCard from './WsCard.vue'
import WsButton from './WsButton.vue'

type EngineKey = 'whisper' | 'crispasr'

const props = withDefaults(
  defineProps<{
    engineTab: EngineKey
    whisperOnline?: boolean
  /** 是否在服役（在跑且当前默认引擎就是 whisper）。按钮文案按它判 */
  whisperServing?: boolean
    whisperDefaultModel?: string
    whisperModelCount?: number
    qwenHasModel?: boolean
    /** 是否在服役（当前引擎是它，且模型已装进内存）。按钮文案与颜色按它判 */
    qwenServing?: boolean
    qwenDefaultModel?: string
    qwenModelCount?: number
    engineBusy?: boolean
    engineBusyKind?: '' | EngineKey
    /** 这一趟 busy 的方向，卡片文案按它判，别用 serving 反推 */
    engineBusyAction?: '' | 'start' | 'stop'
  }>(),
  {
    whisperOnline: false,
  whisperServing: false,
    whisperDefaultModel: '',
    whisperModelCount: 0,
    qwenHasModel: false,
  qwenServing: false,
    qwenDefaultModel: '',
    qwenModelCount: 0,
    engineBusy: false,
    engineBusyKind: '',
    engineBusyAction: '',
  },
)

const emit = defineEmits<{
  (e: 'select', tab: EngineKey): void
  (e: 'pick', tab: EngineKey): void
  (e: 'toggle-service'): void
  (e: 'download-model'): void
  (e: 'toggle-crispasr-service'): void
}>()

const activeModels = () =>
  props.engineTab === 'whisper' ? props.whisperModelCount : props.qwenModelCount

const whisperBusy = computed(() => props.engineBusy && props.engineBusyKind === 'whisper')
const crispasrBusy = computed(() => props.engineBusy && props.engineBusyKind === 'crispasr')
/** busy 期间的方向；空串按启动算，宁可在启动态多停一会，也不能提前喊停止 */
const action = computed<'start' | 'stop'>(() => (props.engineBusyAction === 'stop' ? 'stop' : 'start'))

const whisperVariant = computed(() => {
  if (whisperBusy.value) return action.value === 'stop' ? 'danger' : 'primary'
  return props.whisperServing ? 'danger' : 'primary'
})
const qwenVariant = computed(() => {
  if (crispasrBusy.value) return action.value === 'stop' ? 'danger' : 'primary'
  return props.qwenServing ? 'danger' : 'primary'
})

const whisperText = computed(() => {
  if (whisperBusy.value) return action.value === 'stop' ? t('停止服务') : t('启动服务')
  return props.whisperServing ? t('停止服务') : t('启动服务')
})
const qwenText = computed(() => {
  if (crispasrBusy.value) return action.value === 'stop' ? t('停止服务') : t('启动服务')
  return props.qwenServing ? t('停止服务') : t('启动服务')
})

/** 启动收尾那一帧给一次勾，明确「刚才是启动成功」，不是自动变成停止态 */
const lastAction = ref<'' | 'start' | 'stop'>('')
const justStarted = ref(false)
let flashTimer: number | null = null

watch(
  () => props.engineBusyAction,
  (v) => {
    if (v) lastAction.value = v
  },
)

watch(
  () => props.engineBusy,
  (busy, prev) => {
    if (busy || !prev) return
    const wasStart = lastAction.value === 'start'
    lastAction.value = ''
    if (!wasStart) return
    const serving = props.engineTab === 'whisper' ? props.whisperServing : props.qwenServing
    if (!serving) return
    justStarted.value = true
    if (flashTimer) window.clearTimeout(flashTimer)
    flashTimer = window.setTimeout(() => {
      justStarted.value = false
    }, 3000)
  },
)

onBeforeUnmount(() => {
  if (flashTimer) window.clearTimeout(flashTimer)
})
</script>

<template>
  <WsCard :title="t('转写引擎')">
    <div class="mb-4 grid grid-cols-1 gap-2 sm:grid-cols-2">
      <button
        type="button"
        class="rounded-md border px-4 py-2 text-left text-body leading-relaxed transition-colors"
        :class="
          engineTab === 'whisper'
            ? 'border-accent bg-subtle font-medium text-ink-1'
            : 'border-line text-ink-2 hover:bg-hover'
        "
        @click="emit('select', 'whisper')"
      >
        <span class="block">{{ t('Whisper 引擎转写') }}</span>
        <span class="mt-1 block text-meta text-ink-3">
          {{ t('【不占内存，速度快（3小时文件约10分钟）】') }}
        </span>
        <span class="mt-2 block text-meta text-ink-3">{{ t('99 种语言 · 原生时间戳 · 中文精度相对低') }}</span>
      </button>
      <button
        type="button"
        class="rounded-md border px-4 py-2 text-left text-body leading-relaxed transition-colors"
        :class="
          engineTab === 'crispasr'
            ? 'border-accent bg-subtle font-medium text-ink-1'
            : 'border-line text-ink-2 hover:bg-hover'
        "
        @click="emit('select', 'crispasr')"
      >
        <span class="block">{{ t('CrispASR 引擎转写') }}</span>
        <span class="mt-1 block text-meta text-ink-3">
          {{ t('【资源消耗高，速度慢（3小时文件约48分钟）】') }}
        </span>
        <span class="mt-2 block text-meta text-ink-3">{{ t('30 种语言 · 22 种中文方言 · 中文精度极高') }}</span>
      </button>
    </div>

    <!-- 快速转写：whisper.cpp 独立进程 -->
    <div v-if="engineTab === 'whisper'" class="pt-2">
      <p class="text-meta text-ink-2">
        {{ t('whisper 引擎') }} ·
        {{
          whisperOnline
            ? whisperServing
              ? t('在线 · 服务运行中')
              : t('在线 · 服务未启动')
            : t('离线')
        }}
        <span v-if="whisperDefaultModel" class="ml-2 text-ink-3">
          {{ t('（当前转写模型 {p1}）', { p1: whisperDefaultModel }) }}
        </span>
      </p>

      <WsButton
        class="mt-2"
        size="sm"
        :variant="whisperVariant"
        :loading="whisperBusy"
        :success="justStarted"
        :disabled="justStarted"
        @click="emit('toggle-service')"
      >
        {{ justStarted ? t('已启动') : whisperText }}
      </WsButton>

      <!-- 提示行只在这台引擎干活时出现，文案按操作方向判 -->
      <div
        v-if="whisperBusy || justStarted"
        class="mt-2 flex items-center gap-2 text-meta text-ink-3"
        role="status"
        aria-live="polite"
      >
        <span
          class="inline-block h-1.5 w-1.5 rounded-full bg-current"
          :class="justStarted ? '' : 'animate-pulse'"
          aria-hidden="true"
        ></span>
        <span>{{ justStarted ? t('服务已启动，可以开始转写') : action === 'stop' ? t('正在停止服务') : t('正在启动引擎，就绪后按钮会变成停止服务') }}</span>
      </div>

      <!-- 按钮到「选择转写模型」恒为 8px，与状态文案到按钮的行距一致 -->
      <div v-if="activeModels() > 1" class="leading-none mt-2">
        <button
          type="button"
          class="text-meta text-accent hover:underline"
          @click="emit('pick', 'whisper')"
        >
          {{ t('选择转写模型') }}
        </button>
      </div>
    </div>

    <!-- 精准转写：CrispASR 进程内库，切换默认模型即切换引擎 -->
    <div v-else class="pt-2">
      <p class="text-meta text-ink-2">
        {{ t('CrispASR 引擎') }} · {{ qwenServing ? t('服务运行中') : t('服务未启动') }}
        <span v-if="qwenHasModel && qwenDefaultModel" class="ml-2 text-ink-3">
          {{ t('（当前转写模型 {p1}）', { p1: qwenDefaultModel }) }}
        </span>
      </p>

      <div class="mt-2 flex flex-wrap gap-2">
        <!-- 千问模型不随安装包分发，没装时先引导去下载 -->
        <WsButton v-if="!qwenHasModel" size="sm" @click="emit('download-model')">
          {{ t('下载模型') }}
        </WsButton>
        <!-- 与 whisper 分支同一形态：在服役显示红色停止，否则主色启动 -->
        <WsButton
          v-else
          size="sm"
          :variant="qwenVariant"
          :loading="crispasrBusy"
          :success="justStarted"
          :disabled="justStarted"
          @click="emit('toggle-crispasr-service')"
        >
          {{ justStarted ? t('已启动') : qwenText }}
        </WsButton>
      </div>

      <div
        v-if="crispasrBusy || justStarted"
        class="mt-2 flex items-center gap-2 text-meta text-ink-3"
        role="status"
        aria-live="polite"
      >
        <span
          class="inline-block h-1.5 w-1.5 rounded-full bg-current"
          :class="justStarted ? '' : 'animate-pulse'"
          aria-hidden="true"
        ></span>
        <span>{{ justStarted ? t('服务已启动，可以开始转写') : action === 'stop' ? t('正在停止服务') : t('正在启动引擎，就绪后按钮会变成停止服务') }}</span>
      </div>

      <!-- 同 whisper 分支：「选择转写模型」与按钮恒为 8px -->
      <div v-if="activeModels() > 1" class="leading-none mt-2">
        <button
          type="button"
          class="text-meta text-accent hover:underline"
          @click="emit('pick', 'crispasr')"
        >
          {{ t('选择转写模型') }}
        </button>
      </div>
    </div>

    <slot />
  </WsCard>
</template>
