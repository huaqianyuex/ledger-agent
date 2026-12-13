import request from './request'

/** Agent 对话入口（SSE）：逐事件回调 run/intent/tool/confirm/content/done/error */
export async function runAgent(body, onEvent) {
  const token = localStorage.getItem('token')
  const res = await fetch('/api/agent/run', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
    },
    body: JSON.stringify({ ...body, channel: body.channel || 'web' }),
  })
  if (!res.ok) {
    let msg = '对话失败'
    try {
      const j = await res.json()
      msg = j?.message || j?.error || msg
    } catch {
      // 非 JSON 错误体
    }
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
          try { onEvent(JSON.parse(line.slice(6))) } catch { /* skip malformed */ }
      }
    }
  }
}

/** 确认写操作：服务端执行定稿 payload，不重新调 LLM */
export function confirmAgent(token) {
  return request.post('/agent/confirm', { token })
}

/** 撤销：删除 7 天 / 修改 5 分钟内回滚 */
export function undoAgent(token) {
  return request.post('/agent/undo', { undoToken: token })
}