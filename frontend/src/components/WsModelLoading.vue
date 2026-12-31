<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import { t } from '@/i18n'

/**
 * 模型冷加载时的等待动画。
 * whisper-server 换模型要重启进程重新载入权重，实测 8～15 秒，
 * 只放一个静止的 loading 圈会让人怀疑卡死，这里用一只打瞌睡的小圆脸配上轮播文案。
 */
const props = defineProps<{ model?: string }>()

const TIPS = [
  '它赖床了一小会儿，正在被叫醒',
  '正在把权重搬进内存，马上就位',
  '伸个懒腰，很快就能开口说话',
  '别眨眼，它正在热身',
  '快好了，先搓搓手等一下',
]

const tipIndex = ref(0)
const elapsed = ref(0)
let tipTimer = 0
let clockTimer = 0

onMounted(() => {
  tipTimer = window.setInterval(() => {
    tipIndex.value = (tipIndex.value + 1) % TIPS.length
  }, 2600)
  clockTimer = window.setInterval(() => {
    elapsed.value += 1
  }, 1000)
})

onBeforeUnmount(() => {
  window.clearInterval(tipTimer)
  window.clearInterval(clockTimer)
})

// TIPS 存的是词条 key（简体原文），渲染时才按当前语言取，切语言即时生效
const tip = computed(() => t(TIPS[tipIndex.value]))
const shownModel = computed(() => props.model ?? '')
</script>

<template>
  <div
    class="flex min-h-[240px] flex-col items-center justify-center gap-3"
    role="status"
    aria-live="polite"
  >
    <div class="ws-stage">
      <span class="ws-spark ws-spark-a" />
      <span class="ws-spark ws-spark-b" />
      <span class="ws-spark ws-spark-c" />
      <div class="ws-pet">
        <span class="ws-eye ws-eye-l" />
        <span class="ws-eye ws-eye-r" />
        <span class="ws-cheek ws-cheek-l" />
        <span class="ws-cheek ws-cheek-r" />
        <span class="ws-mouth" />
      </div>
      <span class="ws-shadow" />
    </div>
    <p class="max-w-full truncate px-2 text-meta text-ink-1">{{ t('正在加载 {p1}', { p1: shownModel }) }}</p>
    <p class="text-meta text-ink-3">{{ t(tip) }}</p>
    <div class="ws-dots">
      <span />
      <span />
      <span />
    </div>
    <p class="text-meta text-ink-3">{{ t('{p1} 秒', { p1: elapsed }) }}</p>
  </div>
</template>

<style scoped>
.ws-stage {
  position: relative;
  display: flex;
  align-items: flex-end;
  justify-content: center;
  width: 96px;
  height: 88px;
}

/* 小圆脸本体：上下弹跳 + 压扁回弹，看起来像在蹦 */
.ws-pet {
  position: relative;
  width: 64px;
  height: 64px;
  border-radius: 9999px;
  border: 2px solid var(--ws-accent);
  background: var(--ws-accent-soft);
  animation: ws-bounce 1.5s cubic-bezier(0.36, 0, 0.64, 1) infinite;
}

.ws-eye {
  position: absolute;
  top: 24px;
  width: 5px;
  height: 8px;
  border-radius: 9999px;
  background: var(--ws-accent);
  animation: ws-blink 3.4s ease-in-out infinite;
}

.ws-eye-l {
  left: 18px;
}

.ws-eye-r {
  right: 18px;
}

.ws-cheek {
  position: absolute;
  top: 36px;
  width: 8px;
  height: 5px;
  border-radius: 9999px;
  background: var(--ws-accent);
  opacity: 0.28;
}

.ws-cheek-l {
  left: 10px;
}

.ws-cheek-r {
  right: 10px;
}

.ws-mouth {
  position: absolute;
  left: 50%;
  top: 34px;
  width: 14px;
  height: 8px;
  transform: translateX(-50%);
  border-bottom: 2px solid var(--ws-accent);
  border-radius: 0 0 9999px 9999px;
}

/* 落地阴影，跟着弹跳一起缩放 */
.ws-shadow {
  position: absolute;
  bottom: 0;
  width: 44px;
  height: 6px;
  border-radius: 9999px;
  background: var(--ws-accent);
  opacity: 0.14;
  animation: ws-shadow 1.5s cubic-bezier(0.36, 0, 0.64, 1) infinite;
}

/* 三个上浮的小光点 */
.ws-spark {
  position: absolute;
  width: 5px;
  height: 5px;
  border-radius: 9999px;
  background: var(--ws-accent);
  opacity: 0;
  animation: ws-float 2.4s ease-in-out infinite;
}

.ws-spark-a {
  left: 8px;
  top: 30px;
  animation-delay: 0.2s;
}

.ws-spark-b {
  right: 10px;
  top: 22px;
  animation-delay: 1s;
}

.ws-spark-c {
  left: 46px;
  top: 8px;
  animation-delay: 1.8s;
}

.ws-dots {
  display: flex;
  gap: 6px;
}

.ws-dots span {
  width: 6px;
  height: 6px;
  border-radius: 9999px;
  background: var(--ws-accent);
  animation: ws-wave 1.2s ease-in-out infinite;
}

.ws-dots span:nth-child(2) {
  animation-delay: 0.16s;
}

.ws-dots span:nth-child(3) {
  animation-delay: 0.32s;
}

@keyframes ws-bounce {
  0%,
  100% {
    transform: translateY(0) scale(1, 1);
  }
  45% {
    transform: translateY(-16px) scale(0.98, 1.03);
  }
  70% {
    transform: translateY(0) scale(1.04, 0.96);
  }
}

@keyframes ws-shadow {
  0%,
  100% {
    transform: scale(1, 1);
    opacity: 0.14;
  }
  45% {
    transform: scale(0.72, 1);
    opacity: 0.08;
  }
}

@keyframes ws-blink {
  0%,
  92%,
  100% {
    transform: scaleY(1);
  }
  96% {
    transform: scaleY(0.12);
  }
}

@keyframes ws-float {
  0% {
    transform: translateY(0);
    opacity: 0;
  }
  30% {
    opacity: 0.5;
  }
  100% {
    transform: translateY(-18px);
    opacity: 0;
  }
}

@keyframes ws-wave {
  0%,
  100% {
    transform: translateY(0);
    opacity: 0.4;
  }
  50% {
    transform: translateY(-5px);
    opacity: 1;
  }
}

@media (prefers-reduced-motion: reduce) {
  .ws-pet,
  .ws-shadow,
  .ws-eye,
  .ws-spark,
  .ws-dots span {
    animation: none;
  }
  .ws-dots span {
    opacity: 0.6;
  }
}
</style>