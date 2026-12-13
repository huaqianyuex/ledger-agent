import request from './request'

/** 管理助手对话入口（SSE）：run/intent/tool/preview/confirm/content/done/error */
export async function runAdminAssistant(body, onEvent) {
  const token = localStorage.getItem('token')
  const res = await fetch('/api/admin/assistant/run', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
    },
    body: JSON.stringify({ ...body, channel: 'web' }),
  })
  if (!res.ok) {
    let msg = '对话失败'
    try {
      const j = await res.json()
      msg = j?.message || j?.error || msg
    } catch { /* ignore */ }
    const err = new Error(msg)
    err.status = res.status
    throw err
  }
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const lines = buffer.split('\n')
    buffer = lines.pop() || ''
    for (const line of lines) {
      if (line.startsWith('data: ')) {
        try { onEvent(JSON.parse(line.slice(6))) } catch { /* skip */ }
      }
    }
  }
}

export function confirmAdminTask({ token, password }) {
  return request.post('/admin/assistant/confirm', { token, password: password || undefined })
}
export function getAdminTasks(params) {
  return request.get('/admin/assistant/tasks', { params })
}
export function getAdminTask(taskId) {
  return request.get(`/admin/assistant/tasks/${taskId}`)
}
export function getAdminTaskItems(taskId, params) {
  return request.get(`/admin/assistant/tasks/${taskId}/items`, { params })
}
export function cancelAdminTask(taskId) {
  return request.post(`/admin/assistant/tasks/${taskId}/cancel`)
}
export function retryAdminTask(taskId) {
  return request.post(`/admin/assistant/tasks/${taskId}/retry`)
}
export function compensateAdminTask(taskId) {
  return request.post(`/admin/assistant/tasks/${taskId}/compensate`)
}
export function parseAdminTargets(file) {
  const form = new FormData()
  form.append('file', file)
  return request.post('/admin/assistant/targets/parse', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
}
export function getAdminTemplates() {
  return request.get('/admin/assistant/templates')
}
export function createAdminTemplate(data) {
  return request.post('/admin/assistant/templates', data)
}
export function updateAdminTemplate(id, data) {
  return request.put(`/admin/assistant/templates/${id}`, data)
}
export function deleteAdminTemplate(id) {
  return request.delete(`/admin/assistant/templates/${id}`)
}
export function previewAdminTemplate(id, data) {
  return request.post(`/admin/assistant/templates/${id}/preview`, data)
}
export function getMyPermissions() {
  return request.get('/admin/assistant/permissions/me')
}
export function getAdminPermissionAdmins() {
  return request.get('/admin/assistant/permissions')
}
export function updateAdminPermissions(adminId, permissions) {
  return request.put(`/admin/assistant/permissions/${adminId}`, { permissions })
}
export function getAuditLogs(params) {
  return request.get('/admin/assistant/audit', { params })
}
export function getAdminAssistantEnabled() {
  return getMyPermissions().then((r) => r.code === 200)
}
