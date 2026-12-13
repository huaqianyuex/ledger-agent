import BASE_URL from './config'

/**
 * 语音转写 / 开关下发 — 配套后端 /api/ai/voice/*（docs/语音记账实施指南.md §4.2）。
 *
 * 不能复用 api/request.js：uni.uploadFile 的 res.data 是字符串、不走 request
 * 的拦截器，因此单独封装，仅对齐其 401 / 错误提示口径。
 */

/** 与 request.js 同口径的 401 处理：清 token 回登录页 */
function handleUnauthorized() {
	uni.removeStorageSync('token')
	uni.reLaunch({ url: '/pages/login/index' })
}

/**
 * H5 专用：MediaRecorder 产出的是 Blob，不能走 uni.uploadFile。
 * 该实现内部把无 name 的 blob 命名成 `file-<时间戳>`，后端按扩展名校验
 * （mp3/m4a/wav/aac/webm/ogg），没有后缀必然被拒。这里用原生 fetch 显式
 * 指定 record.webm，顺带省掉 base64 中转。
 */
// #ifdef H5
async function transcribeBlobH5(blob) {
	const token = uni.getStorageSync('token')
	const form = new FormData()
	form.append('file', blob, 'record.webm')
	const res = await fetch(BASE_URL + '/ai/voice/transcribe', {
		method: 'POST',
		headers: { 'Authorization': token ? `Bearer ${token}` : '' },
		body: form
	})
	if (res.status === 401) {
		handleUnauthorized()
		throw new Error('未登录或登录已过期')
	}
	let body = null
	try { body = await res.json() } catch (e) { body = null }
	if (!body) throw new Error('语音识别返回异常')
	if (body.error) throw new Error(body.error)
	return body
}
// #endif

/**
 * 语音转写：上传录音文件，返回识别文本。
 * @param {string|Blob} filePath - 录音临时路径（App/小程序）；H5 下是 MediaRecorder 的 Blob
 * @returns {Promise<{text:string, language?:string, confidence?:number}>}
 *   text 为空字符串表示没听清（不是故障，由调用方提示重试）
 */
export const transcribeVoice = (filePath) => {
	// #ifdef H5
	if (typeof Blob !== 'undefined' && filePath instanceof Blob) {
		return transcribeBlobH5(filePath)
	}
	// #endif
	return new Promise((resolve, reject) => {
		const token = uni.getStorageSync('token')
		uni.uploadFile({
			url: BASE_URL + '/ai/voice/transcribe',
			filePath,
			name: 'file',
			header: { 'Authorization': token ? `Bearer ${token}` : '' },
			timeout: 30000,
			success: (res) => {
				if (res.statusCode === 401) {
					handleUnauthorized()
					reject(new Error('未登录或登录已过期'))
					return
				}
				let body = null
				try { body = JSON.parse(res.data) } catch (e) { body = null }
				if (!body) { reject(new Error('语音识别返回异常')); return }
				if (body.error) { reject(new Error(body.error)); return }
				resolve(body)
			},
			fail: (err) => {
				const msg = (err && err.errMsg) || ''
				reject(new Error(msg.includes('timeout') ? '识别超时，请重试' : '语音上传失败'))
			}
		})
	})
}

/**
 * 语音功能开关（前端据此隐藏话筒入口）。
 * @returns {Promise<{enabled:boolean, maxSeconds:number}>}
 */
export const getVoiceConfig = () => {
	return new Promise((resolve, reject) => {
		const token = uni.getStorageSync('token')
		uni.request({
			url: BASE_URL + '/ai/voice/config',
			method: 'GET',
			header: { 'Authorization': token ? `Bearer ${token}` : '' },
			timeout: 15000,
			success: (res) => {
				if (res.statusCode === 401) {
					handleUnauthorized()
					reject(new Error('未登录或登录已过期'))
					return
				}
				if (res.statusCode !== 200 || !res.data || res.data.error) {
					reject(new Error('语音配置获取失败'))
					return
				}
				resolve(res.data)
			},
			fail: () => reject(new Error('网络连接失败'))
		})
	})
}
