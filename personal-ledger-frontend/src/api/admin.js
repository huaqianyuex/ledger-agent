import request from './request'

export const getAdminUserList = (params) => request.get('/admin/users', { params })

export const getAdminUserDetail = (id) => request.get(`/admin/users/${id}`)

export const updateAdminUserStatus = (id, status) => request.put(`/admin/users/${id}/status`, { status })

export const deleteAdminUser = (id) => request.delete(`/admin/users/${id}`)

export const batchDeleteAdminUsers = (ids) => request.post('/admin/users/batch-delete', { ids })

export const getAdminRecords = (params) => request.get('/admin/records', { params })

export const batchDeleteAdminRecords = (ids) => request.post('/admin/records/batch-delete', { ids })

export const getAdminOverview = () => request.get('/admin/statistics/overview')

// —— 财务画像管理（M4）—— 列表 {records,total,page,size}；重建业务失败为 400 + detail
export const getAdminProfiles = (params) => request.get('/admin/profiles', { params })

export const regenerateAdminProfile = (userId) => request.post(`/admin/profiles/${userId}/regenerate`)
