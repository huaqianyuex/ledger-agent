import request from './request'

/* 预算管理（后端契约见 fast_backend -fwature-expansion-version/docs/后端接口文档.md §14）
   未设置预算时 data=null（200，不是错误），调用方据此展示引导态。 */

export const getBudget = (params) => request.get('/budgets', { params })

export const getCurrentBudget = (params) => request.get('/budgets/current', { params })

export const saveBudget = (data) => request.post('/budgets', data)

export const updateBudget = (id, data) => request.put(`/budgets/${id}`, data)

export const deleteBudget = (id) => request.delete(`/budgets/${id}`)
