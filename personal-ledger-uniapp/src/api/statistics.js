import { get } from './request'

export const getMonthlyStatistics = (params) => get('/statistics/monthly', params)
export const getCategoryStatistics = (params) => get('/statistics/category', params)

/* 近 N 个月收支趋势（含终点月，逐点带支出环比）；year/month 缺省当前月。
   服务端统一口径，取代概览页原先循环 6 次 monthly 的 N+1 取数。 */
export const getTrendStatistics = (params) => get('/statistics/trend', params)
