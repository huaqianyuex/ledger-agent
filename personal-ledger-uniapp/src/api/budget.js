import { get } from './request'

/* 预算管理：未设置预算时 data=null（HTTP 200，非错误）；
   P0 移动端只读展示（概览页预算进度条），设置入口在 Web 端「预算管理」页。 */

export const getBudget = (params) => get('/budgets', params)

export const getCurrentBudget = (params) => get('/budgets/current', params)
