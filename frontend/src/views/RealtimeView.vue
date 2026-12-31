<script setup lang="ts">
import { t } from '@/i18n'
import WsPlaceholder from '@/components/WsPlaceholder.vue'

const planned = [
  '麦克风与本地文件两种音频源',
  '环形缓冲与滑窗切分（窗口与重叠可调）',
  '实时文字面板，逐行淡入并自动滚动',
  'transcript.jsonl 增量落盘，中断可续',
  'WASAPI 回环采集与 live.srt 定时重建',
  '悬浮置顶字幕窗（独立窗口）',
  '前置条件：process_supervisor 需支持 8081 第二实例',
]
</script>

<template>
  <WsPlaceholder
    :title="t('实时转写')"
    :subtitle="t('边说边出字')"
    dev
    :planned="planned"
    :note="t('此页为静态骨架，旧版点任何按钮都没有响应。F7 实时转写尚未开始，依赖先改造引擎双实例。')"
  />
</template>
