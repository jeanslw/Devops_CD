<template>
  <div class="card">
    <h3>{{ $t('servers.title') }}
      <button class="btn btn-green btn-sm" style="margin-left:12px" @click="showForm">{{ $t('servers.addServer') }}</button>
      <button class="btn btn-sm" style="margin-left:8px" @click="checkStatus" :disabled="refreshing">
        <span v-if="refreshing" class="status-spinner"></span>
        {{ refreshing ? $t('servers.checking') : $t('servers.refreshStatus') }}
      </button>
    </h3>
    <div style="margin-bottom:8px">
      <label style="display:inline;margin-right:4px">{{ $t('common.filter') }}</label>
      <input v-model="filter" :placeholder="$t('servers.filterPlaceholder')" style="width:auto;display:inline" @input="loadData">
    </div>
    <div class="table-scroll table-scroll-wide">
      <table style="table-layout:fixed">
        <colgroup>
          <col style="width:12%">
          <col style="width:23%">
          <col style="width:7%">
          <col style="width:22%">
          <col style="width:8%">
          <col style="width:28%">
        </colgroup>
        <thead><tr><th>{{ $t('servers.name') }}</th><th>{{ $t('servers.host') }}</th><th>{{ $t('servers.type') }}</th><th>{{ $t('servers.tags') }}</th><th>{{ $t('servers.status') }}</th><th>{{ $t('common.action') }}</th></tr></thead>
        <tbody>
          <tr v-if="loading"><td colspan="6" style="text-align:center;color:#888">{{ $t('common.loading') }}</td></tr>
          <tr v-for="s in filteredServers" :key="s.id">
            <td>{{ s.name }}</td>
            <td>{{ s.host }}:{{ s.port }}</td>
            <td>{{ s.type }}</td>
            <td>
              <span v-for="t in (s.tags||'').split(',').filter(Boolean)" :key="t" class="badge badge-gitlab" style="margin:1px">{{ t }}</span>
            </td>
            <td>
              <span class="status-dot" :class="statusClass(s.id)"></span>
              {{ statusText(s.id) }}
            </td>
            <td>
              <div class="cell-actions">
                <button class="btn btn-edit btn-sm" @click="edit(s)">{{ $t('common.edit') }}</button>
                <button class="btn btn-sm" @click="trustServer(s.id)">{{ $t('servers.trustHost') }}</button>
                <button class="btn btn-red btn-sm" @click="del(s.id)">{{ $t('common.delete') }}</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>

  <!-- Form Card -->
  <div class="card" v-if="showFormCard">
    <h3>{{ editId ? $t('servers.editServer') : $t('servers.addServer') }}</h3>
    <input type="hidden" v-model="editId">
    <div class="grid2" style="margin-bottom:12px">
      <input v-model="form.name" :placeholder="$t('servers.form.name')">
      <input v-model="form.hostPort" :placeholder="$t('servers.form.hostPort')">
      <input v-model="form.user">
      <div style="display:flex;gap:8px;align-items:center">
        <select v-model="form.type" style="flex:1">
          <option value="" disabled>{{ $t('servers.form.typePlaceholder') }}</option>
          <option value="ssh">SSH</option>
          <option value="docker">Docker</option>
          <option value="podman">Podman</option>
          <option value="k8s">K8s</option>
        </select>
        <button class="btn btn-sm" @click="detectContainer" :disabled="detecting">{{ detecting ? $t('servers.detecting') : $t('servers.detectContainer') }}</button>
      </div>
    </div>
    <div style="margin-bottom:12px">
      <label style="margin-bottom:4px;display:block">{{ $t('servers.sshAuth') }}</label>
      <select v-model="form.auth_type" style="width:auto;margin-bottom:8px">
        <option value="password">{{ $t('servers.passwordLogin') }}</option>
        <option value="key">{{ $t('servers.keyLogin') }}</option>
      </select>
      <input v-model="form.password" type="password" :placeholder="$t('servers.sshPassword')" v-if="form.auth_type==='password'" style="margin-bottom:8px">
      <textarea v-model="form.ssh_key" :placeholder="$t('servers.sshKey')" v-else style="height:100px;resize:vertical;font-family:monospace;font-size:12px;width:100%"></textarea>
    </div>
    <div style="margin-bottom:12px">
      <label style="margin-bottom:4px;display:block">{{ $t('servers.tags') }}</label>
      <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:6px">
        <label v-for="t in existingTags" :key="t" class="tag-checkbox-label">
          <input type="checkbox" :value="t" v-model="form.tags"> <span>{{ t }}</span>
        </label>
      </div>
      <input v-model="tagInput" :placeholder="$t('servers.newTagPlaceholder')" style="width:160px;display:inline;margin:0" @keydown.enter.prevent="addCustomTag">
      <button class="btn btn-sm" style="margin:0 0 0 4px" @click="addCustomTag">{{ $t('servers.addTag') }}</button>
      <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:6px">
        <label v-for="t in customTags" :key="t" class="tag-checkbox-label" style="background:rgba(74,222,128,0.1);color:var(--accent);border-color:var(--accent)">
          <input type="checkbox" :value="t" v-model="form.tags" checked> <span>{{ t }}</span>
        </label>
      </div>
    </div>
    <button class="btn btn-green" @click="save">{{ editId ? '💾 ' + $t('common.save') : '＋ ' + $t('common.add') }}</button>
    <button class="btn btn-sm" style="margin-left:8px" @click="testConnection(true)" :disabled="testing">
      {{ testing ? $t('servers.testing') : $t('servers.testAndTrust') }}
    </button>
    <button class="btn btn-edit" v-if="editId" @click="cancelForm" style="margin-left:8px">{{ $t('common.cancel') }}</button>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { useI18n } from 'vue-i18n'
import { useAuth } from '@/composables/useAuth'
import { useToast } from '@/composables/useToast'
import { apiMessage } from '@/composables/useError'
import { confirm } from '@/composables/useConfirm'

const auth = useAuth()
const { t } = useI18n()
const { toast } = useToast()

const servers = ref([])
const loading = ref(true)
const serverStatus = ref({})
const refreshing = ref(false)
const filter = ref('')
const showFormCard = ref(false)
const editId = ref('')
const form = reactive({ name: '', hostPort: '', user: 'root', type: '', auth_type: 'password', password: '', ssh_key: '', tags: [] })
const tagInput = ref('')
const existingTags = ref([])
const customTags = reactive([])
const testing = ref(false)
const detecting = ref(false)

const filteredServers = computed(() => {
  if (!filter.value) return servers.value
  return servers.value.filter(s => (s.tags || '').toLowerCase().includes(filter.value.toLowerCase()))
})

async function loadData() {
  loading.value = true
  let ok = false
  try {
    const r = await fetch(`/api/servers?_=${Date.now()}`, { headers: auth.A() })
    if (!auth.handle401(r)) { servers.value = await r.json(); ok = true }
  } catch (e) {} finally { loading.value = false }
  if (ok) checkStatus()
}

function statusClass(id) {
  const st = serverStatus.value[id]
  if (st === undefined) return ''
  return st ? 'online' : 'offline'
}

function statusText(id) {
  const st = serverStatus.value[id]
  if (st === undefined) return t('servers.checking')
  return st ? t('servers.online') : t('servers.offline')
}

async function checkStatus() {
  refreshing.value = true
  try {
    const r = await fetch(`/api/servers/status?_=${Date.now()}`, { headers: auth.A() })
    if (auth.handle401(r)) return
    serverStatus.value = await r.json()
  } catch (e) {} finally { refreshing.value = false }
}

async function loadTags() {
  try {
    const r = await fetch('/api/tags', { headers: auth.A() })
    if (auth.handle401(r)) return
    const tags = await r.json()
    existingTags.value = tags.map(t => t.name)
  } catch (e) {}
}

function showForm() {
  editId.value = ''
  Object.assign(form, { name: '', hostPort: '', user: 'root', type: '', auth_type: 'password', password: '', ssh_key: '', tags: [] })
  customTags.splice(0, customTags.length)
  tagInput.value = ''
  showFormCard.value = true
}

function cancelForm() {
  showFormCard.value = false
  editId.value = ''
}

function formBody() {
  const h = form.hostPort.trim()
  const hostParts = h.split(':')
  return {
    name: form.name.trim(), host: hostParts[0], port: parseInt(hostParts[1] || '22'), user: form.user.trim() || 'root',
    auth_type: form.auth_type, password: form.auth_type === 'password' ? form.password : '',
    ssh_key: form.auth_type === 'key' ? form.ssh_key.trim() : '',
    tags: form.tags.join(','), type: form.type || 'ssh'
  }
}

async function save() {
  const n = form.name.trim()
  const h = form.hostPort.trim()
  if (!n || !h) return toast(t('servers.fillNameAndHost'), false)
  if (!form.type) return toast(t('servers.typeRequired'), false)
  const body = formBody()
  const isEdit = !!editId.value
  const url = isEdit ? `/api/servers/${editId.value}` : '/api/servers'
  const method = isEdit ? 'PUT' : 'POST'
  const r = await fetch(url, {
    method,
    headers: { 'Content-Type': 'application/json', ...auth.A() },
    body: JSON.stringify(body)
  })
  if (auth.handle401(r)) return
  const d = await r.json()
  toast(d.success ? (isEdit ? t('servers.updated') : t('servers.added')) : t('common.failed'), d.success)
  if (d.success) { cancelForm(); loadData() }
}

function addCustomTag() {
  const t = tagInput.value.trim()
  if (!t) return
  if (!form.tags.includes(t)) form.tags.push(t)
  if (!customTags.includes(t)) customTags.push(t)
  tagInput.value = ''
}

async function edit(s) {
  form.name = s.name
  form.hostPort = s.host + ':' + s.port
  form.user = s.user
  form.type = s.type || ''
  form.auth_type = s.auth_type || 'password'
  form.password = s.password || ''
  form.ssh_key = s.ssh_key || ''
  form.tags = (s.tags || '').split(',').filter(Boolean).map(t => t.trim())
  editId.value = String(s.id)
  customTags.splice(0, customTags.length)
  tagInput.value = ''
  showFormCard.value = true
  await loadTags()
  form.tags.forEach(t => {
    if (!existingTags.value.includes(t) && !customTags.includes(t)) {
      customTags.push(t)
    }
  })
}

async function del(id) {
  if (!await confirm({ text: t('servers.confirmDelete'), danger: true })) return
  const r = await fetch(`/api/servers/${id}`, { method: 'DELETE', headers: auth.A() })
  if (auth.handle401(r)) return
  toast(t('servers.deleted'), true)
  loadData()
}

async function detectContainer() {
  const n = form.name.trim()
  const h = form.hostPort.trim()
  if (!n || !h) return toast(t('servers.fillNameAndHost'), false)
  detecting.value = true
  try {
    const sid = encodeURIComponent(editId.value || 0)
    const r = await fetch(`/api/servers/detect-container?trust=false&sid=${sid}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...auth.A() },
      body: JSON.stringify(formBody())
    })
    if (auth.handle401(r)) return
    const d = await r.json()
    if (!d.success) return toast(apiMessage(d, 'common.failed'), false)
    const engines = Array.isArray(d.data?.engines) ? d.data.engines : []
    if (engines.length === 1) {
      form.type = engines[0]
      toast(t('servers.detectedType', { type: engines[0] }), true)
    } else if (engines.length > 1) {
      toast(t('servers.detectMultiple', { engines: engines.join(', ') }), false)
    } else {
      toast(t('servers.detectNone'), false)
    }
  } catch (e) {
    toast(String(e), false)
  } finally {
    detecting.value = false
  }
}

async function testConnection(trust = false) {
  const n = form.name.trim()
  const h = form.hostPort.trim()
  if (!n || !h) return toast(t('servers.fillNameAndHost'), false)
  const body = formBody()
  testing.value = true
  try {
    const qs = []
    if (trust) qs.push('trust=true')
    if (editId.value) qs.push(`sid=${encodeURIComponent(editId.value)}`)
    const url = `/api/servers/test-connection${qs.length ? '?' + qs.join('&') : ''}`
    const r = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...auth.A() },
      body: JSON.stringify(body)
    })
    if (auth.handle401(r)) return
    const d = await r.json()
    if (d.success) {
      let msg = apiMessage(d, 'common.failed')
      if (trust && d.data?.key_fingerprint) {
        msg += ' | ' + t('servers.keyFingerprint') + ': ' + d.data.key_fingerprint
      }
      toast(msg, true)
    } else {
      toast(apiMessage(d, 'common.failed'), false)
    }
  } catch (e) {
    toast(String(e), false)
  } finally {
    testing.value = false
  }
}

async function trustServer(id) {
  if (!await confirm({ text: t('servers.confirmTrust') })) return
  const r = await fetch(`/api/servers/${id}/trust`, {
    method: 'POST',
    headers: auth.A()
  })
  if (auth.handle401(r)) return
  const d = await r.json()
  if (d.success) {
    let msg = d.message
    if (d.data?.key_fingerprint) {
      msg += ' | ' + t('servers.keyFingerprint') + ': ' + d.data.key_fingerprint
    }
    toast(msg, true)
  } else {
    toast(d.message || t('common.failed'), false)
  }
}

onMounted(() => { loadData(); loadTags() })
</script>
