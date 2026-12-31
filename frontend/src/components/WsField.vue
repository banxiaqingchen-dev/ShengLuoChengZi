<script setup lang="ts">
/**
 * 表单字段外壳：标签在上、控件在下、说明在最下。纵向堆叠，左对齐。
 *
 * 为什么不用「标签左 + 控件右」的横排：横排会让标签长度决定控件起止位置，
 * 一屏里控件边缘参差不齐，读数时眼睛要来回找。纵向单列后每行起点一致，
 * 扫描路径是一条直线。
 *
 * inline 是这条规则的例外：开关这种本身只有 40px 宽的控件，标签单独占一行
 * 会和开关隔开、读的时候要上下串行。这类字段走 inline，开关与标签同行，
 * 说明文字仍缩进对齐在下方。
 *
 * 标签 13/500 次级色；说明与错误同为 13，错误用语义红；两者不同时出现。
 * 标签与控件间距 8，字段之间间距由父级 gap 控制（16 或 24）。
 */
import { useI18n } from '@/i18n'

const { t } = useI18n()

defineProps<{
  label?: string
  /** 帮助说明：一句事实，不解释设计，不写「请输入…」这类废话 */
  hint?: string
  /** 错误文案：有值即进入错误态，同字段的错误说明就近显示在控件下方 */
  error?: string
  /** 控件右上角的可选操作，如「恢复默认」 */
  htmlFor?: string
  /** 标签与控件排在同一行，用于开关这类横向控件 */
  inline?: boolean
}>()
</script>

<template>
  <div class="flex min-w-0 flex-col">
    <!-- 同行：控件在左，标签紧随其后，和转写页的开关写法一致 -->
    <div v-if="inline" class="flex min-h-10 flex-wrap items-center gap-2">
      <slot />
      <label
        v-if="label"
        :for="htmlFor"
        class="cursor-pointer text-body text-ink-1"
      >{{ t(label) }}</label>
      <span class="ml-auto"><slot name="action" /></span>
    </div>

    <template v-else>
      <div class="mb-2 flex items-center justify-between gap-2">
        <label
          v-if="label"
          :for="htmlFor"
          class="text-meta font-medium text-ink-2"
        >{{ t(label) }}</label>
        <slot name="action" />
      </div>

      <slot />
    </template>

    <p v-if="error" class="mt-2 text-meta text-danger" role="alert">{{ t(error) }}</p>
    <p
      v-else-if="hint"
      class="mt-2 text-meta leading-relaxed text-ink-3"
      :class="inline ? 'pl-12' : ''"
    >{{ t(hint) }}</p>
  </div>
</template>
