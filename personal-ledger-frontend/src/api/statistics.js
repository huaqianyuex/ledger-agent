import request from './request'

export const getMonthlyStatistics = (params) => request.get('/statistics/monthly', { params })

export const getCategoryStatistics = (params) => request.get('/statistics/category', { params })

/* 近 N 个月收支趋势（含终点月，逐点带支出环比）；year/month 缺省当前月，
   Dashboard 切历史月时传所选月为终点。服务端统一口径，取代前端循环 6 次 monthly。 */
export const getTrendStatistics = (params) => request.get('/statistics/trend', { params })

/* 年度现金流（指定年 12 个月序列，出参同 trend）与下月预测（样本不足 data=null） */
export const getAnnualStatistics = (params) => request.get('/statistics/annual', { params })
export const getForecast = (params) => request.get('/statistics/forecast', { params })
