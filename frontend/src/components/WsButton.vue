<script setup lang="ts">
/**
 * 按钮。四种语气，40px / 32px 两档高度，圆角 6px。
 * 禁止在页面里直接写 <button> 的配色，保证全站一致。
 *
 * 三个瞬时状态：
 *   loading  转圈，宽度不塌（文案保留，避免按钮抽一下）
 *   success  勾 + 成功底色，用于提交完成后 600ms 的确认反馈，
 *            由调用方在请求成功那一帧置 true，600ms 后自己置回 false
 *   按下      scale 0.98 / 120ms，给一次手感确认，不做回弹
 */
withDefaults(
  defineProps<{
    variant?: 'primary' | 'secondary' | 'ghost' | 'danger'
    size?: 'md' | 'sm'
    disabled?: boolean
    loading?: boolean
    success?: boolean
    block?: boolean
  }>(),
  {
    variant: 'secondary',
    size: 'md',
    disabled: false,
    loading: false,
    success: false,
    block: false,
  },
)
</script>

<template>
  <button
    type="button"
    :disabled="disabled || loading || success"
    class="ws-focus-ring inline-flex items-center justify-center gap-2 rounded-md border font-medium whitespace-nowrap transition-[background-color,color,border-color,transform,opacity] duration-[160ms] disabled:cursor-not-allowed disabled:opacity-45 active:scale-[0.98]"
    :class="[
      size === 'sm' ? 'h-8 px-4 text-meta' : 'h-10 px-4 text-body',
      block ? 'w-full' : '',
      success
        ? 'border-transparent bg-success text-white'
        : variant === 'primary'
          ? 'border-transparent bg-accent text-white hover:bg-accent-hover'
          : variant === 'danger'
            ? 'border-transparent bg-danger text-white hover:opacity-90'
            : variant === 'ghost'
              ? 'border-transparent bg-transparent text-ink-2 hover:bg-subtle hover:text-ink-1'
              : 'border-line bg-surface text-ink-1 hover:bg-hover',
    ]"
  >
    <svg
      v-if="success"
      class="h-4 w-4"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      stroke-width="2"
      stroke-linecap="round"
      stroke-linejoin="round"
    >
      <path d="m5 12 5 5L19 7" />
    </svg>
    <svg
      v-else-if="loading"
      class="h-4 w-4 animate-spin"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      stroke-width="2"
    >
      <path d="M21 12a9 9 0 1 1-6.2-8.6" stroke-linecap="round" />
    </svg>
    <slot />
  </button>
</template>
