<script setup lang="ts">
/**
 * 线性图标集（全站唯一图标来源）。
 *
 * 设计规则要求「不用 emoji 当图标，统一使用同一套线性图标库」，这里内置一套
 * 24×24 网格、1.5px 描边、圆角端点的图标，避免混用多套风格。新增图标只往
 * PATHS 里加一条，不改描边与尺寸口径。
 *
 * 尺寸只允许 16 / 24（8 的倍数网格内的常用两档），默认 16。
 */
export type IconName =
  | 'mic'
  | 'layers'
  | 'edit'
  | 'broadcast'
  | 'terminal'
  | 'cpu'
  | 'box'
  | 'sliders'
  | 'sun'
  | 'moon'
  | 'play'
  | 'stop'
  | 'search'
  | 'copy'
  | 'plus'
  | 'close'
  | 'check'
  | 'refresh'
  | 'chevron-down'
  | 'chevron-right'
  | 'folder'
  | 'file'
  | 'alert'
  | 'info'
  | 'trash'
  | 'download'
  | 'upload'
  | 'clock'
  | 'gauge'
  | 'zap'
  | 'plug'

const props = withDefaults(defineProps<{ name: IconName; size?: 16 | 20 | 24 }>(), {
  size: 16,
})

const PATHS: Record<IconName, string[]> = {
  mic: [
    'M12 2a3 3 0 0 0-3 3v5a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z',
    'M19 10v1a7 7 0 0 1-14 0v-1',
    'M12 18v4',
  ],
  layers: ['m12 2 9 5-9 5-9-5 9-5Z', 'm3 12 9 5 9-5', 'm3 17 9 5 9-5'],
  edit: [
    'M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7',
    'M18.5 2.5a2.12 2.12 0 0 1 3 3L12 15l-4 1 1-4Z',
  ],
  broadcast: [
    'M4.9 19.1a10 10 0 0 1 0-14.2',
    'M7.8 16.2a6 6 0 0 1 0-8.4',
    'M16.2 7.8a6 6 0 0 1 0 8.4',
    'M19.1 4.9a10 10 0 0 1 0 14.2',
    'M12 11v2',
  ],
  terminal: ['m4 17 6-6-6-6', 'M12 19h8'],
  cpu: [
    'M6 6h12v12H6Z',
    'M10 10h4v4h-4Z',
    'M9 2v3',
    'M15 2v3',
    'M9 19v3',
    'M15 19v3',
    'M2 9h3',
    'M2 15h3',
    'M19 9h3',
    'M19 15h3',
  ],
  box: ['m21 8-9-5-9 5v8l9 5 9-5V8Z', 'm3 8 9 5 9-5', 'M12 21v-8'],
  sliders: ['M4 6h16', 'M4 12h16', 'M4 18h16', 'M9 4v4', 'M15 10v4', 'M7 16v4'],
  sun: [
    'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8Z',
    'M12 2v2',
    'M12 20v2',
    'M2 12h2',
    'M20 12h2',
    'm4.9 4.9 1.4 1.4',
    'm17.7 17.7 1.4 1.4',
    'm19.1 4.9-1.4 1.4',
    'm6.3 17.7-1.4 1.4',
  ],
  moon: ['M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8Z'],
  play: ['m7 4 13 8-13 8V4Z'],
  stop: ['M7 7h10v10H7Z'],
  search: ['M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14Z', 'm20 20-4.5-4.5'],
  copy: ['M9 9h10v10H9Z', 'M5 15V5h10'],
  plus: ['M12 5v14', 'M5 12h14'],
  close: ['m6 6 12 12', 'm18 6-12 12'],
  check: ['m5 13 4 4 10-10'],
  refresh: ['M21 12a9 9 0 1 1-3-6.7', 'M21 3v6h-6'],
  'chevron-down': ['m6 9 6 6 6-6'],
  'chevron-right': ['m9 6 6 6-6 6'],
  folder: ['M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z'],
  file: ['M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8l-5-5Z', 'M14 3v5h5'],
  alert: [
    'M10.3 3.9 2.4 17a2 2 0 0 0 1.7 3h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z',
    'M12 8v5',
    'M12 16h.01',
  ],
  info: ['M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Z', 'M12 11v5', 'M12 8h.01'],
  trash: ['M4 7h16', 'M10 11v6', 'M14 11v6', 'M6 7l1 13h10l1-13', 'M9 7V4h6v3'],
  download: ['M12 4v11', 'm7 11 5 5 5-5', 'M4 20h16'],
  upload: ['M12 20V9', 'm7 13 5-5 5 5', 'M4 4h16'],
  clock: ['M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Z', 'M12 8v5l3 2'],
  gauge: ['M12 14 8 10', 'M3.5 18a9 9 0 1 1 17 0'],
  zap: ['m13 2-9 12h7l-1 8 9-12h-7l1-8Z'],
  plug: ['M9 2v6', 'M15 2v6', 'M6 8h12v4a6 6 0 0 1-12 0V8Z', 'M12 18v4'],
}
</script>

<template>
  <svg
    :width="props.size"
    :height="props.size"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    stroke-width="1.5"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
    class="shrink-0"
  >
    <path v-for="(d, i) in PATHS[props.name] || []" :key="i" :d="d" />
  </svg>
</template>
