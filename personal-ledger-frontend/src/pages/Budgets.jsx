import { useState, useEffect, useMemo, useCallback } from 'react'
import {
  DatePicker, Typography, Button, Modal, Form,
  InputNumber, Select, Input, Popconfirm, App as AntdApp,
} from 'antd'
import {
  PlusOutlined, DeleteOutlined, EditOutlined, WalletOutlined,
  MinusCircleOutlined,
} from '@ant-design/icons'
import dayjs from 'dayjs'
import { getBudget, saveBudget, updateBudget, deleteBudget } from '../api/budget'
import { getCategoryList } from '../api/category'
import {
  PageHeader, EmptyState, ErrorState, SkeletonCard, StatsRowSkeleton,
  AnimatedRoute, SemanticTag,
} from '../components/ui'
import useMediaQuery from '../hooks/useMediaQuery'
import { extractErrorMessage } from '../utils/error'
import { useLedger } from '../context/LedgerContext'

const { MonthPicker } = DatePicker
const { Text } = Typography

/* 预警级别 → 展示映射（口径 = 后端 services/budget.py::calc_progress，
   阈值 80% / 100% 不要在前端另行硬编码改值，只做展示语义） */
const LEVEL_META = {
  0: { color: 'var(--color-success)', tagColor: 'default', label: '正常' },
  1: { color: 'var(--color-warning)', tagColor: 'warning', label: '接近超支' },
  2: { color: 'var(--color-danger)', tagColor: 'error', label: '已超支' },
}

export default function Budgets() {
  const now = dayjs()
  const [month, setMonth] = useState(now)
  const [budgetData, setBudgetData] = useState(undefined)  // undefined=加载中 null=未设置
  const [categories, setCategories] = useState([])
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [editOpen, setEditOpen] = useState(false)
  const [error, setError] = useState(null)
  const [form] = Form.useForm()
  const { message } = AntdApp.useApp()
  const isMobile = useMediaQuery('(max-width: 767px)')
  const { activeLedgerId, activeLedger } = useLedger()
  const canManageBudget = !activeLedger || activeLedger.type === 'personal' || activeLedger.role !== 3

  const fetchData = useCallback(async (date) => {
    setLoading(true)
    setError(null)
    setBudgetData(undefined)
    try {
      const res = await getBudget({ year: date.year(), month: date.month() + 1, ledgerId: activeLedgerId || undefined })
      if (res.code === 200) setBudgetData(res.data)
    } catch (e) {
      setError(extractErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }, [activeLedgerId])

  useEffect(() => { fetchData(month) }, [month, fetchData, activeLedgerId])

  useEffect(() => {
    getCategoryList({ ledgerId: activeLedgerId || undefined }).then((res) => {
      if (res.code === 200) setCategories(res.data)
    })
  }, [activeLedgerId])

  /* 编辑弹窗分类下拉：全部支出分类（禁用的保留显示「已停用」但不可新选），
     预算行可能引用已禁用分类，过滤掉会导致既有值显示不出来 */
  const expenseCategoryOptions = useMemo(() => categories
    .filter((c) => c.type === 0)
    .map((c) => ({
      value: c.id,
      label: c.status === 1 ? c.name : `${c.name}（已停用）`,
      disabled: c.status !== 1,
    })), [categories])

  const openEdit = () => {
    setEditOpen(true)
    if (budgetData) {
      form.setFieldsValue({
        totalAmount: budgetData.totalAmount > 0 ? Number(budgetData.totalAmount) : undefined,
        items: budgetData.items.map((it) => ({
          categoryId: it.categoryId,
          amount: Number(it.amount),
        })),
      })
    } else {
      form.setFieldsValue({ totalAmount: undefined, items: [] })
    }
  }

  const handleSave = async () => {
    try {
      const values = await form.validateFields()
      const items = (values.items || []).map((it) => ({
        categoryId: it.categoryId,
        amount: it.amount,
      }))
      const dup = items.map((it) => it.categoryId)
      if (new Set(dup).size !== dup.length) {
        message.error('分类限额中存在重复分类')
        return
      }
      const totalAmount = values.totalAmount ?? 0
      if (totalAmount === 0 && items.length === 0) {
        message.error('总预算与分类限额至少设置一项')
        return
      }
      setSaving(true)
      const res = budgetData
        ? await updateBudget(budgetData.id, { totalAmount, items })
        : await saveBudget({ year: month.year(), month: month.month() + 1, totalAmount, items, ledgerId: activeLedgerId || undefined })
      if (res.code === 200) {
        message.success(budgetData ? '预算已更新' : '预算已保存')
        setEditOpen(false)
        form.resetFields()
        fetchData(month)
      } else {
        message.error(res.message)
      }
    } catch (e) {
      if (e?.errorFields) return        // 表单校验失败，弹窗保持
      message.error(extractErrorMessage(e))
    } finally {
      setSaving(false)
    }
  }

  const handleDelete = async () => {
    try {
      const res = await deleteBudget(budgetData.id)
      if (res.code === 200) {
        message.success('预算已删除')
        fetchData(month)
      } else {
        message.error(res.message)
      }
    } catch (e) {
      message.error(extractErrorMessage(e))
    }
  }

  const hasTotal = budgetData && Number(budgetData.totalAmount) > 0
  const totalLevelMeta = hasTotal
    ? (LEVEL_META[budgetData.totalLevel] || LEVEL_META[0])
    : null

  const monthPicker = (
    <MonthPicker
      value={month}
      onChange={(d) => setMonth(d || now)}
      allowClear={false}
      style={{ width: isMobile ? '100%' : 160 }}
      size={isMobile ? 'middle' : 'large'}
    />
  )

  const headerActions = (
    <div style={{ display: 'flex', gap: 'var(--space-sm)', flexWrap: 'wrap' }}>
      {monthPicker}
      {budgetData && canManageBudget && (
        <>
          <Button icon={<EditOutlined />} onClick={openEdit} size={isMobile ? 'middle' : 'large'}>
            编辑
          </Button>
          <Popconfirm
            title="删除预算"
            description={`确定删除 ${month.format('YYYY年M月')} 的预算吗？`}
            okText="删除" cancelText="取消"
            okButtonProps={{ danger: true }}
            onConfirm={handleDelete}
          >
            <Button danger icon={<DeleteOutlined />} size={isMobile ? 'middle' : 'large'}>
              删除
            </Button>
          </Popconfirm>
        </>
      )}
    </div>
  )

  /* ── 加载 / 错误态 ── */
  if (loading) {
    return (
      <AnimatedRoute>
        <PageHeader title="预算管理" action={monthPicker} />
        <StatsRow />
        <SkeletonCard type="table" rows={6} />
      </AnimatedRoute>
    )
  }

  if (error) {
    return (
      <AnimatedRoute>
        <PageHeader title="预算管理" action={monthPicker} />
        <ErrorState description={error} onRetry={() => fetchData(month)} />
      </AnimatedRoute>
    )
  }

  /* ── 未设置预算：引导态 ── */
  if (!budgetData) {
    return (
      <AnimatedRoute>
        <PageHeader title="预算管理" action={monthPicker} />
        <div className="card-base" style={{ padding: 'var(--space-xl)' }}>
          <EmptyState
            title={`${month.format('YYYY年M月')}尚未设置预算`}
            description="设置月度总预算与各分类限额，系统会实时跟踪执行进度，接近超支时自动提醒。"
            action={(
              <Button type="primary" icon={<PlusOutlined />} onClick={openEdit} size="large">
                设置本月预算
              </Button>
            )}
          />
        </div>
        <EditModal
          open={editOpen} onClose={() => setEditOpen(false)} form={form}
          onSave={handleSave} saving={saving} options={expenseCategoryOptions}
          hasBudget={false} month={month}
        />
      </AnimatedRoute>
    )
  }

  /* ── 预算视图 ── */
  const hasItems = budgetData.items?.length > 0

  return (
    <AnimatedRoute>
      <PageHeader title="预算管理" subtitle="查看和管理您的分类预算进度" action={headerActions} />

      {/* 总预算概览卡（原型口径：图标圆 + 大数字 + 进度条 + 百分比标签） */}
      <div className="card-base" style={{
        padding: isMobile ? 'var(--space-base)' : 'var(--space-base) var(--space-xl)',
        marginBottom: 'var(--space-base)',
      }}>
        <div className="flex items-center gap-base" style={{ marginBottom: 'var(--space-lg)' }}>
          <span style={{
            width: 48,
            height: 48,
            borderRadius: 'var(--radius-full)',
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            background: 'var(--color-primary-bg)',
            color: 'var(--color-primary)',
            flexShrink: 0,
          }}>
            <WalletOutlined style={{ fontSize: 20 }} />
          </span>
          <div>
            <h3 style={{
              fontSize: 'var(--font-size-lg)',
              fontWeight: 'var(--font-weight-semibold)',
              color: 'var(--color-text)',
              margin: 0,
            }}>
              总预算概览
            </h3>
            <Text style={{ color: 'var(--color-text-secondary)', fontSize: 'var(--font-size-sm)' }}>
              {hasTotal ? `${month.format('YYYY年M月')}总体支出情况` : '本月仅设分类预算'}
            </Text>
          </div>
        </div>

        {hasTotal ? (
          <>
            <div className="flex-between" style={{ marginBottom: 'var(--space-sm)', flexWrap: 'wrap', gap: 'var(--space-sm)' }}>
              <div>
                <Text className="money" style={{
                  fontSize: 'var(--font-size-3xl)',
                  fontWeight: 'var(--font-weight-bold)',
                  color: 'var(--color-text)',
                }}>
                  {Number(budgetData.totalSpent).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}
                </Text>
                <Text className="money" style={{ color: 'var(--color-text-secondary)', marginLeft: 'var(--space-sm)' }}>
                  {' / '}
                  {Number(budgetData.totalAmount).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}
                </Text>
              </div>
              <Text strong style={{ color: totalLevelMeta.color, fontSize: 'var(--font-size-md)' }}>
                {Number(budgetData.totalRemaining) >= 0
                  ? `剩余 ¥ ${Number(budgetData.totalRemaining).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}`
                  : `已超支 ¥ ${Math.abs(Number(budgetData.totalRemaining)).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}`}
              </Text>
            </div>
            <div className="flex items-center gap-sm">
              <div className="progress-bar-track--wide" style={{ flex: 1 }}>
                <div className="progress-bar-fill" style={{
                  width: `${Math.min(100, budgetData.totalRatio)}%`,
                  background: totalLevelMeta.color,
                }} />
              </div>
              <span style={{
                fontSize: 'var(--font-size-xs)',
                background: 'var(--color-bg-subtle)',
                borderRadius: 'var(--radius-sm)',
                padding: '1px var(--space-xs)',
                color: 'var(--color-text-secondary)',
              }}>
                {budgetData.totalRatio}%
              </span>
            </div>
          </>
        ) : (
          <Text type="secondary" style={{ display: 'block' }}>
            本月为「仅分类预算」：未设月度总额，各项执行进度见下方分类明细，总额级预警不参与。
          </Text>
        )}
      </div>

      {/* 分类预算卡网格（原型口径：超支红环） */}
      {hasItems ? (
        <div className="cat-grid">
          {budgetData.items.map((it) => {
            const meta = LEVEL_META[it.level] || LEVEL_META[0]
            const over = Number(it.ratio) >= 100
            return (
              <div
                key={it.id ?? it.categoryId}
                className={over ? 'budget-card--over' : undefined}
                style={{ padding: 'var(--space-lg)' }}
              >
                <div className="flex-between" style={{ marginBottom: 'var(--space-md)' }}>
                  <span style={{
                    fontSize: 'var(--font-size-base)',
                    fontWeight: 'var(--font-weight-semibold)',
                    color: 'var(--color-text)',
                  }}>
                    {it.categoryName}
                  </span>
                  <Text className="money" style={{ color: 'var(--color-text-secondary)', fontSize: 'var(--font-size-sm)' }}>
                    ¥{Number(it.amount).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}
                  </Text>
                </div>
                <div className="flex-between" style={{ marginBottom: 'var(--space-sm)' }}>
                  <Text style={{ color: 'var(--color-text-secondary)', fontSize: 'var(--font-size-sm)' }}>
                    已用 ¥{Number(it.spent).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}
                  </Text>
                  <Text strong className="money" style={{
                    color: over ? 'var(--color-danger)' : 'var(--color-text)',
                    fontSize: 'var(--font-size-sm)',
                  }}>
                    {over
                      ? `超支 ¥${(Number(it.spent) - Number(it.amount)).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}`
                      : `剩余 ¥${(Number(it.amount) - Number(it.spent)).toLocaleString('zh-CN', { minimumFractionDigits: 2 })}`}
                  </Text>
                </div>
                <div className="flex items-center gap-sm">
                  <div className="progress-bar-track--wide" style={{ flex: 1 }}>
                    <div className="progress-bar-fill" style={{
                      width: `${Math.min(100, Number(it.ratio))}%`,
                      background: meta.color,
                    }} />
                  </div>
                  <span style={{
                    fontSize: 'var(--font-size-xs)',
                    background: 'var(--color-bg-subtle)',
                    borderRadius: 'var(--radius-sm)',
                    padding: '1px var(--space-xs)',
                    color: 'var(--color-text-secondary)',
                  }}>
                    {it.ratio}%
                  </span>
                </div>
                <SemanticTag variant={it.level === 2 ? 'danger' : it.level === 1 ? 'warning' : 'success'} style={{ marginTop: 'var(--space-sm)' }}>
                  {meta.label}
                </SemanticTag>
              </div>
            )
          })}
        </div>
      ) : (
        <div className="card-base" style={{ padding: 'var(--space-xl)' }}>
          <EmptyState
            title="未设置分类限额"
            description="仅设了月度总额，可在编辑中添加分类限额"
            size="small"
          />
        </div>
      )}

      <EditModal
        open={editOpen} onClose={() => setEditOpen(false)} form={form}
        onSave={handleSave} saving={saving} options={expenseCategoryOptions}
        hasBudget={!!budgetData} month={month}
      />
    </AnimatedRoute>
  )
}

function StatsRow() {
  return <div style={{ marginBottom: 'var(--space-base)' }}><StatsRowSkeleton count={3} /></div>
}

function EditModal({ open, onClose, form, onSave, saving, options, hasBudget, month }) {
  return (
    <Modal
      title={hasBudget ? `编辑 ${month.format('YYYY年M月')} 预算` : `设置 ${month.format('YYYY年M月')} 预算`}
      open={open}
      onOk={onSave}
      onCancel={onClose}
      confirmLoading={saving}
      okText="保存"
      cancelText="取消"
      width={560}
      destroyOnHidden
      styles={{ body: { paddingTop: 'var(--space-sm)' } }}
    >
      <Form form={form} layout="vertical">
        <Form.Item
          name="totalAmount"
          label="月度总预算"
          extra="为 0 或留空表示仅按分类设限额，不参与总额级预警"
        >
          <InputNumber min={0} max={99999999.99} precision={2} placeholder="0.00"
                       style={{ width: '100%' }} prefix="¥" size="large" />
        </Form.Item>

        <div style={{
          fontSize: 'var(--font-size-sm)', color: 'var(--color-text-secondary)',
          marginBottom: 'var(--space-xs)', fontWeight: 'var(--font-weight-semibold)',
        }}>
          分类限额（可留空）
        </div>
        <Form.List name="items">
          {(fields, { add, remove }) => (
            <>
              {fields.map((field) => (
                <div key={field.key} style={{ display: 'flex', gap: 'var(--space-sm)', alignItems: 'flex-start' }}>
                  <Form.Item
                    name={[field.name, 'categoryId']}
                    rules={[{ required: true, message: '选择分类' }]}
                    style={{ flex: 1, marginBottom: 'var(--space-sm)' }}
                  >
                    <Select
                      placeholder="选择支出分类"
                      options={options}
                      showSearch
                      optionFilterProp="label"
                    />
                  </Form.Item>
                  <Form.Item
                    name={[field.name, 'amount']}
                    rules={[{ required: true, message: '填写限额' }]}
                    style={{ width: 140, marginBottom: 'var(--space-sm)' }}
                  >
                    <InputNumber min={0} max={99999999.99} precision={2}
                                 placeholder="限额" prefix="¥" style={{ width: '100%' }} />
                  </Form.Item>
                  <Button
                    type="text" danger icon={<MinusCircleOutlined />}
                    onClick={() => remove(field.name)}
                    aria-label="删除该行"
                    style={{ marginTop: 4 }}
                  />
                </div>
              ))}
              <Button
                type="dashed" block icon={<PlusOutlined />}
                onClick={() => add()}
                disabled={fields.length >= 50}
              >
                添加分类限额
              </Button>
            </>
          )}
        </Form.List>
      </Form>
    </Modal>
  )
}
