import { useState, useEffect, useMemo } from 'react'
import { Row, Col, DatePicker, Typography, Tag, Skeleton } from 'antd'
import {
  BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer,
} from 'recharts'
import { ArrowUpOutlined, ArrowDownOutlined, WalletOutlined, FundOutlined } from '@ant-design/icons'
import dayjs from 'dayjs'
import { getAnnualStatistics, getForecast } from '../api/statistics'
import { StatCard, PageHeader, EmptyState, ErrorState, SectionTitle, AnimatedRoute } from '../components/ui'
import useMediaQuery from '../hooks/useMediaQuery'
import { extractErrorMessage } from '../utils/error'
import { useLedger } from '../context/LedgerContext'
import { tokens } from '../theme/tokens'

const { Text } = Typography

export default function AnnualReport() {
  const now = dayjs()
  const [year, setYear] = useState(now)
  const [monthly, setMonthly] = useState([])
  const [forecast, setForecast] = useState(undefined)   // undefined=加载中 null=样本不足
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  const isMobile = useMediaQuery('(max-width: 767px)')
  const { activeLedgerId } = useLedger()

  const fetchData = async (date) => {
    setLoading(true)
    setError(null)
    try {
      const res = await getAnnualStatistics({ year: date.year(), ledgerId: activeLedgerId || undefined })
      if (res.code === 200) setMonthly(res.data || [])
      // 预测是辅助信息：失败/样本不足静默降级为「暂不可预测」
      try {
        const f = await getForecast({ ledgerId: activeLedgerId || undefined })
        setForecast(f.code === 200 ? f.data : null)
      } catch {
        setForecast(null)
      }
    } catch (e) {
      setError(extractErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { fetchData(year) }, [year, activeLedgerId])

  const totals = useMemo(() => {
    const income = monthly.reduce((s, p) => s + Number(p.totalIncome), 0)
    const expense = monthly.reduce((s, p) => s + Number(p.totalExpense), 0)
    return {
      income,
      expense,
      balance: income - expense,
      monthlyAvg: expense / Math.max(1, monthly.filter((p) => Number(p.totalExpense) > 0).length),
      activeMonths: monthly.filter((p) => Number(p.totalIncome) > 0 || Number(p.totalExpense) > 0).length,
    }
  }, [monthly])

  const chartData = useMemo(() => monthly.map((p) => ({
    label: `${Number(p.month.slice(5))}月`,
    收入: Number(p.totalIncome),
    支出: Number(p.totalExpense),
  })), [monthly])

  if (loading) {
    return (
      <AnimatedRoute>
        <PageHeader title="年度报告" />
        <Skeleton active paragraph={{ rows: 8 }} />
      </AnimatedRoute>
    )
  }

  if (error) {
    return (
      <AnimatedRoute>
        <PageHeader title="年度报告" />
        <ErrorState description={error} onRetry={() => fetchData(year)} />
      </AnimatedRoute>
    )
  }

  const yearPicker = (
    <DatePicker
      picker="year"
      value={year}
      onChange={(d) => setYear(d || now)}
      allowClear={false}
      disabledDate={(d) => d && d.year() > now.year()}
      style={{ width: isMobile ? '100%' : 140 }}
      size={isMobile ? 'middle' : 'large'}
    />
  )

  return (
    <AnimatedRoute>
      <PageHeader title="年度报告" action={yearPicker} />

      <Row gutter={isMobile ? [8, 8] : [16, 16]} style={{ marginBottom: 'var(--space-base)' }}>
        <Col xs={12} md={6}>
          <StatCard icon={ArrowUpOutlined} label={`${year.year()} 年总收入`}
                    value={totals.income} color="income" compact={isMobile} />
        </Col>
        <Col xs={12} md={6}>
          <StatCard icon={ArrowDownOutlined} label={`${year.year()} 年总支出`}
                    value={totals.expense} color="expense" compact={isMobile} />
        </Col>
        <Col xs={12} md={6}>
          <StatCard icon={WalletOutlined} label="年结余"
                    value={totals.balance} color="balance"
                    balance={totals.balance} compact={isMobile} />
        </Col>
        <Col xs={12} md={6}>
          <StatCard icon={FundOutlined} label="有支出月份月均支出"
                    value={totals.monthlyAvg} color="info" compact={isMobile} />
        </Col>
      </Row>

      <Row gutter={isMobile ? [8, 8] : [16, 16]}>
        <Col xs={24} lg={14}>
          <div className="card-base" style={{
            padding: isMobile ? 'var(--space-base)' : 'var(--space-base) var(--space-xl)',
            height: '100%', boxSizing: 'border-box',
          }}>
            <SectionTitle title={`${year.year()} 年月度收支`} dotColor="primary" />
            <div style={{ marginTop: 'var(--space-md)' }}>
              {totals.activeMonths === 0 ? (
                <EmptyState title={`${year.year()} 年暂无记账数据`} size="small" />
              ) : (
                <ResponsiveContainer width="100%" height={tokens.chart.height + 64}>
                  <BarChart data={chartData} margin={{ top: 8, right: 8, bottom: 0, left: -16 }}>
                    <CartesianGrid strokeDasharray="3 3" stroke="var(--color-border-secondary)" vertical={false} />
                    <XAxis dataKey="label" tick={{ fontSize: tokens.chart.tickFontSize, fill: 'var(--color-text-tertiary)' }} axisLine={false} tickLine={false} />
                    <YAxis
                      tick={{ fontSize: tokens.chart.tickFontSize, fill: 'var(--color-text-tertiary)' }}
                      axisLine={false} tickLine={false}
                      tickFormatter={(v) => (v >= 10000 ? `${(v / 10000).toFixed(1)}万` : v)}
                    />
                    <Tooltip
                      formatter={(v) => `¥${Number(v).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}`}
                      cursor={{ fill: 'var(--color-bg-subtle)' }}
                    />
                    <Legend wrapperStyle={{ fontSize: tokens.chart.legendFontSize }} iconType="circle" iconSize={8} />
                    <Bar dataKey="收入" fill="var(--color-success)" radius={[3, 3, 0, 0]} maxBarSize={22} />
                    <Bar dataKey="支出" fill="var(--color-danger)" radius={[3, 3, 0, 0]} maxBarSize={22} />
                  </BarChart>
                </ResponsiveContainer>
              )}
            </div>
          </div>
        </Col>

        <Col xs={24} lg={10}>
          <div className="card-base" style={{
            padding: isMobile ? 'var(--space-base)' : 'var(--space-base) var(--space-xl)',
            height: '100%', boxSizing: 'border-box',
          }}>
            <SectionTitle title="下月趋势预测" dotColor="warning" />
            {forecast ? (
              <div style={{ marginTop: 'var(--space-md)', display: 'flex', flexDirection: 'column', gap: 'var(--space-md)' }}>
                <div style={{ display: 'flex', alignItems: 'baseline', gap: 'var(--space-sm)' }}>
                  <Text style={{ fontSize: 'var(--font-size-sm)', color: 'var(--color-text-secondary)' }}>
                    {forecast.nextMonth} 预测支出
                  </Text>
                  <Tag color={forecast.expenseTrend === 'up' ? 'error' : forecast.expenseTrend === 'down' ? 'success' : 'default'}
                       style={{ marginInlineEnd: 0 }}>
                    {{ up: '呈上升趋势', down: '呈下降趋势', flat: '基本持平' }[forecast.expenseTrend] || '基本持平'}
                  </Tag>
                </div>
                <Text strong style={{ fontSize: 28, color: 'var(--color-text)', fontFamily: 'var(--font-family-code, monospace)' }}>
                  ¥{Number(forecast.predictedExpense).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                </Text>
                <Text style={{ fontSize: 'var(--font-size-sm)', color: 'var(--color-text-secondary)' }}>
                  预测收入 ¥{Number(forecast.predictedIncome).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                  {' · '}预测结余 ¥{Number(forecast.predictedBalance).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                </Text>
                <Text style={{ fontSize: 'var(--font-size-xs)', color: 'var(--color-text-tertiary)' }}>
                  基于近 {forecast.basedOnMonths} 个月线性回归；支出月度波动约 {forecast.volatility}%。
                  预测为参考值，请结合实际消费计划调整。
                </Text>
              </div>
            ) : (
              <div style={{ marginTop: 'var(--space-md)' }}>
                <EmptyState
                  title="暂不可预测"
                  description="需要至少 2 个有支出的月份作为样本，先多记几个月账单再来查看趋势预测"
                  size="small"
                />
              </div>
            )}
          </div>
        </Col>
      </Row>
    </AnimatedRoute>
  )
}
