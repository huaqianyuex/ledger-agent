import { useEffect, useState } from 'react'
import { Table, Button, Card, Input, InputNumber, Select, Space, Popconfirm, Typography, Tooltip, App as AntdApp } from 'antd'
import { SearchOutlined, ReloadOutlined, ThunderboltOutlined } from '@ant-design/icons'
import { getAdminProfiles, regenerateAdminProfile } from '../../api/admin'
import { PageHeader, EmptyState, ErrorState, SkeletonCard, AnimatedRoute, ListToolbar, SemanticTag } from '../../components/ui'
import { formatDateTime } from '../../utils/format'
import { extractErrorMessage } from '../../utils/error'

const { Text } = Typography

/* 与后端口径一致（routers/admin.py / services/profile.py）：
   status 0=生成中 1=生效 2=失败 3=归档；generatedBy 0=定时任务 1=用户手动 2=管理员；
   riskLevel 由规则引擎产出，取值 低/一般/高 */
const STATUS_MAP = {
  0: { label: '生成中', variant: 'info' },
  1: { label: '生效', variant: 'success' },
  2: { label: '失败', variant: 'danger' },
  3: { label: '归档', variant: 'neutral' },
}
const GENERATED_BY_MAP = { 0: '定时任务', 1: '用户手动', 2: '管理员' }
const RISK_MAP = { 低: 'success', 一般: 'info', 高: 'danger' }

export default function AdminProfiles() {
  const [data, setData] = useState({ records: [], total: 0, page: 1, size: 20 })
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  const [query, setQuery] = useState({ page: 1, size: 20, userId: null, status: null })
  const [userIdDraft, setUserIdDraft] = useState(null)
  const [statusDraft, setStatusDraft] = useState(null)
  const [regeneratingId, setRegeneratingId] = useState(null)
  const { message } = AntdApp.useApp()

  const fetchData = async (q = query) => {
    setLoading(true)
    setError(null)
    try {
      const res = await getAdminProfiles({
        page: q.page, size: q.size,
        userId: q.userId ?? undefined,
        status: q.status ?? undefined,
      })
      if (res.code === 200) setData(res.data)
      else setError(res.message || '画像列表加载失败')
    } catch (e) {
      setError(extractErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { fetchData() }, [])

  const handleSearch = () => {
    const q = { ...query, page: 1, userId: userIdDraft, status: statusDraft }
    setQuery(q)
    fetchData(q)
  }

  const handleReset = () => {
    setUserIdDraft(null)
    setStatusDraft(null)
    const q = { ...query, page: 1, userId: null, status: null }
    setQuery(q)
    fetchData(q)
  }

  const handlePageChange = (page, size) => {
    const q = { ...query, page, size }
    setQuery(q)
    fetchData(q)
  }

  const handleRegenerate = async (record) => {
    setRegeneratingId(record.userId)
    try {
      const res = await regenerateAdminProfile(record.userId)
      if (res.code === 200) {
        message.success(`用户 ${record.userId} 画像重建完成`)
        fetchData()
      } else {
        message.error(res.message)
      }
    } catch (e) {
      // 资格不足/生成中/生成失败 → 后端 400 + detail 中文原因
      message.error(extractErrorMessage(e))
    } finally {
      setRegeneratingId(null)
    }
  }

  const columns = [
    { title: '用户ID', dataIndex: 'userId', key: 'userId', width: 90 },
    { title: '称号', dataIndex: 'title', key: 'title', ellipsis: true, render: (text) => <Text strong>{text || '-'}</Text> },
    {
      title: '风险等级',
      dataIndex: 'riskLevel',
      key: 'riskLevel',
      width: 100,
      render: (text) => text
        ? <SemanticTag variant={RISK_MAP[text] || 'neutral'}>{text}</SemanticTag>
        : <Text type="secondary">-</Text>,
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 90,
      render: (v) => {
        const meta = STATUS_MAP[v] || { label: `未知(${v})`, variant: 'neutral' }
        return <SemanticTag variant={meta.variant}>{meta.label}</SemanticTag>
      },
    },
    {
      title: '生成方',
      dataIndex: 'generatedBy',
      key: 'generatedBy',
      width: 100,
      responsive: ['md'],
      render: (v) => GENERATED_BY_MAP[v] ?? `未知(${v})`,
    },
    { title: '版本', dataIndex: 'version', key: 'version', width: 70, responsive: ['lg'] },
    { title: '重试', dataIndex: 'retryCount', key: 'retryCount', width: 70, responsive: ['lg'] },
    {
      title: '最近失败原因',
      dataIndex: 'lastError',
      key: 'lastError',
      ellipsis: { showTitle: false },
      responsive: ['md'],
      render: (text) => text
        ? <Tooltip title={text}><Text type="danger" style={{ fontSize: 'var(--font-size-sm)' }}>{text}</Text></Tooltip>
        : <Text type="secondary">-</Text>,
    },
    {
      title: '统计期止',
      dataIndex: 'periodEnd',
      key: 'periodEnd',
      width: 110,
      responsive: ['lg'],
      render: (text) => (text ? text.slice(0, 10) : '-'),
    },
    {
      title: '更新时间',
      dataIndex: 'updatedAt',
      key: 'updatedAt',
      width: 150,
      responsive: ['lg'],
      render: (text) => <Text style={{ color: 'var(--color-text-secondary)' }}>{formatDateTime(text)}</Text>,
    },
    {
      title: '操作',
      key: 'action',
      width: 120,
      fixed: 'right',
      render: (_, record) => (
        <Popconfirm
          title="确认强制重建"
          description="将先归档失败记录，再按正常流程重新生成画像"
          onConfirm={() => handleRegenerate(record)}
          okText="重建"
          cancelText="取消"
        >
          <Button
            type="link"
            icon={<ThunderboltOutlined />}
            className="table-action"
            loading={regeneratingId === record.userId}
          >
            重建
          </Button>
        </Popconfirm>
      ),
    },
  ]

  const renderContent = () => {
    if (loading) return <SkeletonCard type="table" rows={6} />
    if (error) return <ErrorState description={error} onRetry={() => fetchData()} />
    if (data.records.length === 0) {
      return <EmptyState title="暂无画像数据" description="用户记账满 7 天后由系统定时生成画像，或由用户手动刷新" />
    }
    return (
      <Table
        dataSource={data.records}
        columns={columns}
        /* 同一用户可能同时存在生效与归档多行（后端按 id 倒序返回），复合键防撞 */
        rowKey={(r) => `${r.userId}-${r.version}-${r.updatedAt || ''}`}
        size="middle"
        pagination={{
          // 受控值取本地 query，不取响应体（同 Records 的 NaN 防护口径）
          current: query.page,
          pageSize: query.size,
          total: data.total,
          showSizeChanger: true,
          showTotal: (t) => `共 ${t} 条`,
          onChange: handlePageChange,
        }}
        scroll={{ x: 1000 }}
      />
    )
  }

  return (
    <AnimatedRoute>
      <PageHeader title="档案" />
      <Card variant="borderless" className="card-base">
        <ListToolbar>
          <Space wrap>
            <InputNumber
              placeholder="用户 ID"
              value={userIdDraft}
              onChange={setUserIdDraft}
              min={1}
              style={{ width: 130 }}
              onPressEnter={handleSearch}
            />
            <Select
              placeholder="画像状态"
              value={statusDraft}
              onChange={setStatusDraft}
              allowClear
              style={{ width: 120 }}
              options={Object.entries(STATUS_MAP).map(([v, m]) => ({ value: Number(v), label: m.label }))}
            />
            <Button type="primary" icon={<SearchOutlined />} onClick={handleSearch}>搜索</Button>
            <Button icon={<ReloadOutlined />} onClick={handleReset}>重置</Button>
          </Space>
        </ListToolbar>

        {renderContent()}
      </Card>
    </AnimatedRoute>
  )
}
