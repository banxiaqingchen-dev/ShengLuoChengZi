<script setup lang="ts">
/**
 * 转写参数卡（转写 / 批量任务两页共用）。
 *
 * 只负责参数字段的展示与双向绑定，不带业务动作：
 * 底部的动作按钮由调用方通过 #actions 插槽塞进来，
 * 转写页放「开始转写 / 停止」，批量任务页放「开始 / 跳过当前 / 取消整批」。
 */
import { computed } from 'vue'

import { t } from '@/i18n'
import WsCard from './WsCard.vue'
import WsField from './WsField.vue'
import WsSelect from './WsSelect.vue'
import WsSwitch from './WsSwitch.vue'

type Option = { value: string | number; label: string }
type DomainOption = { id: string; label: string; entries: number }

const props = withDefaults(
  defineProps<{
    /** 卡片右上角提示；批量任务页传「整批共用同一套参数。」 */
    hint?: string
    /** 音轨选项，只有一个音轨或不适用时传空数组，字段自动隐藏 */
    streamOptions?: Option[]
    /** 精准转写（CrispASR）才显示强制对齐开关 */
    isQwen?: boolean
    /** id 前缀，避免同页出现两套相同 id */
    idPrefix?: string
    /** 行业表选项：只有一项时不显示这个字段 */
    domains?: DomainOption[]
  }>(),
  {
    hint: '多数情况保持默认即可。',
    streamOptions: () => [],
    isQwen: false,
    idPrefix: 'tr',
    domains: () => [],
  },
)

const streamIdx = defineModel<number>('streamIdx', { default: 0 })
const translate = defineModel<boolean>('translate', { required: true })
const vad = defineModel<boolean>('vad', { required: true })
const align = defineModel<boolean>('align', { required: true })
const keepAudio = defineModel<boolean>('keepAudio', { required: true })
/** 行业表：空串＝按源目录与标题自动判定 */
const domain = defineModel<string>('domain', { default: '' })

const domainSelectOptions = computed<Option[]>(() =>
  props.domains.map((d) => ({
    value: d.id,
    label: d.id ? t('{p1}（+{p2} 条）', { p1: t(d.label), p2: d.entries }) : t(d.label),
  })),
)
</script>

<template>
  <WsCard :title="t('转写参数')" :hint="t(hint)">
    <div class="flex flex-col gap-4">
      <!-- 调用方塞只读提示行（如批量页「本批次原参数与当前不同」） -->
      <slot name="notice" />

      <WsField v-if="streamOptions.length > 1" :label="t('音轨')" :html-for="`${idPrefix}-stream`">
        <WsSelect :id="`${idPrefix}-stream`" v-model="streamIdx" :options="streamOptions" />
      </WsField>

      <!-- 是/否类选项改用开关：勾选框的可点击区只有 16px，压缩在这张半屏卡里容易点空 -->
      <div class="flex flex-col gap-4 border-t border-line pt-4">
        <div class="flex items-center gap-2">
          <WsSwitch :id="`${idPrefix}-translate`" v-model="translate" :label="t('翻译成英文')" />
          <label :for="`${idPrefix}-translate`" class="cursor-pointer text-body text-ink-1">
            {{ t('翻译成英文') }}
          </label>
        </div>

        <div class="flex items-center gap-2">
          <WsSwitch :id="`${idPrefix}-vad`" v-model="vad" :label="t('启用 VAD 静音切分')" />
          <label :for="`${idPrefix}-vad`" class="cursor-pointer text-body text-ink-1">
            {{ t('启用 VAD 静音切分') }}
          </label>
        </div>

        <div v-if="isQwen" class="flex flex-col gap-2">
          <div class="flex items-center gap-2">
            <WsSwitch :id="`${idPrefix}-align`" v-model="align" :label="t('启用强制对齐（字幕时间轴）')" />
            <label :for="`${idPrefix}-align`" class="cursor-pointer text-body text-ink-1">
              {{ t('启用强制对齐（字幕时间轴）') }}
            </label>
          </div>
          <p class="pl-12 text-meta leading-relaxed text-ink-3">
            {{ t('关闭后时间轴从 1~4 秒一段退回约 30 秒一段，只能通读全文，不适合直接做字幕； 可节省约 30%~45% 转写时间，长音频收益更明显。') }}
          </p>
        </div>

        <div class="flex flex-col gap-2">
          <div class="flex items-center gap-2">
            <WsSwitch :id="`${idPrefix}-keep`" v-model="keepAudio" :label="t('保留中间音频文件')" />
            <label :for="`${idPrefix}-keep`" class="cursor-pointer text-body text-ink-1">
              {{ t('保留中间音频文件') }}
            </label>
          </div>
          <p class="pl-12 text-meta leading-relaxed text-ink-3">
            {{ t('开启后把 VAD 切出来的音频片段留在任务目录里，方便逐段回听核对； 关闭则任务结束自动清理，更省磁盘空间。') }}
          </p>
        </div>
      </div>

      <!-- 行业表：选了就只多带该行业的错形，general 始终参与 -->
      <WsField v-if="domainSelectOptions.length > 1" :label="t('术语行业表')" :html-for="`${idPrefix}-domain`">
        <WsSelect :id="`${idPrefix}-domain`" v-model="domain" :options="domainSelectOptions" />
        <p class="mt-1 text-meta leading-relaxed text-ink-3">
          {{
            t(
              '默认自动判定（按源目录与标题选）；选错只是多带几十条不相关术语，通用表始终生效，不会把正确写法改坏。',
            )
          }}
        </p>
      </WsField>

      <slot name="extra" />
    </div>

    <div v-if="$slots.actions" class="mt-4 flex flex-wrap items-center gap-2">
      <slot name="actions" />
    </div>
    <p v-if="$slots.note" class="mt-3 text-meta leading-relaxed text-ink-3">
      <slot name="note" />
    </p>
  </WsCard>
</template>