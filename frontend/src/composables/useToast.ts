/**
 * 全局轻提示。组件里 useToast().push('已保存', 'success') 即可。
 * 单例放在模块作用域，避免多层 provide/inject。
 */
import { reactive } from 'vue'

export type ToastKind = 'success' | 'warning' | 'danger' | 'info'

export interface Toast {
  id: number
  text: string
  kind: ToastKind
}

let seq = 0
export const toasts = reactive<Toast[]>([])

export function useToast() {
  function push(text: string, kind: ToastKind = 'info', ms = 3600) {
    const id = ++seq
    toasts.push({ id, text, kind })
    window.setTimeout(() => dismiss(id), ms)
  }
  function dismiss(id: number) {
    const i = toasts.findIndex((t) => t.id === id)
    if (i >= 0) toasts.splice(i, 1)
  }
  return {
    push,
    dismiss,
    success: (t: string) => push(t, 'success'),
    warning: (t: string) => push(t, 'warning'),
    error: (t: string) => push(t, 'danger'),
    info: (t: string) => push(t, 'info'),
  }
}
