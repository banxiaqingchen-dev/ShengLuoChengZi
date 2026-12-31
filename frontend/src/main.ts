import { createPinia } from 'pinia'
import { createApp } from 'vue'

import App from './App.vue'
import './design/tokens.css'

createApp(App).use(createPinia()).mount('#app')

// 启动遮罩写在 index.html 里，这里负责撤掉它。
// 等两帧保证 Vue 已经把首屏画到屏幕上，再留一点余量给首屏的异步配置，
// 免得遮罩撤掉时露出半成品。桌面窗的静态启动页与这张遮罩外观一致，
// 后端就绪换页时视觉是连续的，不会再出现「提示一闪、之后一片空白」。
const splash = document.getElementById('sl-splash')

const dropSplash = () => {
  if (!splash) return
  splash.classList.add('gone')
  window.setTimeout(() => splash.remove(), 380)
}

requestAnimationFrame(() => {
  requestAnimationFrame(() => {
    window.setTimeout(dropSplash, 260)
  })
})
