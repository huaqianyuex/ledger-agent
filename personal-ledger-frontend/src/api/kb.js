import request from './request'

/**
 * 知识库管理（管理端 /api/admin/kb，M3）—— {code,message,data} 信封契约。
 *
 * 字段口径与后端 schemas 对齐：
 * - 条目：title(≤200)/category(≤50)/tags(逗号分隔,≤255)/content(markdown,≤20万)/
 *   sourceRef(≤500)/effectiveDate/expireDate(YYYY-MM-DD)；
 * - 索引状态 indexStatus：0=待索引 1=已索引 2=失败（失败原因见 indexError）；
 * - 条目状态 status：1=生效 0=已下线（软下线，读路径立即不可见）。
 */

export function listKbEntries(params) {
  // params: { keyword, category, indexStatus, page, size }
  return request.get('/admin/kb/entries', { params })
}

export function getKbEntryDetail(id) {
  // 返回 { entry, chunks: [{id, chunkIndex, headingPath, charCount, embeddingModel, embeddingDim}] }
  return request.get(`/admin/kb/entries/${id}`)
}

export function createKbEntry(data) {
  // 409 = 相同正文已存在；data.piiWarnings 非空表示命中敏感信息（仅告警不阻断）
  return request.post('/admin/kb/entries', data)
}

export function updateKbEntry(id, data) {
  // 部分更新：仅传需要修改的字段；正文变化会 version+1 并重新向量化
  return request.put(`/admin/kb/entries/${id}`, data)
}

export function deleteKbEntry(id) {
  // 软下线：读路径立即不可见，向量异步删除
  return request.delete(`/admin/kb/entries/${id}`)
}

export function reindexKbEntry(id) {
  // 已下线条目后端返回 400「条目已下线，请先恢复后再重建索引」
  return request.post(`/admin/kb/entries/${id}/reindex`)
}

export function getKbStats() {
  // { backend, ok, vectorCount, dim, embeddingModel, faqDualWrite, faqRead,
  //   faqShadow, tasks: {pending,processing,completed,failed}, activeChunks,
  //   entries, citations }
  return request.get('/admin/kb/stats')
}

export function kbSearchTest(data) {
  // data: { query, topK }; 返回 { query, gate, mode: vector|keyword|empty, results }
  return request.post('/admin/kb/search-test', data)
}
