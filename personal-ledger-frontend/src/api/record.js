import request from './request'

export const getRecordPage = (params) => request.get('/records', { params })

export const getRecordDetail = (id) => request.get(`/records/${id}`)

export const addRecord = (data) => request.post('/records', data)

export const updateRecord = (id, data) => request.put(`/records/${id}`, data)

export const deleteRecord = (id) => request.delete(`/records/${id}`)

/* 导出账单 CSV（文件流）：成功返回 Blob；限流等错误也是 Blob（JSON 信封），
   调用方需检查 blob.type 是否 application/json（见 Records.jsx::handleExport） */
export const exportRecordsCsv = (params) =>
  request.get('/statistics/export', { params, responseType: 'blob' })
