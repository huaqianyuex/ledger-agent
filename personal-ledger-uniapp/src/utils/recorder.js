/**
 * 录音管理器单例桥接 — 配套 AI 页「按住说话」（docs/语音记账实施指南.md §4.4）。
 *
 * ⚠️ uni.getRecorderManager() 是全局单例：onStart/onStop/onError 直接在每次页面
 * 实例创建时注册会**叠加**（页面经 reLaunch 反复重建，旧回调仍挂在单例上），
 * 表现为第二次录音触发两次转写。因此回调只在此处注册一次，页面通过
 * attach/detach 挂接当前实例的处理器（同一时刻仅一个页面用录音）。
 *
 * ⚠️ H5 没有 RecorderManager：uni.getRecorderManager 在 H5 只是个提示桩，会打印
 * "method 'uni.getRecorderManager' not supported" 并返回 undefined。旧实现只判断
 * 它是不是函数，于是继续 .onStart() → TypeError 打断页面 setup，整页渲染连带崩掉。
 * 现在 H5 走浏览器原生 MediaRecorder，对外保持同形的 start/stop/onStart/onStop/onError。
 *
 * onStop 回传的 tempFilePath：App/小程序是文件路径字符串，H5 是 Blob —— api/voice.js
 * 按类型分流（uni.uploadFile 传 Blob 会丢文件名，后端按扩展名校验，无后缀必拒）。
 */

let recorder = null
let bridge = null
let probed = false   // 探测一次就定，避免不支持的环境反复试探

function emit(name, arg) {
	if (bridge && typeof bridge[name] === 'function') bridge[name](arg)
}

/**
 * H5：用 MediaRecorder 拼一个和 RecorderManager 同形的对象。
 * 浏览器不支持（非安全上下文 / 无 MediaRecorder）时返回 null。
 */
function createH5Recorder() {
	if (typeof navigator === 'undefined' || !navigator.mediaDevices
		|| typeof navigator.mediaDevices.getUserMedia !== 'function'
		|| typeof MediaRecorder === 'undefined') {
		return null
	}

	let stream = null
	let media = null
	let chunks = []
	let autoStop = null
	let canceled = false   // 等授权期间用户松手：授权回来后直接释放，别真开始录
	const handlers = { start: null, stop: null, error: null }
	const call = (name, arg) => { if (handlers[name]) handlers[name](arg) }

	function release() {
		if (autoStop) { clearTimeout(autoStop); autoStop = null }
		if (stream) {
			stream.getTracks().forEach(track => track.stop())
			stream = null
		}
		media = null
	}

	return {
		onStart(cb) { handlers.start = cb },
		onStop(cb) { handlers.stop = cb },
		onError(cb) { handlers.error = cb },

		async start(opts = {}) {
			if (media) return
			canceled = false
			try {
				stream = await navigator.mediaDevices.getUserMedia({ audio: true })
			} catch (e) {
				call('error', e)   // 用户拒绝授权 / 设备没有麦克风
				return
			}
			if (canceled) {   // 等授权框期间已经松手了，静默释放
				release()
				return
			}
			const mime = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
				? 'audio/webm;codecs=opus'
				: 'audio/webm'
			try {
				media = new MediaRecorder(stream, { mimeType: mime })
			} catch (e) {
				release()
				call('error', e)
				return
			}
			chunks = []
			media.ondataavailable = (e) => { if (e.data && e.data.size) chunks.push(e.data) }
			media.onstart = () => call('start')
			media.onerror = (e) => { release(); call('error', e) }
			media.onstop = () => {
				const blob = new Blob(chunks, { type: mime.split(';')[0] })
				release()
				if (!blob.size) { call('error'); return }
				call('stop', { tempFilePath: blob, size: blob.size })
			}
			media.start()
			// 页面自己也按 60s 计时；这里按 duration 再兜一层，防后台标签页定时器被节流
			if (opts.duration) {
				autoStop = setTimeout(() => {
					if (media && media.state === 'recording') media.stop()
				}, opts.duration)
			}
		},

		stop() {
			if (!media) {
				// 还在等授权：标记取消并回一个空 stop，让页面复位 recording 与计时器
				canceled = true
				call('stop', null)
				return
			}
			if (media.state !== 'inactive') media.stop()
		}
	}
}

function ensure() {
	if (probed) return
	probed = true

	let mgr = null

	// #ifdef H5
	mgr = createH5Recorder()
	// #endif

	// #ifndef H5
	// App / 小程序：全局单例，回调只注册一次
	if (typeof uni.getRecorderManager === 'function') {
		mgr = uni.getRecorderManager()
	}
	// #endif

	if (!mgr) return   // 环境不支持录音：getRecorder() 返回 null，页面自行提示
	mgr.onStart(() => emit('onStart'))
	mgr.onStop((res) => emit('onStop', res))
	mgr.onError((err) => emit('onError', err))
	recorder = mgr
}

/** 页面挂接录音回调；返回 null 表示当前环境不支持录音 */
export function attachRecorder(handlers) {
	ensure()
	bridge = handlers
	return recorder
}

/** 页面卸载时摘除回调，避免操作已销毁的页面状态 */
export function detachRecorder() {
	bridge = null
}

/** 获取录音管理器；不支持录音的环境返回 null */
export function getRecorder() {
	ensure()
	return recorder
}
