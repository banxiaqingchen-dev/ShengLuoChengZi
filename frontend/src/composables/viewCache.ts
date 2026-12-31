/**
 * 页面级数据缓存（模块作用域）。
 *
 * 为什么需要：页面用动态组件切换，每次进入都会重新挂载组件。
 * 若把缓存对象写在 `<script setup>` 里，该块每次挂载都会重新执行，
 * 缓存等于没有。所以统一放到模块作用域，配合下面的 Map 复用。
 *
 * 用法：
 *   const CACHE = cacheGet<MyCache>('models') ?? {}
 *   // 数据更新后
 *   cacheSet('models', CACHE)
 *
 * 只缓存「展示用的快照」，不缓存用户输入与任务状态（那些有各自来源）。
 */
const STORE = new Map<string, unknown>()

export function cacheGet<T>(key: string): T | undefined {
  return STORE.get(key) as T | undefined
}

export function cacheSet<T>(key: string, value: T): void {
  STORE.set(key, value)
}

/** 清掉某个页面的缓存（用户主动「重新读取」时可调用） */
export function cacheClear(key: string): void {
  STORE.delete(key)
}
