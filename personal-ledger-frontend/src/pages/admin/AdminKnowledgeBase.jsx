import { useEffect, useState } from 'react'
import {
  Table, Button, Card, Modal, Form, Input, InputNumber, Select, DatePicker,
  Space, Popconfirm, Typography, Drawer, Descriptions, App as AntdApp,
} from 'antd'
import {
  PlusOutlined, EditOutlined, DeleteOutlined, SyncOutlined, SearchOutlined,
  ReloadOutlined, EyeOutlined, ExperimentOutlined,
} from '@ant-design/icons'
import dayjs from 'dayjs'
import {
  listKbEntries, getKbEntryDetail, createKbEntry, updateKbEntry,
  deleteKbEntry, reindexKbEntry, getKbStats, kbSearchTest,
} from '../../api/kb'
import { PageHeader, EmptyState, ErrorState, SkeletonCard, AnimatedRoute, ListToolbar, SemanticTag } from '../../components/ui'
import { formatDateTime } from '../../utils/format'
import { extractErrorMessage } from '../../utils/error'

const { TextArea } = Input
const { Text, Paragraph } = Typography

/* 与后端 models/kb.py 的注释口径一致：
   index_status 0=待索引 1=已索引 2=失败；status 1=生效 0=已下线（软下线） */
const INDEX_STATUS_MAP = {
  0: { label: '待索引', variant: 'info' },
  1: { label: '已索引', variant: 'success' },
  2: { label: '索引失败', variant: 'danger' },
}
const SEARCH_MODE_MAP = {
  vector: { label: '向量检索', variant: 'primary' },
  keyword: { label: '关键词降级', variant: 'warning' },
  empty: { label: '无命中', variant: 'neutral' },
}

function IndexStatusTag({ value, indexError }) {
  const meta = INDEX_STATUS_MAP[value] || { label: `未知(${value})`, variant: 'neutral' }
  const tag = <SemanticTag variant={meta.variant}>{meta.label}</SemanticTag>
  return value === 2 && indexError ? (
    <span title={indexError}>{tag}</span>
  ) : tag
}

/* 运维健康条：向量后端/索引队列一览（GET /admin/kb/stats，失败不影响列表） */
function StatsBar({ stats, onRefresh, loading }) {
  if (!stats) return null
  const tasks = stats.tasks || {}
  const items = [
    { label: '向量后端', node: (
      <Space size={4}>
        <Text code>{stats.backend}</Text>
        <SemanticTag variant={stats.ok ? 'success' : 'danger'}>{stats.ok ? '健康' : '不可用'}</SemanticTag>
      </Space>
    ) },
    { label: '向量数', node: <Text strong>{stats.vectorCount ?? 0}</Text> },
    { label: '知识条目', node: <Text strong>{stats.entries ?? 0}</Text> },
    { label: '生效切片', node: <Text strong>{stats.activeChunks ?? 0}</Text> },
    { label: '待索引任务', node: <Text strong>{tasks.pending ?? 0}</Text> },
    { label: '失败任务', node: (
      <Text strong type={(tasks.failed ?? 0) > 0 ? 'danger' : undefined}>{tasks.failed ?? 0}</Text>
    ) },
  ]
  return (
    <div style={{
      display: 'flex', flexWrap: 'wrap', gap: '8px 24px', marginBottom: 12,
      padding: '8px 12px', borderRadius: 8, background: 'var(--color-bg-subtle)',
      alignItems: 'center',
    }}>
      {items.map((it) => (
        <Space key={it.label} size={6}>
          <Text type="secondary" style={{ fontSize: 'var(--font-size-sm)' }}>{it.label}</Text>
          {it.node}
        </Space>
      ))}
      <Button type="text" size="small" icon={<ReloadOutlined />} loading={loading} onClick={onRefresh}>
        刷新
      </Button>
    </div>
  )
}

export default function AdminKnowledgeBase() {
  const [data, setData] = useState({ records: [], total: 0, page: 1, size: 20 })
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  const [query, setQuery] = useState({ page: 1, size: 20, keyword: '', category: '', indexStatus: null })
  // 筛选草稿：点「搜索」才生效（与 AdminUsers 交互一致）
  const [keywordDraft, setKeywordDraft] = useState('')
  const [categoryDraft, setCategoryDraft] = useState('')
  const [indexStatusDraft, setIndexStatusDraft] = useState(null)

  const [stats, setStats] = useState(null)
  const [statsLoading, setStatsLoading] = useState(false)

  const [modalOpen, setModalOpen] = useState(false)
  const [editing, setEditing] = useState(null) // null=新增，否则为待编辑行
  const [submitting, setSubmitting] = useState(false)
  const [form] = Form.useForm()

  const [detailOpen, setDetailOpen] = useState(false)
  const [detail, setDetail] = useState(null) // { entry, chunks }
  const [detailLoading, setDetailLoading] = useState(false)

  const [testOpen, setTestOpen] = useState(false)
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState(null)
  const [testForm] = Form.useForm()
  const { message } = AntdApp.useApp()

  const fetchData = async (q = query) => {
    setLoading(true)
    setError(null)
    try {
      const res = await listKbEntries({
        page: q.page, size: q.size,
        keyword: q.keyword || undefined,
        category: q.category || undefined,
        indexStatus: q.indexStatus ?? undefined,
      })
      if (res.code === 200) setData(res.data)
      else setError(res.message || '知识条目加载失败')
    } catch (e) {
      setError(extractErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }

  const fetchStats = async () => {
    setStatsLoading(true)
    try {
      const res = await getKbStats()
      if (res.code === 200) setStats(res.data)
    } catch {
      // 健康条是辅助信息，失败静默（列表仍可用）
    } finally {
      setStatsLoading(false)
    }
  }

  useEffect(() => {
    fetchData()
    fetchStats()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const handleSearch = () => {
    const q = { ...query, page: 1, keyword: keywordDraft.trim(), category: categoryDraft.trim(), indexStatus: indexStatusDraft }
    setQuery(q)
    fetchData(q)
  }

  const handleReset = () => {
    setKeywordDraft('')
    setCategoryDraft('')
    setIndexStatusDraft(null)
    const q = { ...query, page: 1, keyword: '', category: '', indexStatus: null }
    setQuery(q)
    fetchData(q)
  }

  const handlePageChange = (page, size) => {
    const q = { ...query, page, size }
    setQuery(q)
    fetchData(q)
  }

  // —— 新增 / 编辑 ——
  const openCreate = () => {
    setEditing(null)
    form.resetFields()
    setModalOpen(true)
  }

  const openEdit = (record) => {
    setEditing(record)
    form.setFieldsValue({
      title: record.title,
      category: record.category,
      tags: record.tags || undefined,
      content: record.content,
      sourceRef: record.sourceRef || undefined,
      effectiveDate: record.effectiveDate ? dayjs(record.effectiveDate) : undefined,
      expireDate: record.expireDate ? dayjs(record.expireDate) : undefined,
    })
    setModalOpen(true)
  }

  const handleSubmit = async () => {
    let values
    try {
      values = await form.validateFields()
    } catch {
      return // 校验失败由 antd 内联提示
    }
    setSubmitting(true)
    try {
      const payload = {
        title: values.title,
        category: values.category,
        tags: values.tags || '',
        content: values.content,
        sourceRef: values.sourceRef || '',
        // 后端只认 "YYYY-MM-DD" 字符串；清空=不传=保持原值（PUT 为部分更新）
        effectiveDate: values.effectiveDate ? values.effectiveDate.format('YYYY-MM-DD') : undefined,
        expireDate: values.expireDate ? values.expireDate.format('YYYY-MM-DD') : undefined,
      }
      const res = editing
        ? await updateKbEntry(editing.id, payload)
        : await createKbEntry(payload)
      if (res.code === 200) {
        message.success(editing ? '更新成功' : '创建成功，正在后台索引')
        const warnings = res.data?.piiWarnings
        if (Array.isArray(warnings) && warnings.length > 0) {
          message.warning(`检测到疑似敏感信息（${warnings.join('、')}），请核对标题与正文`, 5)
        }
        setModalOpen(false)
        fetchData()
        fetchStats()
      } else {
        message.error(res.message)
      }
    } catch (e) {
      // 409=相同正文已存在、400=字段非法（FastAPI detail 文案）
      message.error(extractErrorMessage(e))
    } finally {
      setSubmitting(false)
    }
  }

  // —— 下线 / 重建 / 详情 ——
  const handleDelete = async (id) => {
    try {
      const res = await deleteKbEntry(id)
      if (res.code === 200) {
        message.success('已下线，向量将异步删除')
        fetchData()
        fetchStats()
      } else {
        message.error(res.message)
      }
    } catch (e) {
      message.error(extractErrorMessage(e))
    }
  }

  const handleReindex = async (id) => {
    try {
      const res = await reindexKbEntry(id)
      if (res.code === 200) {
        message.success(`重建完成，共 ${res.data?.chunkCount ?? 0} 个切片`)
        fetchData()
        fetchStats()
      } else {
        message.error(res.message)
      }
    } catch (e) {
      message.error(extractErrorMessage(e))
    }
  }

  const openDetail = async (id) => {
    setDetailOpen(true)
    setDetailLoading(true)
    setDetail(null)
    try {
      const res = await getKbEntryDetail(id)
      if (res.code === 200) setDetail(res.data)
    } catch (e) {
      message.error(extractErrorMessage(e))
      setDetailOpen(false)
    } finally {
      setDetailLoading(false)
    }
  }

  // —— 检索调试 ——
  const handleSearchTest = async () => {
    let values
    try {
      values = await testForm.validateFields()
    } catch {
      return
    }
    setTesting(true)
    setTestResult(null)
    try {
      const res = await kbSearchTest({ query: values.query.trim(), topK: values.topK })
      if (res.code === 200) setTestResult(res.data)
      else message.error(res.message)
    } catch (e) {
      message.error(extractErrorMessage(e))
    } finally {
      setTesting(false)
    }
  }

  const columns = [
    { title: 'ID', dataIndex: 'id', key: 'id', width: 70, responsive: ['md'] },
    {
      title: '标题',
      dataIndex: 'title',
      key: 'title',
      ellipsis: true,
      render: (text, record) => <Text strong>{text}</Text>,
    },
    {
      title: '分类',
      dataIndex: 'category',
      key: 'category',
      width: 110,
      render: (text) => <SemanticTag variant="primary">{text}</SemanticTag>,
    },
    { title: '版本', dataIndex: 'version', key: 'version', width: 70, responsive: ['lg'] },
    { title: '切片', dataIndex: 'chunkCount', key: 'chunkCount', width: 70, responsive: ['md'] },
    {
      title: '索引',
      dataIndex: 'indexStatus',
      key: 'indexStatus',
      width: 100,
      render: (v, record) => <IndexStatusTag value={v} indexError={record.indexError} />,
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 90,
      render: (v) => (
        <SemanticTag variant={v === 1 ? 'success' : 'neutral'}>{v === 1 ? '生效' : '已下线'}</SemanticTag>
      ),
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
      width: 238,
      fixed: 'right',
      render: (_, record) => (
        <Space size={0}>
          <Button type="link" icon={<EyeOutlined />} className="table-action" onClick={() => openDetail(record.id)}>
            详情
          </Button>
          <Button type="link" icon={<EditOutlined />} className="table-action" onClick={() => openEdit(record)}>
            编辑
          </Button>
          {record.status === 1 ? (
            <Popconfirm
              title="确认重建索引"
              description="将重新切分并向量化该条目"
              onConfirm={() => handleReindex(record.id)}
              okText="重建"
              cancelText="取消"
            >
              <Button type="link" icon={<SyncOutlined />} className="table-action">重建</Button>
            </Popconfirm>
          ) : null}
          {record.status === 1 ? (
            <Popconfirm
              title="确认下线"
              description="读路径立即不可见，向量异步删除；仅管理员可恢复"
              onConfirm={() => handleDelete(record.id)}
              okText="下线"
              okType="danger"
              cancelText="取消"
            >
              <Button type="link" danger icon={<DeleteOutlined />} className="table-action">
                下线
              </Button>
            </Popconfirm>
          ) : null}
        </Space>
      ),
    },
  ]

  const chunkColumns = [
    { title: '#', dataIndex: 'chunkIndex', key: 'chunkIndex', width: 50 },
    { title: '标题路径', dataIndex: 'headingPath', key: 'headingPath', ellipsis: true },
    { title: '字符数', dataIndex: 'charCount', key: 'charCount', width: 80 },
    { title: '向量化模型', dataIndex: 'embeddingModel', key: 'embeddingModel', width: 160, responsive: ['md'] },
    { title: '维度', dataIndex: 'embeddingDim', key: 'embeddingDim', width: 70, responsive: ['md'] },
  ]

  const renderContent = () => {
    if (loading) return <SkeletonCard type="table" rows={6} />
    if (error) return <ErrorState description={error} onRetry={() => fetchData()} />
    if (data.records.length === 0) {
      return <EmptyState title="暂无知识条目" description="点击「新增条目」录入记账知识，AI 对话将自动引用" />
    }
    return (
      <Table
        dataSource={data.records}
        columns={columns}
        rowKey="id"
        size="middle"
        pagination={{
          // 受控值取本地 query（同 Records 的防护口径）：响应缺 page/size 时
          // 不让受控值变 undefined，避免 antd 切页算出 NaN 再回传后端 422
          current: query.page,
          pageSize: query.size,
          total: data.total,
          showSizeChanger: true,
          showTotal: (t) => `共 ${t} 条`,
          onChange: handlePageChange,
        }}
        scroll={{ x: 960 }}
      />
    )
  }

  return (
    <AnimatedRoute>
      <PageHeader title="知识库" />
      <Card variant="borderless" className="card-base">
        <StatsBar stats={stats} onRefresh={fetchStats} loading={statsLoading} />

        <ListToolbar>
          <Space wrap>
            <Input
              placeholder="搜索标题 / 正文 / 标签"
              value={keywordDraft}
              onChange={(e) => setKeywordDraft(e.target.value)}
              onPressEnter={handleSearch}
              allowClear
              style={{ width: 200 }}
              prefix={<SearchOutlined style={{ color: 'var(--color-text-tertiary)' }} />}
            />
            <Input
              placeholder="分类（精确匹配）"
              value={categoryDraft}
              onChange={(e) => setCategoryDraft(e.target.value)}
              onPressEnter={handleSearch}
              allowClear
              style={{ width: 150 }}
            />
            <Select
              placeholder="索引状态"
              value={indexStatusDraft}
              onChange={setIndexStatusDraft}
              allowClear
              style={{ width: 120 }}
              options={Object.entries(INDEX_STATUS_MAP).map(([v, m]) => ({ value: Number(v), label: m.label }))}
            />
            <Button type="primary" icon={<SearchOutlined />} onClick={handleSearch}>搜索</Button>
            <Button icon={<ReloadOutlined />} onClick={handleReset}>重置</Button>
          </Space>
          <Space>
            <Button icon={<ExperimentOutlined />} onClick={() => { testForm.resetFields(); setTestResult(null); setTestOpen(true) }}>
              检索调试
            </Button>
            <Button type="primary" icon={<PlusOutlined />} onClick={openCreate}>新增条目</Button>
          </Space>
        </ListToolbar>

        {renderContent()}

        {/* 新增 / 编辑 */}
        <Modal
          title={editing ? `编辑条目 #${editing.id}（版本 v${editing.version}）` : '新增知识条目'}
          open={modalOpen}
          onOk={handleSubmit}
          onCancel={() => setModalOpen(false)}
          confirmLoading={submitting}
          okText="保存"
          cancelText="取消"
          width={720}
          destroyOnHidden
        >
          <Form form={form} layout="vertical">
            <Form.Item
              name="title"
              label="标题"
              rules={[{ required: true, message: '请输入标题' }, { max: 200, message: '标题不超过 200 字' }]}
            >
              <Input placeholder="条目标题" maxLength={200} showCount />
            </Form.Item>
            <Form.Item
              name="category"
              label="分类"
              rules={[{ required: true, message: '请输入分类' }, { max: 50, message: '分类不超过 50 字' }]}
            >
              <Input placeholder="如：记账操作 / 财务知识" maxLength={50} />
            </Form.Item>
            <Form.Item
              name="tags"
              label="标签"
              rules={[{ max: 255, message: '标签不超过 255 字' }]}
            >
              <Input placeholder="逗号分隔，如：预算,储蓄" maxLength={255} allowClear />
            </Form.Item>
            <Form.Item
              name="content"
              label="正文（Markdown）"
              rules={[{ required: true, message: '请输入正文' }, { max: 200000, message: '正文不超过 20 万字符' }]}
              extra="相同正文的条目不可重复录入；正文变化将触发重新向量化（版本 +1）"
            >
              <TextArea rows={8} maxLength={200000} showCount placeholder="支持 Markdown 标题层级，切分与检索按标题路径组织" />
            </Form.Item>
            <Form.Item
              name="sourceRef"
              label="引用依据"
              rules={[{ max: 500, message: '引用依据不超过 500 字' }]}
            >
              <Input placeholder="如：官方帮助文档 §2.1" maxLength={500} allowClear />
            </Form.Item>
            <Space size="large" align="start">
              <Form.Item name="effectiveDate" label="生效日期" extra="清空保存=保持原值">
                <DatePicker allowClear style={{ width: 160 }} />
              </Form.Item>
              <Form.Item
                name="expireDate"
                label="失效日期"
                dependencies={['effectiveDate']}
                extra="清空保存=保持原值"
                rules={[({ getFieldValue }) => ({
                  validator(_, value) {
                    const eff = getFieldValue('effectiveDate')
                    if (!value || !eff || value.isAfter(eff) || value.isSame(eff, 'day')) {
                      return Promise.resolve()
                    }
                    return Promise.reject(new Error('失效日期不能早于生效日期'))
                  },
                })]}
              >
                <DatePicker allowClear style={{ width: 160 }} />
              </Form.Item>
            </Space>
          </Form>
        </Modal>

        {/* 详情抽屉 */}
        <Drawer
          title={detail ? `条目详情 #${detail.entry.id}` : '条目详情'}
          open={detailOpen}
          onClose={() => setDetailOpen(false)}
          width={640}
          destroyOnHidden
        >
          {detailLoading ? <SkeletonCard type="table" rows={4} /> : detail ? (
            <>
              <Descriptions
                size="small"
                column={2}
                items={[
                  { key: 'category', label: '分类', children: <SemanticTag variant="primary">{detail.entry.category}</SemanticTag> },
                  { key: 'status', label: '状态', children: (
                    <SemanticTag variant={detail.entry.status === 1 ? 'success' : 'neutral'}>
                      {detail.entry.status === 1 ? '生效' : '已下线'}
                    </SemanticTag>
                  ) },
                  { key: 'index', label: '索引', children: <IndexStatusTag value={detail.entry.indexStatus} indexError={detail.entry.indexError} /> },
                  { key: 'version', label: '版本', children: `v${detail.entry.version}` },
                  { key: 'tags', label: '标签', span: 2, children: detail.entry.tags || '-' },
                  { key: 'sourceRef', label: '引用依据', span: 2, children: detail.entry.sourceRef || '-' },
                  { key: 'effective', label: '生效日期', children: detail.entry.effectiveDate || '不限' },
                  { key: 'expire', label: '失效日期', children: detail.entry.expireDate || '不限' },
                  { key: 'createdAt', label: '创建时间', children: formatDateTime(detail.entry.createdAt) },
                  { key: 'updatedAt', label: '更新时间', children: formatDateTime(detail.entry.updatedAt) },
                ]}
              />
              {detail.entry.indexError ? (
                <Paragraph type="danger" style={{ marginTop: 12 }} copyable={false}>
                  索引失败原因：{detail.entry.indexError}
                </Paragraph>
              ) : null}
              <Paragraph style={{ marginTop: 12, marginBottom: 4 }}>
                <Text strong>正文</Text>
                <Text type="secondary" style={{ fontSize: 'var(--font-size-sm)', marginLeft: 8 }}>
                  {detail.entry.chunkCount} 个切片
                </Text>
              </Paragraph>
              <pre style={{
                whiteSpace: 'pre-wrap', wordBreak: 'break-word', maxHeight: 320, overflow: 'auto',
                padding: 12, borderRadius: 8, background: 'var(--color-bg-subtle)',
                fontSize: 'var(--font-size-sm)', margin: 0,
              }}>
                {detail.entry.content}
              </pre>
              <Paragraph style={{ marginTop: 16, marginBottom: 8 }}><Text strong>切片列表</Text></Paragraph>
              <Table
                dataSource={detail.chunks}
                columns={chunkColumns}
                rowKey="id"
                size="small"
                pagination={false}
                scroll={{ x: 480 }}
                locale={{ emptyText: '尚未切分（等待索引或条目为空）' }}
              />
            </>
          ) : null}
        </Drawer>

        {/* 检索调试 */}
        <Modal
          title="检索调试"
          open={testOpen}
          onCancel={() => setTestOpen(false)}
          footer={null}
          width={680}
          destroyOnHidden
        >
          <Form form={testForm} layout="vertical" initialValues={{ topK: 5 }} onFinish={handleSearchTest}>
            <Space align="start" style={{ width: '100%' }}>
              <Form.Item
                name="query"
                label="检索词"
                style={{ flex: 1, minWidth: 380 }}
                rules={[{ required: true, message: '请输入检索词' }, { max: 200, message: '不超过 200 字' }]}
              >
                <Input placeholder="输入用户可能的提问，验证知识库能否召回" maxLength={200} />
              </Form.Item>
              <Form.Item
                name="topK"
                label="返回条数"
                rules={[{ required: true, message: '请输入返回条数' }]}
              >
                <InputNumber min={1} max={20} style={{ width: 100 }} />
              </Form.Item>
              <Form.Item label=" " colon={false}>
                <Button type="primary" icon={<SearchOutlined />} loading={testing} onClick={handleSearchTest}>
                  检索
                </Button>
              </Form.Item>
            </Space>
          </Form>
          {testResult ? (
            <>
              <Space size={8} style={{ marginBottom: 12 }}>
                <SemanticTag variant={(SEARCH_MODE_MAP[testResult.mode] || {}).variant || 'neutral'}>
                  {(SEARCH_MODE_MAP[testResult.mode] || { label: testResult.mode }).label}
                </SemanticTag>
                <SemanticTag variant={testResult.gate ? 'success' : 'warning'}>
                  {testResult.gate ? '对话链路会注入知识' : '被对话闸门拦截（不注入）'}
                </SemanticTag>
              </Space>
              {testResult.results.length === 0 ? (
                <EmptyState title="没有命中" description="换一个检索词，或确认条目已索引且在生效期" />
              ) : (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                  {testResult.results.map((r) => (
                    <Card key={`${r.entryId}-${r.chunkId}`} size="small" variant="outlined">
                      <Space size={8} wrap style={{ marginBottom: 4 }}>
                        <Text strong>{r.title}</Text>
                        {r.headingPath ? <Text type="secondary" style={{ fontSize: 'var(--font-size-sm)' }}>{r.headingPath}</Text> : null}
                        <SemanticTag variant="info">score {Number(r.score ?? 0).toFixed(3)}</SemanticTag>
                      </Space>
                      <Paragraph style={{ marginBottom: 0 }} ellipsis={{ rows: 3, expandable: true, symbol: '展开' }}>
                        {r.content}
                      </Paragraph>
                    </Card>
                  ))}
                </div>
              )}
            </>
          ) : null}
        </Modal>
      </Card>
    </AnimatedRoute>
  )
}
