import { useState, useEffect, useMemo } from 'react'
import { Row, Col, Table, DatePicker, Typography, Button } from 'antd'
import { useNavigate } from 'react-router-dom'
import {
  LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, Legend,
  PieChart, Pie, Cell, ResponsiveContainer,
} from 'recharts'
import { ArrowUpOutlined, ArrowDownOutlined, WalletOutlined, PieChartOutlined } from '@ant-design/icons'
import dayjs from 'dayjs'
import { getMonthlyStatistics, getCategoryStatistics, getTrendStatistics } from '../api/statistics'
import { getCurrentBudget } from '../api/budget'
import { chartColors } from '../theme/palette'
import { tokens } from '../theme/tokens'
import { StatCard, PageHeader, SectionTitle, EmptyState, ErrorState, Money, SkeletonCard, StatsRowSkeleton, AnimatedRoute } from '../components/ui'
import useMediaQuery from '../hooks/useMediaQuery'
import { extractErrorMessage } from '../utils/error'
import { useLedger } from '../context/LedgerContext'

const { MonthPicker } = DatePicker
const { Text } = Typography

function ChartTooltip({ active, payload, label }) {
  if (!active || !payload?.length) return null
  return (
    <div className="card-base" style={{ padding: '8px 12px', fontSize: 'var(--font-size-sm)' }}>
      {label !== undefined && (
        <div style={{ color: 'var(--color-text-secondary)', marginBottom: 'var(--space-xs)' }}>{label}</div>
      )}
      {payload.map((p, i) => (
        <div key={i} style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <span style={{ width: 8, height: 8, borderRadius: 'var(--radius-full)', flexShrink: 0, background: p.color || p.payload?.fill }} />
          <span style={{ color: 'var(--color-text-secondary)' }}>{p.name}</span>
          <span className="money" style={{ fontWeight: 600, color: 'var(--color-text)' }}>
            ¥{Number(p.value).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
          </span>
        </div>
      ))}
    </div>
  )
}

export default function Dashboard() {
  const now = dayjs()
  const navigate = useNavigate()
  const [month, setMonth] = useState(now)
  const [monthlyData, setMonthlyData] = useState(null)
  const [expenseData, setExpenseData] = useState([])
  const [incomeData, setIncomeData] = useState([])
  const [trendData, setTrendData] = useState([])
  const [budgetData, setBudgetData] = useState(null)   // null=未设置预算
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  const isMobile = useMediaQuery('(max-width: 767px)')
  const { activeLedgerId } = useLedger()

  const fetchData = async (date) => {
    setLoading(true)
    setError(null)
    const year = date.year()
    const m = date.month() + 1

    try {
      // 三个核心请求决定整页能否渲染，任一失败即进入错误态；
      // 趋势与预算属辅助信息，用 allSettled 允许单边失败降级（趋势空、预算不显示卡片内容）。
      // 趋势已切服务端 /statistics/trend（以所选月为终点），取代原先循环 6 次 monthly 的 N+1 取数。
      const [core, trendRes, budgetRes] = await Promise.all([
        Promise.all([
          getMonthlyStatistics({ year, month: m, ledgerId: activeLedgerId || undefined }),
          getCategoryStatistics({ year, month: m, type: 0, ledgerId: activeLedgerId || undefined }),
          getCategoryStatistics({ year, month: m, type: 1, ledgerId: activeLedgerId || undefined }),
        ]),
        getTrendStatistics({ months: 6, year, month: m, ledgerId: activeLedgerId || undefined }),
        getCurrentBudget({ ledgerId: activeLedgerId || undefined }).catch(() => null),
      ])

      const [monthlyRes, expenseRes, incomeRes] = core

      if (monthlyRes.code === 200) setMonthlyData(monthlyRes.data)
      if (expenseRes.code === 200) setExpenseData(expenseRes.data)
      if (incomeRes.code === 200) setIncomeData(incomeRes.data)
      if (trendRes?.code === 200) {
        setTrendData((trendRes.data || []).map((p) => ({
          label: `${Number(p.month.slice(5))}月`,
          收入: Number(p.totalIncome),
          支出: Number(p.totalExpense),
        })))
      } else {
        setTrendData([])
      }
      setBudgetData(budgetRes?.code === 200 ? budgetRes.data : null)
    } catch (e) {
      setError(extractErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { fetchData(month) }, [month, activeLedgerId])

  const categoryColumns = (type) => [
    {
      title: '分类',
      dataIndex: 'categoryName',
      key: 'categoryName',
      render: (text) => <Text strong style={{ color: 'var(--color-text)' }}>{text}</Text>,
    },
    {
      title: '金额',
      dataIndex: 'amount',
      key: 'amount',
      render: (v) => <Money value={v} type={type} />,
    },
    {
      title: '占比',
      dataIndex: 'percentage',
      key: 'percentage',
      render: (v) => (
        <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-sm)' }}>
          <div className="progress-bar-track">
            <div className="progress-bar-fill" style={{ width: `${v}%` }} />
          </div>
          <Text style={{ color: 'var(--color-text-secondary)', fontSize: 'var(--font-size-sm)' }}>{v}%</Text>
        </div>
      ),
    },
  ]

  const monthPicker = (
    <MonthPicker
      value={month}
      onChange={(d) => setMonth(d || now)}
      allowClear={false}
      style={{ width: isMobile ? '100%' : 180 }}
      size={isMobile ? 'middle' : 'large'}
    />
  )

  /* 原型口径的 KPI 趋势行：环比上月（用服务端趋势数据的最近两月计算），
     数据不足时不伪造百分比，只显示中性说明 */
  const trendRows = useMemo(() => {
    const rows = []
    if (trendData.length >= 2) {
      const prev = trendData[trendData.length - 1]
      const before = trendData[trendData.length - 2]
      const pct = (cur, old) => {
        if (!old) return null
        return `${((cur - old) / Math.abs(old) * 100).toFixed(1)}%`
      }
      const expDelta = pct(prev.支出, before.支出)
      const incDelta = pct(prev.收入, before.收入)
      rows.push({
        expense: expDelta != null
          ? <Text style={{ color: 'var(--color-danger)', fontSize: 'var(--font-size-sm)' }}>较上月同期 {expDelta}</Text>
          : <Text style={{ color: 'var(--color-text-tertiary)', fontSize: 'var(--font-size-sm)' }}>较上月同期 --</Text>,
        income: incDelta != null
          ? <Text style={{ color: 'var(--color-text-tertiary)', fontSize: 'var(--font-size-sm)' }}>较上月同期 {incDelta}</Text>
          : <Text style={{ color: 'var(--color-text-tertiary)', fontSize: 'var(--font-size-sm)' }}>较上月同期 --</Text>,
      })
    }
    return rows[0] || null
  }, [trendData])

  if (loading) {
    return (
      <AnimatedRoute>
        <PageHeader title="数据概览" action={monthPicker} />
        <StatsRowSkeleton count={3} compact={isMobile} />
        <Row gutter={[isMobile ? 0 : 24, isMobile ? 16 : 0]}>
          <Col xs={24} lg={14}>
            <SkeletonCard type="table" rows={4} />
          </Col>
          <Col xs={24} lg={10}>
            <SkeletonCard type="table" rows={4} />
          </Col>
        </Row>
      </AnimatedRoute>
    )
  }

  if (error) {
    return (
      <AnimatedRoute>
        <PageHeader title="数据概览" action={monthPicker} />
        <ErrorState description={error} onRetry={() => fetchData(month)} />
      </AnimatedRoute>
    )
  }

  if (!monthlyData) {
    return (
      <AnimatedRoute>
        <PageHeader title="数据概览" action={monthPicker} />
        <EmptyState title="暂无统计数据" description="请选择月份查看账单统计" />
      </AnimatedRoute>
    )
  }

  return (
    <AnimatedRoute>
      {/* 原型口径页头：欢迎语（左）+ 月份选择（右） */}
      <div className="flex-between" style={{ marginBottom: 'var(--space-lg)', flexWrap: 'wrap', gap: 'var(--space-md)' }}>
        <div>
          <h2 style={{
            fontSize: 'var(--font-size-2xl)',
            fontWeight: 'var(--font-weight-bold)',
            color: 'var(--color-text)',
            margin: 0,
            lineHeight: 'var(--line-height-tight)',
          }}>
            {month.format('M月D日') === now.format('M月D日') ? '早上好，欢迎回来！' : `${month.format('YYYY年M月')} 概览`}
          </h2>
          <Text style={{ color: 'var(--color-text-secondary)', fontSize: 'var(--font-size-md)', marginTop: 'var(--space-xs)', display: 'block' }}>
            这里是您的核心财务指标概览。
          </Text>
        </div>
        {monthPicker}
      </div>

      {/* KPI 卡：原型为 3 卡（支出/收入/结余），左缘 4px 语义色边框 */}
      <Row gutter={isMobile ? [8, 8] : [16, 16]} style={{ marginBottom: 'var(--space-base)' }}>
        <Col xs={24} md={8}>
          <StatCard
            icon={ArrowDownOutlined}
            label="本月支出"
            value={Number(monthlyData.totalExpense)}
            color="expense"
            trend={trendRows?.expense}
            compact={isMobile}
          />
        </Col>
        <Col xs={24} md={8}>
          <StatCard
            icon={ArrowUpOutlined}
            label="本月收入"
            value={Number(monthlyData.totalIncome)}
            color="income"
            trend={trendRows?.income}
            compact={isMobile}
          />
        </Col>
        <Col xs={24} md={8}>
          <StatCard
            icon={WalletOutlined}
            label="本月结余"
            value={Number(monthlyData.balance)}
            color="balance"
            balance={Number(monthlyData.balance)}
            compact={isMobile}
          />
        </Col>
      </Row>

      {/* 本月预算进度卡（原型结构：分类进度条 + 查看全部） */}
      {budgetData && budgetData.items?.length > 0 && (
        <div className="card-base" style={{
          padding: isMobile ? 'var(--space-base)' : 'var(--space-base) var(--space-xl)',
          marginBottom: 'var(--space-base)',
        }}>
          <div className="flex-between" style={{ marginBottom: 'var(--space-lg)' }}>
            <h3 style={{
              fontSize: 'var(--font-size-lg)',
              fontWeight: 'var(--font-weight-semibold)',
              color: 'var(--color-text)',
              margin: 0,
            }}>
              本月预算进度
            </h3>
            <Button
              type="link"
              size="small"
              onClick={() => navigate('/budgets')}
              style={{ padding: 0, fontSize: 'var(--font-size-sm)' }}
            >
              查看全部
            </Button>
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-lg)' }}>
            {budgetData.items.slice(0, 6).map((it) => {
              const pct = Math.min(100, Number(it.ratio) || 0)
              const over = Number(it.ratio) >= 100
              return (
                <div key={it.id ?? it.categoryId}>
                  <div className="flex-between" style={{ marginBottom: 'var(--space-sm)' }}>
                    <Text style={{ color: 'var(--color-text-secondary)', fontSize: 'var(--font-size-sm)' }}>{it.categoryName}</Text>
                    <Text className="money" style={{ color: 'var(--color-text)', fontSize: 'var(--font-size-sm)' }}>
                      {Number(it.spent).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}
                      {' / '}
                      {Number(it.amount).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}
                    </Text>
                  </div>
                  <div className="progress-bar-track--wide">
                    <div className="progress-bar-fill" style={{
                      width: `${pct}%`,
                      background: over ? 'var(--color-danger)' : 'var(--color-primary)',
                    }} />
                  </div>
                </div>
              )
            })}
          </div>
        </div>
      )}

      {monthPicker}

      {/* Stats Cards: 8pt grid compliant gutter [16, 16] on desktop, [8, 8] on mobile */}
      <Row gutter={isMobile ? [8, 8] : [16, 16]} style={{ marginBottom: 'var(--space-base)' }}>
        <Col xs={12} md={6}>
          <StatCard
            icon={ArrowUpOutlined}
            label="本月收入"
            value={Number(monthlyData.totalIncome)}
            color="income"
            compact={isMobile}
          />
        </Col>
        <Col xs={12} md={6}>
          <StatCard
            icon={ArrowDownOutlined}
            label="本月支出"
            value={Number(monthlyData.totalExpense)}
            color="expense"
            compact={isMobile}
          />
        </Col>
        <Col xs={12} md={6}>
          <StatCard
            icon={WalletOutlined}
            label="本月结余"
            value={Number(monthlyData.balance)}
            color="balance"
            balance={Number(monthlyData.balance)}
            compact={isMobile}
          />
        </Col>
        <Col xs={12} md={6}>
          {/* 预算剩余：未设置/仅分类预算时以文字占位（不伪造 ¥0.00），引导去预算管理页 */}
          <StatCard
            icon={PieChartOutlined}
            label="本月预算剩余"
            value={budgetData && Number(budgetData.totalAmount) > 0
              ? Number(budgetData.totalRemaining)
              : (budgetData ? '仅分类限额' : '未设置')}
            color="balance"
            balance={budgetData && Number(budgetData.totalAmount) > 0
              ? Number(budgetData.totalRemaining) : undefined}
            compact={isMobile}
          />
        </Col>
      </Row>

      {/* Charts: height optimized to 224px (28*8pt) to ensure above-the-fold visibility */}
      <Row gutter={isMobile ? [8, 8] : [16, 16]} style={{ marginBottom: 'var(--space-base)' }}>
        <Col xs={24} lg={14}>
          <div className="card-base" style={{ padding: isMobile ? 'var(--space-base)' : 'var(--space-base) var(--space-xl)', height: '100%', boxSizing: 'border-box' }}>
            <SectionTitle title="近 6 个月收支趋势" dotColor="primary" />
            <div style={{ marginTop: 'var(--space-md)' }}>
              <ResponsiveContainer width="100%" height={tokens.chart.height}>
                <LineChart data={trendData} margin={{ top: 8, right: 8, bottom: 0, left: -16 }}>
                  <CartesianGrid strokeDasharray="3 3" stroke="var(--color-border-secondary)" vertical={false} />
                  <XAxis dataKey="label" tick={{ fontSize: tokens.chart.tickFontSize, fill: 'var(--color-text-tertiary)' }} axisLine={false} tickLine={false} />
                  <YAxis
                    tick={{ fontSize: tokens.chart.tickFontSize, fill: 'var(--color-text-tertiary)' }}
                    axisLine={false}
                    tickLine={false}
                    tickFormatter={(v) => (v >= 10000 ? `${(v / 10000).toFixed(1)}万` : v)}
                  />
                  <Tooltip content={<ChartTooltip />} cursor={{ stroke: 'var(--color-border)' }} />
                  <Legend wrapperStyle={{ fontSize: tokens.chart.legendFontSize }} iconType="circle" iconSize={8} />
                  <Line type="monotone" dataKey="收入" stroke="var(--color-success)" strokeWidth={tokens.chart.strokeWidth} dot={{ r: tokens.chart.dotRadius, fill: 'var(--color-success)', strokeWidth: 0 }} activeDot={{ r: tokens.chart.activeDotRadius }} />
                  <Line type="monotone" dataKey="支出" stroke="var(--color-danger)" strokeWidth={tokens.chart.strokeWidth} dot={{ r: tokens.chart.dotRadius, fill: 'var(--color-danger)', strokeWidth: 0 }} activeDot={{ r: tokens.chart.activeDotRadius }} />
                </LineChart>
              </ResponsiveContainer>
            </div>
          </div>
        </Col>
        <Col xs={24} lg={10}>
          <div className="card-base" style={{ padding: isMobile ? 'var(--space-base)' : 'var(--space-base) var(--space-xl)', height: '100%', boxSizing: 'border-box' }}>
            <SectionTitle title="本月支出构成" dotColor="danger" />
            <div style={{ marginTop: 'var(--space-md)' }}>
              {expenseData.length === 0 ? (
                <EmptyState title="暂无支出数据" size="small" />
              ) : (
                <ResponsiveContainer width="100%" height={tokens.chart.height}>
                  <PieChart>
                    <Pie
                      data={expenseData}
                      dataKey="amount"
                      nameKey="categoryName"
                      innerRadius="54%"
                      outerRadius="80%"
                      paddingAngle={2}
                      stroke="none"
                    >
                      {expenseData.map((entry, i) => (
                        <Cell key={entry.categoryId ?? i} fill={chartColors[i % chartColors.length]} />
                      ))}
                    </Pie>
                    <Tooltip content={<ChartTooltip />} />
                    <Legend
                      wrapperStyle={{ fontSize: tokens.chart.legendFontSize }}
                      iconType="circle"
                      iconSize={8}
                      formatter={(value) => <span style={{ color: 'var(--color-text-secondary)' }}>{value}</span>}
                    />
                  </PieChart>
                </ResponsiveContainer>
              )}
            </div>
          </div>
        </Col>
      </Row>

      {/* Category Tables: Clean 8pt paddings and tabular density */}
      <Row gutter={isMobile ? [8, 8] : [16, 16]}>
        <Col xs={24} md={12}>
          <div className="card-base" style={{ padding: isMobile ? 'var(--space-base)' : 'var(--space-base) var(--space-xl)' }}>
            <SectionTitle title="支出分类统计" dotColor="danger" />
            <Table
              dataSource={expenseData}
              columns={categoryColumns('expense')}
              rowKey="categoryId"
              pagination={false}
              size={isMobile ? 'small' : 'middle'}
              scroll={isMobile ? { x: 300 } : undefined}
              style={{ marginTop: 12 }}
              locale={{ emptyText: <EmptyState title="暂无支出数据" size="small" /> }}
            />
          </div>
        </Col>
        <Col xs={24} md={12}>
          <div className="card-base" style={{ padding: isMobile ? 'var(--space-base)' : 'var(--space-base) var(--space-xl)' }}>
            <SectionTitle title="收入分类统计" dotColor="success" />
            <Table
              dataSource={incomeData}
              columns={categoryColumns('income')}
              rowKey="categoryId"
              pagination={false}
              size={isMobile ? 'small' : 'middle'}
              scroll={isMobile ? { x: 300 } : undefined}
              style={{ marginTop: 12 }}
              locale={{ emptyText: <EmptyState title="暂无收入数据" size="small" /> }}
            />
          </div>
        </Col>
      </Row>
    </AnimatedRoute>
  )
}
