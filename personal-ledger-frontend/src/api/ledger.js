import request from './request'

export const getLedgers = () => request.get('/ledgers')
export const createLedger = (data) => request.post('/ledgers', data)
export const getLedger = (id) => request.get(`/ledgers/${id}`)
export const updateLedger = (id, data) => request.patch(`/ledgers/${id}`, data)
export const transferOwner = (id, targetUserId) => request.post(`/ledgers/${id}/transfer`, { targetUserId })
export const leaveLedger = (id) => request.post(`/ledgers/${id}/leave`)
export const dissolveLedger = (id) => request.post(`/ledgers/${id}/dissolve`)

export const getMembers = (id) => request.get(`/ledgers/${id}/members`)
export const changeMemberRole = (id, userId, role) => request.patch(`/ledgers/${id}/members/${userId}`, { role })
export const removeMember = (id, userId) => request.delete(`/ledgers/${id}/members/${userId}`)

export const createInvite = (id) => request.post(`/ledgers/${id}/invites`)
export const listInvites = (id) => request.get(`/ledgers/${id}/invites`)
export const acceptInvite = (code) => request.post('/ledgers/invites/accept', { code })
export const getMyInvites = () => request.get('/ledgers/invites/mine')
export const approveInvite = (id, inviteId) => request.post(`/ledgers/${id}/invites/${inviteId}/approve`)
export const rejectInvite = (id, inviteId) => request.post(`/ledgers/${id}/invites/${inviteId}/reject`)
export const revokeInvite = (id, inviteId) => request.post(`/ledgers/${id}/invites/${inviteId}/revoke`)
export const regenerateInvite = (id, inviteId) => request.post(`/ledgers/${id}/invites/${inviteId}/regenerate`)
