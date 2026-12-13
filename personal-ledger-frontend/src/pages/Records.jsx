import { useState, useEffect } from 'react'
import { Table, Button, Form, Input, Select, InputNumber, DatePicker, Space, Card, Typography, Tabs, Popconfirm, Dropdown, Modal, App as AntdApp } from 'antd'
import { PlusOutlined, EditOutlined, DeleteOutlined, SearchOutlined, ReloadOutlined, ArrowUpOutlined, ArrowDownOutlined, ExportOutlined, DownOutlined } from '@ant-design/icons'
import dayjs from 'dayjs'
import { getRecordPage, addRecord, updateRecord, deleteRecord, exportRecordsCsv } from '../api/record'
import { getCategoryList } from '../api/category'
import { EmptyState, ErrorState, Money, PageHeader, SkeletonCard, AnimatedRoute, SemanticTag } from '../components/ui'
import useMediaQuery from '../hooks/useMediaQuery'
import { extractErrorMessage } from '../utils/error'
import { useLedger } from '../context/LedgerContext'

const { Text } = Typography

export default function Records() {
  const [data, setData] = useState({ records: [], total: 0, pages: 0, current: 1, size: 10 })
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  const [categories, setCategories] = useState([])
  const [editing, setEditing] = useState(null)
  const [addForm] = Form.useForm()
  const [searchForm] = Form.useForm()
  const [query, setQuery] = useState({ page: 1, size: 10 })
  const [filterType, setFilterType] = useState(undefined)
  const [filterCategory, setFilterCategory] = useState(undefined)
  const [filterMonth, setFilterMonth] = useState(undefined)
  const isMobile = useMediaQuery('(max-width: 767px)')
  const [activeType, setActiveType] = useState('0')
  const [addLoading, setAddLoading] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [modalOpen, setModalOpen] = useState(false)
  const { message } = AntdApp.useApp()
  const { activeLedgerId } = useLedger()

  const fetchCategories = async () => {
    try {
      const res = await getCategoryList({ ledgerId: activeLedgerId || undefined })
      if (res.code === 200) setCategories(res.data)
    } catch {
      // 分类只影响下拉可选项，取不到不阻塞主列表，静默降级即可
    }
  }

  const fetchData = async (params) => {
    setLoading(true)
    setError(null)
    try {
      const res = await getRecordPage({ ...(params || query), ledgerId: activeLedgerId || undefined })
      if (res.code === 200) setData(res.data)
      else setError(res.message || '账单加载失败')
    } catch (e) {
      setError(extractErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    setEditing(null)
    setModalOpen(false)
    fetchCategories()
    fetchData({ page: 1, size: query.size })
  }, [activeLedgerId])

  const handleQuickAdd = async () => {
    try {
      const values = await addForm.validateFields()
      setAddLoading(true)
      const payload = {
        categoryId: values.categoryId,
        amount: values.amount,
        remark: values.remark,
        recordDate: values.recordDate.format('YYYY-MM-DD'),
        ledgerId: activeLedgerId || undefined,
      }
      // 编辑态必须走 updateRecord，否则「保存修改」会变成新增一条重复账单
      const res = editing
        ? await updateRecord(editing.id, payload)
        : await addRecord(payload)
      if (res.code === 200) {
        message.success(editing ? '修改成功' : '记账成功')
        setEditing(null)
        addForm.resetFields()
        addForm.setFieldsValue({ recordDate: dayjs() })
        setModalOpen(false)
        // 记完账回到第 1 页看最新一条；query 必须同步，否则分页器还停在旧页码
        const next = { page: 1, size: query.size }
        setQuery(next)
        fetchData(next)
      } else {
        message.error(res.message)
      }
    } catch { /* validation */ } finally {
      setAddLoading(false)
    }
  }

  const handleSearch = () => {
    const params = {
      page: 1,
      size: query.size,
      type: filterType,
      categoryId: filterCategory,
      month: filterMonth ? filterMonth.format('YYYY-MM') : undefined,
      ledgerId: activeLedgerId || undefined,
    }
    setQuery(params)
    fetchData(params)
  }

  const handleReset = () => {
    setFilterType(undefined)
    setFilterCategory(undefined)
    setFilterMonth(undefined)
    const params = { page: 1, size: query.size, ledgerId: activeLedgerId || undefined }
    setQuery(params)
    fetchData(params)
  }

  /* 导出 CSV：month 用筛选栏当前选中月份（未选提示先选），all 导出全部。
     后端限流 6 次/分钟，429 信封在 blob 模式下也是 Blob（JSON），需识别。 */
  const handleExport = async (scope) => {
    setExporting(true)
    try {
      const params = { ledgerId: activeLedgerId || undefined }
      let filename = 'records_all.csv'
      if (scope === 'month') {
        const monthVal = filterMonth
        if (!monthVal) {
          message.warning('请先在筛选栏选择要导出的月份')
          return
        }
        const y = monthVal.format('YYYY')
        const m = monthVal.format('MM')
        params.year = Number(y)
        params.month = Number(m)
        filename = `records_${y}-${m}.csv`
      }
      const blob = await exportRecordsCsv(params)
      if (blob?.type?.includes('application/json')) {
        // 限流/业务错误：信封 JSON 被包成 Blob，解析后按信封提示
        const text = await blob.text()
        let json = {}
        try { json = JSON.parse(text) } catch { /* 保留默认提示 */ }
        message.error(json.message || '导出失败，请稍后重试')
        return
      }
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = filename
      document.body.appendChild(a)
      a.click()
      a.remove()
      URL.revokeObjectURL(url)
      message.success('账单已导出')
    } catch (e) {
      message.error(extractErrorMessage(e))
    } finally {
      setExporting(false)
    }
  }

  const handlePageChange = (page, size) => {
    // antd 在受控值异常时会把 NaN 原样回传，直接发给后端就是 ?page=NaN → 422
    const nextPage = Number(page)
    const nextSize = Number(size)
    const params = {
      ...query,
      page: Number.isInteger(nextPage) && nextPage > 0 ? nextPage : 1,
      size: Number.isInteger(nextSize) && nextSize > 0 ? nextSize : query.size,
    }
    setQuery(params)
    fetchData(params)
  }

  const handleEdit = (record) => {
    setEditing(record)
    setActiveType(String(record.categoryType))
    addForm.setFieldsValue({
      categoryId: record.categoryId,
      amount: record.amount,
      remark: record.remark,
      recordDate: dayjs(record.recordDate),
    })
    setModalOpen(true)
  }

  const handleDelete = async (id) => {
    const res = await deleteRecord(id)
    if (res.code === 200) {
      message.success('删除成功')
      fetchData(query)
    } else {
      message.error(res.message)
    }
  }

  const expenseCategories = categories.filter(c => c.type === 0)
  const incomeCategories = categories.filter(c => c.type === 1)
  const filteredCategories = activeType === '0' ? expenseCategories : incomeCategories

  const columns = [
    {
      title: '日期',
      dataIndex: 'recordDate',
      key: 'recordDate',
      width: 120,
      responsive: ['md'],
    },
    {
      title: '类型',
      dataIndex: 'categoryType',
      key: 'categoryType',
      width: 80,
      responsive: ['md'],
      render: (v) => (
        <SemanticTag variant={v === 0 ? 'danger' : 'success'}>{v === 0 ? '支出' : '收入'}</SemanticTag>
      ),
    },
    {
      title: '分类',
      dataIndex: 'categoryName',
      key: 'categoryName',
      width: 100,
      responsive: ['md'],
    },
    {
      title: '金额',
      dataIndex: 'amount',
      key: 'amount',
      width: 130,
      render: (v, r) => (
        <Money value={v} categoryType={r.categoryType} signed />
      ),
    },
    {
      title: '备注',
      dataIndex: 'remark',
      responsive: ['lg'],
      ellipsis: true,
    },
    {
      title: '操作',
      key: 'action',
      /* 宽度需容纳「图标+文字」两枚 link 按钮；表格单元左右内边距提到 16px 后
         原 140px 已放不下，会把「删除」裁掉。 */
      width: 168,
      responsive: ['md'],
      render: (_, record) => (
        <Space>
          <Button type="link" icon={<EditOutlined />} onClick={() => handleEdit(record)} className="table-action">
            编辑
          </Button>
          <Popconfirm
            title="确认删除"
            description="删除后无法恢复，确定删除该账单？"
            onConfirm={() => handleDelete(record.id)}
            okText="删除"
            okType="danger"
            cancelText="取消"
          >
            <Button type="link" danger icon={<DeleteOutlined />} className="table-action">
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ]

  return (
    <AnimatedRoute>
      <PageHeader
        title="收支记录"
        subtitle="查看和管理您的日常收支流水"
        action={(
          <Space wrap>
            <Button
              type="primary"
              icon={<PlusOutlined />}
              onClick={() => { setEditing(null); addForm.resetFields(); addForm.setFieldsValue({ recordDate: dayjs() }); setModalOpen(true) }}
              size={isMobile ? 'middle' : 'large'}
            >
              记一笔
            </Button>
            <Dropdown
              menu={{
                items: [
                  { key: 'month', label: '导出当前筛选月份' },
                  { key: 'all', label: '导出全部账单' },
                ],
                onClick: ({ key }) => handleExport(key),
              }}
              trigger={['click']}
            >
              <Button icon={<ExportOutlined />} loading={exporting} size={isMobile ? 'middle' : 'large'}>
                导出 CSV <DownOutlined style={{ fontSize: 10 }} />
              </Button>
            </Dropdown>
          </Space>
        )}
      />

      {/* 表格卡：筛选栏并入卡顶部（原型 records 口径），表单转为弹窗 */}
      <Card variant="borderless" className="card-base" styles={{ body: { padding: 0 } }}>
        {/* 筛选栏 */}
        <div className="filter-bar">
          <Select
            allowClear
            placeholder="全部类型"
            value={filterType}
            onChange={setFilterType}
            style={{ width: 120 }}
          >
            <Select.Option value={0}>支出</Select.Option>
            <Select.Option value={1}>收入</Select.Option>
          </Select>
          <Select
            allowClear
            placeholder="全部分类"
            value={filterCategory}
            onChange={setFilterCategory}
            style={{ width: 160 }}
          >
            {categories.map(c => (
              <Select.Option key={c.id} value={c.id}>{c.name}</Select.Option>
            ))}
          </Select>
          <DatePicker
            picker="month"
            placeholder="选择月份"
            value={filterMonth}
            onChange={setFilterMonth}
            style={{ width: 150 }}
          />
          <Button icon={<SearchOutlined />} onClick={handleSearch}>查询</Button>
          <Button icon={<ReloadOutlined />} onClick={handleReset}>重置</Button>
          <span className="filter-bar__count">
            共 <Text strong style={{ color: 'var(--color-text)' }}>{data.total}</Text> 条记录
          </span>
        </div>

        {/* 表格 */}
        {loading ? (
          <SkeletonCard type="table" rows={5} />
        ) : error ? (
          <ErrorState description={error} onRetry={() => fetchData(query)} />
        ) : data.records.length === 0 ? (
          <EmptyState title="暂无账单" description="开始记一笔吧" />
        ) : (
          <Table
            dataSource={data.records}
            columns={columns}
            rowKey="id"
            size="middle"
            pagination={{
              // 受控值取本地 query，不取响应体：响应缺 current/size 时
              // 受控值会变 undefined，antd 切页算出 NaN 再回传，后端直接 422
              current: query.page,
              pageSize: query.size,
              total: data.total,
              showSizeChanger: true,
              showTotal: (t) => `共 ${t} 条`,
              onChange: handlePageChange,
            }}
            scroll={{ x: 740 }}
          />
        )}
      </Card>

      {/* 记一笔 / 编辑账单 弹窗（复用原表单卡的业务逻辑） */}
      <Modal
        title={editing ? '编辑账单' : '记一笔'}
        open={modalOpen}
        onOk={handleQuickAdd}
        onCancel={() => { setModalOpen(false); setEditing(null); addForm.resetFields(); addForm.setFieldsValue({ recordDate: dayjs() }) }}
        confirmLoading={addLoading}
        okText={editing ? '保存修改' : '记一笔'}
        cancelText="取消"
        width={480}
        destroyOnHidden
        styles={{ body: { paddingTop: 'var(--space-sm)' } }}
      >
        <Tabs
          activeKey={activeType}
          onChange={(k) => { setActiveType(k); addForm.setFieldValue('categoryId', undefined) }}
          items={[
            { key: '0', label: <span><ArrowUpOutlined style={{ color: 'var(--color-expense)' }} /> 支出</span> },
            { key: '1', label: <span><ArrowDownOutlined style={{ color: 'var(--color-income)' }} /> 收入</span> },
          ]}
          style={{ marginBottom: 'var(--space-sm)' }}
        />
        <Form form={addForm} layout="vertical" initialValues={{ recordDate: dayjs() }}>
          <Form.Item name="categoryId" label="分类" rules={[{ required: true, message: '请选择分类' }]}>
            <Select placeholder="选择分类">
              {filteredCategories.map(c => <Select.Option key={c.id} value={c.id}>{c.name}</Select.Option>)}
            </Select>
          </Form.Item>
          <Form.Item name="amount" label="金额" rules={[{ required: true, message: '请输入金额' }]}>
            <InputNumber min={0.01} precision={2} placeholder="0.00" style={{ width: '100%' }} prefix="¥" size="large" />
          </Form.Item>
          <Form.Item name="recordDate" label="日期" rules={[{ required: true, message: '请选择日期' }]}>
            <DatePicker style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item name="remark" label="备注">
            <Input.TextArea placeholder="添加备注（可选）" rows={2} />
          </Form.Item>
        </Form>
      </Modal>
    </AnimatedRoute>
  )
}
