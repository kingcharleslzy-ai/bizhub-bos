import './assets/main.css'
// 官方零件的样式最先进来，后面我们自己的样式（含各页面零件）才能盖住它的全站默认值
import './styles/official-ui.css'

import { createApp } from 'vue'

import App from './App.vue'
import './styles/fonts.css'
import '@fontsource-variable/noto-sans-sc'
import './styles/tokens.css'
import './styles/workbench-v2.css'
import './styles/shell.css'
import router from './router'
import { i18n } from './i18n'
import { setupPerformanceTelemetry } from './performanceTelemetry'
import { setupPwaLifecycle } from './pwaUpdate'
import { setupPwaNotifications } from '@bizhub-shared/pwaNotifications'
import { registerProfileBusinessIcons } from '@bizhub-profile/businessIcons'
import { registerMoneyMask } from '@bizhub-shared/presentationText'
import { maskMoneyText } from './privacyMask'
import { setupReadStorage } from './readStorage'
import { clearLoadRecoveryAttempts, rememberFailedPath, scheduleAutomaticReload } from './loadRecovery'

// 本构建企业层的专用业务图标注册进共享图标表；全站金额总阀门挂接全局隐私开关。
registerProfileBusinessIcons()
registerMoneyMask(maskMoneyText)
const app = createApp(App)
app.use(i18n)

function showGlobalError(error: unknown, source: string) {
  console.error(`Frontend ${source} error`, error)
  if (scheduleAutomaticReload(error)) return
  const reference = `${source}-${Date.now().toString(36)}`
  window.sessionStorage.setItem('bizhub.frontend.last-error-ref', reference)
  if (router.currentRoute.value.name !== 'app-error') {
    rememberFailedPath()
    void router.replace({ name: 'app-error', query: { ref: reference } }).catch((navigationError) => {
      console.error('Failed to open frontend error page', navigationError)
    })
  }
}

app.config.errorHandler = (error) => showGlobalError(error, 'vue')

// 苹果 Safari 不认 viewport 的禁缩放：外层页面拦掉双指手势，免得两手拿手机碰到就放大变形。
// 看原图的查看器（data-allow-pinch-zoom）开着时整屏都是原图，照常放大；页面已经放大了也不拦，好缩回来。
// 不按手指落点判断：查看器从手机底部卡里打开时，底下整页不接触控，落点会落到页面上。
function blockOuterPinchZoom(event: Event) {
  if ((window.visualViewport?.scale ?? 1) > 1.01) return
  if (document.querySelector('[data-allow-pinch-zoom]')) return
  event.preventDefault()
}
document.addEventListener('gesturestart', blockOuterPinchZoom, { passive: false })
document.addEventListener('gesturechange', blockOuterPinchZoom, { passive: false })

setupReadStorage(router)
app.use(router)
setupPerformanceTelemetry(router)
setupPwaLifecycle()

router.isReady()
  .then(() => clearLoadRecoveryAttempts())
  .catch((error) => showGlobalError(error, 'router-ready'))
  .finally(() => {
    app.mount('#app')
    if (import.meta.env.PROD) {
      // 电脑网页只登 ERPNext，没有浏览器推送要的老凭证：只剩桌面客户端弹系统通知那条路。
      setupPwaNotifications({ surface: 'app', getAuthToken: () => null })
    }
  })
