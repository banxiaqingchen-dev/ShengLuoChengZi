/**
 * 记住用户上次选择的参数，避免组件重新挂载或刷新后回到默认值。
 *
 * 转写页的组件是动态挂载的，切页回来所有 ref 都会重建。语言、VAD 这类
 * 偏个人偏好的选项被重置会让人反复调整，因此统一用 localStorage 记住。
 * 只用于纯前端偏好，不写后端配置，也不影响服务端默认值。
 */
import { ref, watch, type Ref } from 'vue'

const PREFIX = 'ws-'

export function persistedRef<T>(key: string, fallback: T): Ref<T> {
  const storeKey = PREFIX + key
  let initial = fallback
  try {
    const raw = localStorage.getItem(storeKey)
    if (raw !== null) initial = JSON.parse(raw) as T
  } catch {
    /* 内容损坏或非 JSON，回退默认值 */
  }
  const state = ref(initial) as Ref<T>
  watch(state, (value) => {
    try {
      localStorage.setItem(storeKey, JSON.stringify(value))
    } catch {
      /* 隐私模式或配额不足时写入失败，不影响功能 */
    }
  })
  return state
}
