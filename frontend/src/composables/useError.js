/** 统一错误处理 - 解析后端 i18n 键并翻译 */
import { useToast } from './useToast.js'
import { useI18n } from 'vue-i18n'
import i18n from '@/locales/index.js'

export function apiText(body, field, fallbackKey = 'common.error') {
  const { t, te } = i18n.global
  const key = body?.[`${field}_key`]
  const params = body?.[`${field}_params`] || body?.error_params || {}
  if (key && te(key)) return t(key, params)
  if (body?.[field]) return body[field]
  if (field === 'message' && (body?.error_key || body?.error)) return apiText(body, 'error', fallbackKey)
  if (field !== 'detail' && (body?.detail_key || typeof body?.detail === 'string')) return apiText(body, 'detail', fallbackKey)
  return t(fallbackKey)
}

export function apiMessage(body, fallbackKey = 'common.error') {
  return apiText(body, 'message', fallbackKey)
}

export function useError() {
  const { toast } = useToast()
  const { t } = useI18n()

  /** 根据 Response 或 body 显示错误提示 */
  async function showError(responseOrBody) {
    let body = responseOrBody
    if (body && typeof body.json === 'function') {
      try {
        body = await body.json()
      } catch {
        toast(t('common.error'), false)
        return
      }
    }
    toast(apiText(body, 'error'), false)
  }

  return { showError }
}
