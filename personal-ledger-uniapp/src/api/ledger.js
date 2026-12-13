import { get, post, patch, del } from './request'

export const getLedgers = () => get('/ledgers')
export const createLedger = (data) => post('/ledgers', data)
export const getLedger = (id) => get(`/ledgers/${id}`)
export const updateLedger = (id, data) => patch(`/ledgers/${id}`, data)
export const transferOwner = (id, targetUserId) => post(`/ledgers/${id}/transfer`, { targetUserId })
export const leaveLedger = (id) => post(`/ledgers/${id}/leave`)
export const dissolveLedger = (id) => post(`/ledgers/${id}/dissolve`)

export const getMembers = (id) => get(`/ledgers/${id}/members`)
export const changeMemberRole = (id, userId, role) => patch(`/ledgers/${id}/members/${userId}`, { role })
export const removeMember = (id, userId) => del(`/ledgers/${id}/members/${userId}`)

export const createInvite = (id) => post(`/ledgers/${id}/invites`)
export const listInvites = (id) => get(`/ledgers/${id}/invites`)
export const acceptInvite = (code) => post('/ledgers/invites/accept', { code })
export const getMyInvites = () => get('/ledgers/invites/mine')
export const approveInvite = (id, inviteId) => post(`/ledgers/${id}/invites/${inviteId}/approve`)
export const rejectInvite = (id, inviteId) => post(`/ledgers/${id}/invites/${inviteId}/reject`)
export const revokeInvite = (id, inviteId) => post(`/ledgers/${id}/invites/${inviteId}/revoke`)
export const regenerateInvite = (id, inviteId) => post(`/ledgers/${id}/invites/${inviteId}/regenerate`)
