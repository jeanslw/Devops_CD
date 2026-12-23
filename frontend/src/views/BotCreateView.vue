<template>
  <div class="page">
    <div class="app-card" style="max-width: 640px; margin: 0 auto;">
      <div class="card-header">
        <h3>{{ editingId ? $t('bots.editBot') : $t('bots.createBot') }}</h3>
      </div>

      <div class="form-grid" style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;margin-bottom:12px">
        <input v-model="form.name" :placeholder="$t('bots.name')" autofocus>
        <input v-model="form.type" list="botTypes" :placeholder="$t('bots.type')">
        <datalist id="botTypes">
          <option value="dingtalk"></option>
          <option value="wecom"></option>
          <option value="feishu"></option>
          <option value="telegram"></option>
          <option value="slack"></option>
          <option value="discord"></option>
          <option value="teams"></option>
          <option value="custom"></option>
        </datalist>
        <input v-model="form.url" :placeholder="$t('bots.url')" style="grid-column:1/-1">
      </div>

      <div class="form-group" style="margin-bottom:12px">
        <label style="display:block;margin-bottom:4px;font-size:13px;color:#888">{{ $t('bots.template') }}</label>
        <textarea v-model="form.template" :placeholder="$t('bots.templatePlaceholder')" rows="6" style="width:100%;font-family:monospace;font-size:12px;box-sizing:border-box"></textarea>
        <div style="font-size:11px;color:#aaa;margin-top:4px">{{ $t('bots.templateHint') }}</div>
      </div>

      <div style="display:flex;gap:8px">
        <button class="btn btn-primary" @click="doSave">{{ editingId ? $t('common.save') : $t('common.add') }}</button>
        <button class="btn" @click="$router.push('/bots')">{{ $t('common.cancel') }}</button>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, inject } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { useToast } from '@/composables/useToast'
import { useError } from '@/composables/useError'

const auth = inject('auth')
const route = useRoute()
const router = useRouter()
const { t } = useI18n()
const { toast } = useToast()
const { showError } = useError()

const editingId = computed(() => route.params.id ? Number(route.params.id) : 0)
const form = reactive({ name: '', type: 'dingtalk', url: '', template: '' })

onMounted(async () => {
  if (!editingId.value) return
  const r = await fetch(`/api/bots/${editingId.value}`, { headers: auth.A() })
  if (auth.handle401(r)) return
  if (!r.ok) return showError(r)
  const b = await r.json()
  form.name = b.name || ''
  form.type = b.type || 'custom'
  form.url = b.webhook_url || ''
  form.template = b.template || ''
})

async function doSave() {
  const n = form.name.trim()
  const u = form.url.trim()
  if (!n || !u) return toast(t('bots.fillNameAndUrl'), false)
  const method = editingId.value ? 'PUT' : 'POST'
  const url = editingId.value ? `/api/bots/${editingId.value}` : '/api/bots'
  const r = await fetch(url, {
    method,
    headers: { 'Content-Type': 'application/json', ...auth.A() },
    body: JSON.stringify({ name: n, type: form.type, webhook_url: u, template: form.template })
  })
  if (auth.handle401(r)) return
  if (r.ok) {
    toast(t(editingId.value ? 'bots.updated' : 'bots.added'))
    router.push('/bots')
  } else {
    await showError(r)
  }
}
</script>
