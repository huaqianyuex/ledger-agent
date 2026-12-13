/** 个人账本完全省略 ledgerId，避免 uni-app 把 undefined 序列化成空字符串触发 422。 */
export function withLedger(params = {}, ledgerId) {
	const next = { ...(params || {}) }
	const id = Number(ledgerId)
	if (Number.isInteger(id) && id > 0) next.ledgerId = id
	else delete next.ledgerId
	return next
}
