import { useState, useEffect, useMemo } from 'react'
import { Card, Button, Modal, Form, Input, Select, Typography, App as AntdApp, Dropdown } from 'antd'
import { PlusOutlined, EditOutlined, DeleteOutlined, MoreOutlined } from '@ant-design/icons'
import {
  ShoppingCartOutlined, CoffeeOutlined, CarOutlined, SkinOutlined,
  HomeOutlined, GiftOutlined, BankOutlined, RocketOutlined,
  WalletOutlined, ReadOutlined, ToolOutlined,
} from '@ant-design/icons'
import { getCategoryList, addCategory, updateCategory, deleteCategory } from '../api/category'
import { PageHeader, EmptyState, ErrorState, SkeletonCard, AnimatedRoute, SemanticTag } from '../components/ui'
import { extractErrorMessage } from '../utils/error'
import useMediaQuery from '../hooks/useMediaQuery'
import { useLedger } from '../context/LedgerContext'
import { useAuth } from '../context/AuthContext'

const { Text } = Typography

/* 分类 → 图标映射（原型 categories 用 lucide 图标卡；此处用 antd 图标近似） */
const CATEGORY_ICONS = {
  餐饮: CoffeeOutlined, 美食: CoffeeOutlined, 交通: CarOutlined, 出行: CarOutlined,
  服饰: SkinOutlined, 装扮: SkinOutlined, 购物: ShoppingCartOutlined, 日用: ShoppingCartOutlined,
  家居: HomeOutlined, 住房: HomeOutlined, 居住: HomeOutlined, 物业: HomeOutlined,
  娱乐: GiftOutlined, 休闲: GiftOutlined, 社交: GiftOutlined,
  工资: BankOutlined, 薪水: BankOutlined, 投资: RocketOutlined, 理财: RocketOutlined,
  兼职: ToolOutlined, 副业: ToolOutlined, 收入: WalletOutlined,
}

function pickIcon(name) {
  if (!name) return ShoppingCartOutlined
  for (const [key, icon] of Object.entries(CATEGORY_ICONS)) {
    if (name.includes(key)) return icon
  }
  return ShoppingCartOutlined
}

export default function Categories() {
  const [list, setList] = useState([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  const [modalOpen, setModalOpen] = useState(false)
  const [editing, setEditing] = useState(null)
  const [activeTab, setActiveTab] = useState('0')
  const [form] = Form.useForm()
  const { message } = AntdApp.useApp()
  const isMobile = useMediaQuery('(max-width: 767px)')
  const { activeLedgerId, activeLedger } = useLedger()
  const { user } = useAuth()

  const fetchList = async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await getCategoryList({ ledgerId: activeLedgerId || undefined })
      if (res.code === 200) {
        setList(res.data)
      } else {
        setError(res.message || '分类加载失败')
      }
    } catch (e) {
      setError(extractErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { fetchList() }, [activeLedgerId])

  const handleAdd = () => {
    setEditing(null)
    form.resetFields()
    form.setFieldsValue({ type: activeTab === '0' ? 0 : 1 })
    setModalOpen(true)
  }

  const handleEdit = (record) => {
    setEditing(record)
    form.setFieldsValue({ name: record.name, type: record.type })
    setModalOpen(true)
  }

  const handleDelete = async (id) => {
    const res = await deleteCategory(id)
    if (res.code === 200) {
      message.success('删除成功')
      fetchList()
    } else {
      message.error(res.message)
    }
  }

  const handleOk = async () => {
    const values = await form.validateFields()
    let res
    if (editing) {
      res = await updateCategory(editing.id, values)
    } else {
      res = await addCategory({ ...values, ledgerId: activeLedgerId || undefined })
    }
    if (res.code === 200) {
      message.success(editing ? '修改成功' : '新增成功')
      setModalOpen(false)
      fetchList()
    } else {
      message.error(res.message)
    }
  }

  const currentCategories = useMemo(
    () => list.filter(c => String(c.type) === activeTab),
    [list, activeTab],
  )

  const renderContent = () => {
    if (loading) return <SkeletonCard type="table" rows={5} />
    if (error) return <ErrorState description={error} onRetry={fetchList} />
    if (currentCategories.length === 0) {
      return <EmptyState title="暂无分类" description="点击右上角「新增分类」开始添加" />
    }
    return (
      <div className="cat-grid">
        {currentCategories.map((c) => {
          const Icon = pickIcon(c.name)
          const disabled = c.status !== 1
          // 系统预设（userId/ledgerId 皆空）只读；家庭账本分类仅管理员/Owner 可改
          const canEdit = (c.userId != null && c.userId === user?.id)
            || (c.ledgerId != null && [1, 2].includes(activeLedger?.role))
          return (
            <div
              key={c.id}
              className="cat-grid__item"
              style={disabled ? { opacity: 0.55 } : undefined}
              role="button"
              tabIndex={0}
              onKeyDown={(e) => { if (e.key === 'Enter') handleEdit(c) }}
              onClick={() => handleEdit(c)}
            >
              <Dropdown
                menu={{
                  items: [
                    ...(canEdit ? [{ key: 'edit', label: '编辑' }] : []),
                    ...(canEdit ? [{ key: 'delete', label: '删除', danger: true }] : []),
                  ],
                  onClick: ({ key }) => {
                    if (key === 'edit') handleEdit(c)
                    if (key === 'delete') handleDelete(c.id)
                  },
                }}
                trigger={['click']}
              >
                <button
                  type="button"
                  className="cat-grid__more"
                  onClick={(e) => e.stopPropagation()}
                  aria-label="更多操作"
                >
                  <MoreOutlined />
                </button>
              </Dropdown>
              <div
                className="cat-grid__icon"
                style={{ background: 'var(--color-primary-bg)', color: 'var(--color-primary)' }}
              >
                <Icon style={{ fontSize: 20 }} />
              </div>
              <span className="cat-grid__name">{c.name}</span>
              {disabled && (
                <SemanticTag variant="neutral" style={{ marginTop: 'var(--space-xs)' }}>已停用</SemanticTag>
              )}
            </div>
          )
        })}
        {/* 虚线「添加分类」占位卡（原型口径） */}
        <div
          className="cat-grid__add"
          role="button"
          tabIndex={0}
          onClick={handleAdd}
          onKeyDown={(e) => { if (e.key === 'Enter') handleAdd() }}
        >
          <div className="cat-grid__icon cat-grid__icon--add">
            <PlusOutlined style={{ fontSize: 20 }} />
          </div>
          <span>添加分类</span>
        </div>
      </div>
    )
  }

  return (
    <AnimatedRoute>
      <PageHeader
        title="分类管理"
        action={
          <Button type="primary" icon={<PlusOutlined />} onClick={handleAdd} size={isMobile ? 'middle' : 'large'}>
            新增分类
          </Button>
        }
      />
      <Card variant="borderless" className="card-base" styles={{ body: { padding: 'var(--space-lg)' } }}>
        {/* 支出/收入 tab 胶囊（原型口径） */}
        <div style={{
          display: 'inline-flex',
          alignItems: 'center',
          gap: 'var(--space-xs)',
          padding: 'var(--space-xs)',
          borderRadius: 'var(--radius-md)',
          background: 'var(--color-bg-subtle)',
          marginBottom: 'var(--space-lg)',
        }}>
          {[
            { key: '0', label: '支出分类' },
            { key: '1', label: '收入分类' },
          ].map((tab) => (
            <button
              key={tab.key}
              type="button"
              onClick={() => setActiveTab(tab.key)}
              style={{
                padding: '6px var(--space-md)',
                borderRadius: 'var(--radius-sm)',
                border: 'none',
                cursor: 'pointer',
                fontSize: 'var(--font-size-sm)',
                fontWeight: 'var(--font-weight-medium)',
                background: activeTab === tab.key ? 'var(--color-surface)' : 'transparent',
                color: activeTab === tab.key ? 'var(--color-text)' : 'var(--color-text-secondary)',
                boxShadow: activeTab === tab.key ? 'var(--shadow-sm)' : 'none',
                transition: 'all var(--transition-fast)',
              }}
            >
              {tab.label}
            </button>
          ))}
        </div>
        {renderContent()}
      </Card>

      <Modal
        title={
          <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-sm)' }}>
            <span className="color-dot color-dot--primary" />
            <Text strong>{editing ? '编辑分类' : '新增分类'}</Text>
          </div>
        }
        open={modalOpen}
        onOk={handleOk}
        onCancel={() => setModalOpen(false)}
        destroyOnHidden
      >
        <Form form={form} layout="vertical" style={{ marginTop: 'var(--space-xl)' }}>
          <Form.Item name="name" label="分类名称" rules={[{ required: true, message: '分类名称不能为空' }]}>
            <Input placeholder="请输入分类名称" />
          </Form.Item>
          <Form.Item name="type" label="分类类型" rules={[{ required: true, message: '请选择类型' }]}>
            <Select placeholder="请选择类型">
              <Select.Option value={0}>支出</Select.Option>
              <Select.Option value={1}>收入</Select.Option>
            </Select>
          </Form.Item>
        </Form>
      </Modal>
    </AnimatedRoute>
  )
}
