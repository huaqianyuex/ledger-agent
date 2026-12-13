import request from './request'
import BASE_URL from './config'
import { createSseParser, createUtf8Decoder } from './ai.js'

const AGENT_BASE = '/agent'

// ==================== Agent 对话入口（SSE） ====================

/**
 * POST /api/agent/run —— Agent 链路主入口。
 * 事件：run / intent / tool(running|ok|error) / confirm / content / done / error。
 * 与旧 /api/ai/chat/stream 的差异：content.delta 为增量；confirm 携带 token+preview；
 * 确认与撤销分别走 confirmAgent / undoAgent。
 */
export const runAgent = (body, handlers = {}) => {
	const token = uni.getStorageSync('token')
	const url = BASE_URL + AGENT_BASE + '/run'
	const header = {
		'Content-Type': 'application/json',
		'Authorization': token ? `Bearer ${token}` : '',
	}
	const requestBody = {
		sessionId: body.sessionId || '',
		message: body.message || '',
		channel: body.channel || 'h5',
		ledgerId: body.ledgerId || undefined,
	}

	let finished = false
	const finish = () => {
		if (finished) return
		finished = true
		handlers.onDone && handlers.onDone()
	}
	const fail = (err) => {
		if (finished) return
		finished = true
		handlers.onError && handlers.onError(err instanceof Error ? err : new Error((err && err.errMsg) || (err && err.message) || '对话失败'))
	}

	const parse = createSseParser((data) => {
		if (data.type === 'content') {
			handlers.onDelta && handlers.onDelta(data.delta || '')
		} else if (data.type === 'tool') {
			handlers.onTool && handlers.onTool(data)
		} else if (data.type === 'confirm') {
			handlers.onConfirm && handlers.onConfirm(data)
			finish()
		} else if (data.type === 'done') {
			finish()
		} else if (data.type === 'error') {
			fail(new Error(data.message || '对话失败'))
		}
	})

	const controller = { abort: () => { finished = true } }

	// #ifdef H5
	const ac = typeof AbortController !== 'undefined' ? new AbortController() : null
	controller.abort = () => {
		finished = true
		if (ac) ac.abort()
	}
	fetch(url, {
		method: 'POST',
		headers: header,
		body: JSON.stringify(requestBody),
		signal: ac ? ac.signal : undefined,
	}).then(async (res) => {
		if (res.status === 401) {
			fail(new Error('未登录或登录已过期'))
			return
		}
		if (res.status === 429) {
			const body = await res.json().catch(() => null)
			const err = new Error((body && body.message) || '今日额度已用完')
			err.isQuotaExceeded = true
			fail(err)
			return
		}
		if (!res.ok) {
			fail(new Error('请求失败（' + res.status + '）'))
			return
		}
		const reader = res.body.getReader()
		const decoder = new TextDecoder('utf-8')
		while (true) {
			const { done, value } = await reader.read()
			if (done) break
			if (finished) {
				try { await reader.cancel() } catch (e) {}
				break
			}
			parse(decoder.decode(value, { stream: true }))
		}
		finish()
	}).catch((e) => {
		if (e && e.name === 'AbortError') return
		fail(e)
	})
	return controller
	// #endif

	// #ifndef H5
	const task = uni.request({
		url,
		method: 'POST',
		data: requestBody,
		header,
		timeout: 180000,
		enableChunked: true,
		success: (res) => {
			if (res.statusCode === 401) {
				fail(new Error('未登录或登录已过期'))
				return
			}
			if (res.statusCode === 429) {
				const body = typeof res.data === 'string' ? JSON.parse(res.data) : res.data
				const err = new Error((body && body.message) || '今日额度已用完')
				err.isQuotaExceeded = true
				fail(err)
				return
			}
			if (res.statusCode >= 500) {
				fail(new Error('服务器错误，请稍后重试'))
				return
			}
			if (!finished && res.data) {
				parse(typeof res.data === 'string' ? res.data : JSON.stringify(res.data))
			}
			finish()
		},
		fail: (err) => fail(err),
	})

	if (task && typeof task.onChunkReceived === 'function') {
		const decode = createUtf8Decoder()
		task.onChunkReceived((res) => {
			if (finished) return
			parse(decode(res.data))
		})
	}

	controller.abort = () => {
		finished = true
		try { if (task && task.abort) task.abort() } catch (e) {}
	}
	return controller
	// #endif
}

/** 确认 Agent 写操作（服务端执行定稿 payload，不重新调 LLM）。
 *  overrides 可覆盖确认卡改过的金额（按 items[].index 定位）。 */
export const confirmAgent = (token, overrides = []) => {
	return request({
		url: AGENT_BASE + '/confirm',
		method: 'POST',
		data: { token, overrides },
		timeout: 30000,
	})
}

/** 撤销：删除 7 天内 / 修改 5 分钟内回滚 */
export const undoAgent = (token) => {
	return request({
		url: AGENT_BASE + '/undo',
		method: 'POST',
		data: { undoToken: token },
		timeout: 15000,
	})
}