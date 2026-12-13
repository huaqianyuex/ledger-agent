import { useCallback, useEffect, useRef, useState } from 'react'
import {
  Alert, Button, Card, Checkbox, Descriptions, Drawer, Form, Input, Modal,
  Popconfirm, Progress, Select, Space, Table, Tabs, Tag, Tooltip, Typography, Upload, App as AntdApp,
} from 'antd'
import {
  CheckCircleOutlined, CloseCircleOutlined, DeleteOutlined, DownloadOutlined,
  MailOutlined, MessageOutlined, PlusOutlined, ReloadOutlined, RobotOutlined,
  SafetyOutlined, SyncOutlined, UploadOutlined,
} from '@ant-design/icons'
import {
  cancelAdminTask, compensateAdminTask, confirmAdminTask, getAdminPermissionAdmins,
  getAdminTask, getAdminTaskItems, getAdminTemplates, getAdminTasks, getAuditLogs,
  getMyPermissions, parseAdminTargets, retryAdminTask, runAdminAssistant,
  updateAdminPermissions, updateAdminTemplate, previewAdminTemplate,
} from '../../api/adminAssistant'
import { AnimatedRoute, EmptyState, ErrorState, PageHeader } from '../../components/ui'
import { extractErrorMessage } from '../../utils/error'

const { Text, Paragraph } = Typography

const STATUS_LABELS = {
  draft: '草稿', awaiting_confirm: '待确认', queued: '排队中', running: '执行中',
  cancel_requested: '取消中', cancelled: '已取消', succeeded: '成功',
  partial: '部分成功', failed: '失败', expired: '已过期',
}
const ACTION_LABELS = { email_send: '批量发信', user_ban: '批量封禁', user_unban: '批量解封' }
const RISK_COLORS = { admin_low: 'success', admin_medium: 'warning', admin_high: 'error' }
const PERMISSION_LABELS = {
  'assistant.use': '使用管理助手',
  'assistant.email.send': '批量发送邮件',
  'assistant.user.ban': '批量封禁用户',
  'assistant.user.unban': '批量解封用户',
  'assistant.task.read': '查看任务',
  'assistant.task.cancel': '取消任务',
  'assistant.task.retry': '重试失败项',
  'assistant.template.manage': '管理邮件模板',
  'assistant.permission.manage': '管理管理员权限',
  'assistant.audit.read': '查看操作日志',
}

function riskTag(risk) {
  return <Tag color={RISK_COLORS[risk] || 'default'}>{risk || '-'}</Tag>
}

function emptyPreview() {
  return { taskId: '', action: '', targetCount: 0, eligibleCount: 0, excluded: {}, samples: [], template: null, warnings: [], risk: 'admin_low', requiresPassword: false }
}

export default function AdminAssistant() {
  const { message, modal } = AntdApp.useApp()
  const [tab, setTab] = useState('chat')
  const [input, setInput] = useState('')
  const [loading, setLoading] = useState(false)
  const [messages, setMessages] = useState([])
  const [pendingConfirm, setPendingConfirm] = useState(null)
  const [sessionId, setSessionId] = useState(null)
  const [previewCard, setPreviewCard] = useState(null)
  const [uploadToken, setUploadToken] = useState(null)

  // tasks
  const [tasks, setTasks] = useState([])
  const [taskTotal, setTaskTotal] = useState(0)
  const [taskPage, setTaskPage] = useState(1)
  const [taskStatus, setTaskStatus] = useState('')
  const [taskLoading, setTaskLoading] = useState(false)
  const [taskDrawer, setTaskDrawer] = useState(null)
  const [items, setItems] = useState([])
  const [itemsTotal, setItemsTotal] = useState(0)
  const [itemPage, setItemPage] = useState(1)

  // templates
  const [templates, setTemplates] = useState([])
  const [templateForm] = Form.useForm()
  const [editingTemplate, setEditingTemplate] = useState(null)

  // permissions
  const [admins, setAdmins] = useState([])
  const [permissionMap, setPermissionMap] = useState({})
  const [savingAdmin, setSavingAdmin] = useState(null)

  // audit
  const [logs, setLogs] = useState([])
  const [logTotal, setLogTotal] = useState(0)
  const [logPage, setLogPage] = useState(1)

  const messagesEndRef = useRef(null)
  const initFetchedRef = useRef(false)

  const fetchTasks = useCallback(async (page = taskPage, status = taskStatus) => {
    setTaskLoading(true)
    try {
      const res = await getAdminTasks({ page, size: 15, status: status || undefined })
      if (res.code === 200) {
        setTasks(res.data?.items || [])
        setTaskTotal(res.data?.total || 0)
        setTaskPage(page)
      } else message.error(res.message)
    } catch (e) { message.error(extractErrorMessage(e)) } finally { setTaskLoading(false) }
  }, [taskPage, taskStatus, message])

  const fetchTemplates = useCallback(async () => {
    try {
      const res = await getAdminTemplates()
      if (res.code === 200) setTemplates(res.data || [])
      else message.error(res.message)
    } catch (e) { message.error(extractErrorMessage(e)) }
  }, [message])

  const fetchAdmins = useCallback(async () => {
    try {
      const res = await getAdminPermissionAdmins()
      if (res.code === 200) {
        setAdmins(res.data || [])
        setPermissionMap(Object.fromEntries((res.data || []).map((a) => [a.adminId, a.permissions])))
      } else message.error(res.message)
    } catch (e) { message.error(extractErrorMessage(e)) }
  }, [message])

  const fetchLogs = useCallback(async (page = logPage) => {
    try {
      const res = await getAuditLogs({ page, size: 20 })
      if (res.code === 200) {
        setLogs(res.data?.items || [])
        setLogTotal(res.data?.total || 0)
        setLogPage(page)
      } else message.error(res.message)
    } catch (e) { message.error(extractErrorMessage(e)) }
  }, [logPage, message])

  useEffect(() => {
    if (initFetchedRef.current) return
    initFetchedRef.current = true
    fetchTasks(1); fetchTemplates(); fetchAdmins(); fetchLogs(1)
  }, [])

  const scrollToEnd = () => messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  useEffect(scrollToEnd, [messages])

  const sendMessage = async (rawText, uploadTokenOverride) => {
    const text = (rawText || '').trim()
    if ((!text && !uploadTokenOverride) || loading) return
    const uploadTokenFinal = uploadTokenOverride || uploadToken
    const userMsg = { role: 'user', text: text || '（已上传名单）' }
    setMessages((prev) => [...prev, userMsg])
    setInput('')
    setLoading(true)
    setPreviewCard(null)
    setPendingConfirm(null)
    if (!sessionId) {
      try {
        // 会话由后端在首轮自动创建；这里先占位，等 done 事件后可后续优化
      } catch { /* ignore */ }
    }
    try {
      await runAdminAssistant(
        { sessionId, message: text || '（已上传名单）', uploadToken: uploadTokenFinal || undefined },
        (event) => {
          if (event.type === 'run') { if (event.sessionId) setSessionId(event.sessionId); return }
          if (event.type === 'intent') return
          if (event.type === 'tool') return
          if (event.type === 'preview') {
            setPreviewCard({
              taskId: event.taskId, action: event.action,
              targetCount: event.targetCount, eligibleCount: event.eligibleCount,
              excluded: event.excluded || {}, samples: event.samples || [],
              template: event.template, warnings: event.warnings || [],
              risk: event.risk, requiresPassword: event.requiresPassword,
            })
            return
          }
          if (event.type === 'confirm') {
            setPendingConfirm({ token: event.token, risk: event.risk, taskId: previewCard?.taskId })
            return
          }
          if (event.type === 'content') {
            setMessages((prev) => [...prev, { role: 'assistant', text: event.delta }])
            return
          }
          if (event.type === 'done') return
          if (event.type === 'error') message.error(event.message || '操作失败')
        },
      )
    } catch (e) {
      message.error(e?.message || extractErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }

  const handleHandleUpload = async (file) => {
    if (file.size > 1024 * 1024) { message.error('文件不能超过 1MB'); return false }
    try {
      const res = await parseAdminTargets(file)
      if (res.code !== 200) { message.error(res.message || '名单解析失败'); return false }
      setUploadToken(res.data.uploadToken)
      message.success(`已解析 ${res.data.validCount} 个用户${res.data.invalidCount ? `，无效 ${res.data.invalidCount}` : ''}`)
    } catch (e) { message.error(extractErrorMessage(e)) }
    return false
  }

  const handleConfirm = async () => {
    if (!pendingConfirm) return
    const pwd = pendingConfirm.requiresPassword ? (await modal.info({
      title: '请输入当前管理员密码',
      content: <Input.Password placeholder="再次输入密码" onChange={(e) => { window.__adminPwd = e.target.value }} />,
      okText: '确认', cancelText: '取消',
    }).catch(() => null)) : null
    if (pwd === null && pendingConfirm.requiresPassword) return
    try {
      const res = await confirmAdminTask({ token: pendingConfirm.token, password: window.__adminPwd || undefined })
      window.__adminPwd = ''
      if (res.code === 200) {
        message.success(res.data?.replayed ? '任务已存在，无需重复确认' : '已确认，任务已开始执行')
        setPendingConfirm(null)
        fetchTasks()
      } else message.error(res.message)
    } catch (e) { message.error(extractErrorMessage(e)) }
  }

  const openTask = async (record) => {
    setTaskDrawer(record)
    setItemPage(1)
    try {
      const res = await getAdminTaskItems(record.taskId, { page: 1, size: 20 })
      if (res.code === 200) { setItems(res.data?.items || []); setItemsTotal(res.data?.total || 0) }
    } catch (e) { message.error(extractErrorMessage(e)) }
  }

  const taskColumns = [
    { title: '任务', dataIndex: 'taskId', key: 'taskId', ellipsis: true },
    { title: '动作', dataIndex: 'action', key: 'action', render: (v) => ACTION_LABELS[v] || v },
    { title: '状态', dataIndex: 'status', key: 'status', render: (v) => <Tag>{STATUS_LABELS[v] || v}</Tag> },
    { title: '目标', dataIndex: 'targetCount', key: 'targetCount' },
    { title: '成功', dataIndex: 'successCount', key: 'successCount' },
    { title: '失败', dataIndex: 'failedCount', key: 'failedCount' },
    { title: '跳过', dataIndex: 'skippedCount', key: 'skippedCount' },
    { title: '时间', dataIndex: 'createdAt', key: 'createdAt', render: (v) => v ? new Date(v).toLocaleString() : '-', responsive: ['lg'] },
    {
      title: '操作', key: 'action', render: (_, record) => (
        record.status === 'awaiting_confirm' || record.status === 'queued' || record.status === 'running' ? (
          <Popconfirm title="确认取消该任务？" onConfirm={async () => {
            const res = await cancelAdminTask(record.taskId)
            if (res.code === 200) { message.success('已取消'); fetchTasks(); setTaskDrawer({ ...record, status: 'cancelled' }) } else message.error(res.message)
          }}>
            <Button size="small" danger>取消</Button>
          </Popconfirm>
        ) : record.status === 'partial' ? (
          <Space>
            <Button size="small" icon={<SyncOutlined />} onClick={async () => {
              const res = await retryAdminTask(record.taskId)
              if (res.code === 200) { message.success('已重试'); fetchTasks(); openTask(res.data) } else message.error(res.message)
            }}>重试失败</Button>
            {record.action === 'user_ban' && (
              <Button size="small" onClick={async () => {
                const res = await compensateAdminTask(record.taskId)
                if (res.code === 200) { message.success('已生成补偿预览'); fetchTasks() } else message.error(res.message)
              }}>补偿解封</Button>
            )}
          </Space>
        ) : <Text type="secondary">已结束</Text>
      ),
    },
  ]

  const itemColumns = [
    { title: '用户', key: 'username', render: (r) => `#${r.userId} ${r.username || '-'}` },
    { title: '邮箱', dataIndex: 'recipientMasked', key: 'recipientMasked' },
    { title: '状态', dataIndex: 'status', key: 'status', render: (v) => <Tag color={v === 'success' ? 'green' : v === 'failed' ? 'red' : 'default'}>{v}</Tag> },
    { title: '错误', dataIndex: 'errorMessage', key: 'errorMessage', ellipsis: true },
    { title: '次数', dataIndex: 'attempts', key: 'attempts' },
  ]

  const openTemplateEditor = (record = null) => {
    setEditingTemplate(record)
    templateForm.setFieldsValue(record ? {
      templateKey: record.templateKey, name: record.name, subject: record.subject,
      body: record.body, variables: record.variables, status: record.status,
    } : { templateKey: '', name: '', subject: '', body: '', variables: [], status: 1 })
    modal.info({
      title: record ? '编辑模板' : '新增模板',
      content: (
        <Form form={templateForm} layout="vertical">
          <Form.Item name="templateKey" label="模板 Key" rules={[{ required: true }]}><Input disabled={record?.isSystem} /></Form.Item>
          <Form.Item name="name" label="名称" rules={[{ required: true }]}><Input /></Form.Item>
          <Form.Item name="subject" label="主题（≤120 字）" rules={[{ required: true, max: 200 }]}><Input /></Form.Item>
          <Form.Item name="body" label="正文（支持 {username} / {reason} / {appName} 等）" rules={[{ required: true, max: 5000 }]}><Input.TextArea rows={6} /></Form.Item>
          <Form.Item name="variables" label="允许变量"><Select mode="tags" options={['username', 'nickname', 'email', 'reason', 'banUntil', 'membershipExpiresAt', 'daysLeft', 'operator', 'appName'].map((v) => ({ value: v, label: v }))} /></Form.Item>
          <Form.Item name="status" label="状态"><Select options={[{ value: 1, label: '启用' }, { value: 0, label: '停用' }]} /></Form.Item>
        </Form>
      ),
      okText: '保存', cancelText: '取消',
      onOk: async () => {
        const values = await templateForm.validateFields()
        if (record?.isSystem && values.templateKey !== record.templateKey) { message.error('系统模板不能改 Key'); return Promise.reject() }
        const res = record ? await updateAdminTemplate(record.id, values) : await createAdminTemplate(values)
        if (res.code === 200) { message.success(record ? '已更新' : '已创建'); fetchTemplates() } else { message.error(res.message); return Promise.reject() }
      },
    })
  }

  return (
    <AnimatedRoute>
      <PageHeader title="管理助手" description="通过自然语言完成批量发邮件、封禁、解封等管理操作" />
      <Card variant="borderless" className="card-base" style={{ marginBottom: 16 }}>
        <Space wrap>
          <Upload accept=".csv,.txt" beforeUpload={handleHandleUpload} showUploadList={false}>
            <Button icon={<UploadOutlined />}>上传名单</Button>
          </Upload>
          {uploadToken && <Tag color="blue">已上传名单，可直接发送 / 封禁 / 解封</Tag>}
          <Button icon={<RobotOutlined />} onClick={() => setMessages([])}>清空对话</Button>
        </Space>
      </Card>

      <Tabs
        activeKey={tab}
        onChange={setTab}
        items={[
          {
            key: 'chat', label: '对话', children: (
              <div style={{ display: 'flex', gap: 16 }}>
                <Card variant="borderless" className="card-base" style={{ flex: 1, minHeight: 420 }}>
                  {messages.length === 0 ? (
                    <EmptyState title="开始和助手对话" description="例如：封禁用户 12、15、18，原因刷单，封 7 天" />
                  ) : (
                    <div style={{ maxHeight: 420, overflow: 'auto' }}>
                      {messages.map((m, i) => (
                        <div key={i} style={{ marginBottom: 12 }}>
                          {m.role === 'user'
                            ? <div style={{ display: 'flex', justifyContent: 'flex-end' }}><Text strong style={{ background: 'var(--color-primary-bg)', padding: '6px 10px', borderRadius: 8 }}>{m.text}</Text></div>
                            : <>
                                <Tag icon={<RobotOutlined />} color="blue">助手</Tag>
                                <Paragraph style={{ whiteSpace: 'pre-wrap', marginTop: 4 }}>{m.text}</Paragraph>
                              </>}
                        </div>
                      ))}
                      {previewCard && (
                        <Card size="small" style={{ marginBottom: 12, borderLeft: '4px solid var(--color-primary)' }} title={
                          <Space><MessageOutlined /> 预览：{ACTION_LABELS[previewCard.action] || previewCard.action} · 可执行 {previewCard.eligibleCount} 人 {riskTag(previewCard.risk)}</Space>
                        }>
                          <Alert type="warning" showIcon style={{ marginBottom: 8 }}
                            message={`命中 ${previewCard.targetCount} 人，可执行 ${previewCard.eligibleCount} 人`} />
                          {Object.entries(previewCard.excluded).map(([k, v]) => (
                            <Tag key={k} color="orange">{k}：{v}</Tag>
                          ))}
                          {previewCard.template && (
                            <Paragraph type="secondary" style={{ marginTop: 8 }}>
                              <Text strong>主题：</Text>{previewCard.template.subject}<br />
                              <Text strong>正文样例：</Text>{previewCard.template.bodySample}
                            </Paragraph>
                          )}
                          <Space wrap style={{ marginTop: 8 }}>
                            {previewCard.warnings.map((w, i) => <Tooltip key={i} title={w}><Tag color="gold">{w}</Tag></Tooltip>)}
                          </Space>
                        </Card>
                      )}
                      {pendingConfirm && (
                        <Card size="small" style={{ marginBottom: 12, borderLeft: '4px solid var(--color-danger)' }} title={
                          <Space><SafetyOutlined /> 确认执行 {pendingConfirm.requiresPassword ? '（需输入密码）' : ''} {riskTag(pendingConfirm.risk)}</Space>
                        }>
                          <Space>
                            <Button type="primary" onClick={handleConfirm}>确认执行</Button>
                            <Button onClick={() => setPendingConfirm(null)}>取消</Button>
                          </Space>
                        </Card>
                      )}
                      <div ref={messagesEndRef} />
                    </div>
                  )}
                  <div style={{ display: 'flex', gap: 8, marginTop: 12 }}>
                    <Input.TextArea value={input} onChange={(e) => setInput(e.target.value)}
                      placeholder="例如：给 30 天内会员到期的用户发到期提醒"
                      autoSize={{ minRows: 2, maxRows: 5 }}
                      onPressEnter={(e) => { if (!e.shiftKey) { e.preventDefault(); sendMessage(input) } }} />
                    <Button type="primary" icon={<RobotOutlined />} loading={loading} onClick={() => sendMessage(input)}>发送</Button>
                  </div>
                </Card>
              </div>
            ),
          },
          {
            key: 'tasks', label: '任务中心', children: (
              <Card variant="borderless" className="card-base">
                <Space style={{ marginBottom: 12 }}>
                  <Select allowClear placeholder="状态" style={{ width: 140 }} value={taskStatus || undefined}
                    onChange={(v) => { setTaskStatus(v || ''); fetchTasks(1, v || '') }}
                    options={Object.entries(STATUS_LABELS).map(([value, label]) => ({ value, label }))} />
                  <Button icon={<ReloadOutlined />} onClick={() => fetchTasks()}>刷新</Button>
                </Space>
                <Table rowKey="taskId" loading={taskLoading} columns={taskColumns} dataSource={tasks}
                  pagination={{ current: taskPage, pageSize: 15, total: taskTotal, onChange: (p) => fetchTasks(p), showTotal: (t) => `共 ${t} 个任务` }}
                  onRow={(r) => ({ onClick: () => openTask(r), style: { cursor: 'pointer' } })} />
                <Drawer title="任务详情" open={!!taskDrawer} width={760} onClose={() => setTaskDrawer(null)}
                  extra={<Button icon={<ReloadOutlined />} onClick={() => openTask(taskDrawer)}>刷新</Button>}>
                  {taskDrawer && (
                    <>
                      <Descriptions column={2} size="small" bordered>
                        <Descriptions.Item label="任务">{taskDrawer.taskId}</Descriptions.Item>
                        <Descriptions.Item label="动作">{ACTION_LABELS[taskDrawer.action]}</Descriptions.Item>
                        <Descriptions.Item label="状态"><Tag>{STATUS_LABELS[taskDrawer.status]}</Tag></Descriptions.Item>
                        <Descriptions.Item label="风险">{riskTag(taskDrawer.riskLevel)}</Descriptions.Item>
                        <Descriptions.Item label="目标">{taskDrawer.targetCount}</Descriptions.Item>
                        <Descriptions.Item label="成功">{taskDrawer.successCount}</Descriptions.Item>
                        <Descriptions.Item label="失败">{taskDrawer.failedCount}</Descriptions.Item>
                        <Descriptions.Item label="跳过">{taskDrawer.skippedCount}</Descriptions.Item>
                      </Descriptions>
                      <Table rowKey="id" style={{ marginTop: 12 }} columns={itemColumns} dataSource={items} size="small"
                        pagination={{ current: itemPage, pageSize: 20, total: itemsTotal, onChange: async (p) => {
                          setItemPage(p)
                          const res = await getAdminTaskItems(taskDrawer.taskId, { page: p, size: 20, status: undefined })
                          if (res.code === 200) { setItems(res.data?.items || []); setItemsTotal(res.data?.total || 0) }
                        } }} />
                    </>
                  )}
                </Drawer>
              </Card>
            ),
          },
          {
            key: 'templates', label: '邮件模板', children: (
              <Card variant="borderless" className="card-base">
                <Button type="primary" icon={<PlusOutlined />} style={{ marginBottom: 12 }} onClick={() => openTemplateEditor()}>新增模板</Button>
                <Table rowKey="id" columns={[
                  { title: 'Key', dataIndex: 'templateKey', key: 'templateKey' },
                  { title: '名称', dataIndex: 'name', key: 'name' },
                  { title: '主题', dataIndex: 'subject', key: 'subject', ellipsis: true },
                  { title: '变量', dataIndex: 'variables', key: 'variables', render: (v) => (v || []).map((x) => <Tag key={x}>{x}</Tag>) },
                  { title: '状态', dataIndex: 'status', key: 'status', render: (v) => <Tag color={v === 1 ? 'green' : 'default'}>{v === 1 ? '启用' : '停用'}</Tag> },
                  { title: '操作', key: 'action', render: (_, r) => (
                    <Space>
                      <Button size="small" onClick={() => openTemplateEditor(r)}>编辑</Button>
                      {!r.isSystem && <Popconfirm title="删除该模板？" onConfirm={async () => {
                        const res = await deleteAdminTemplate(r.id)
                        if (res.code === 200) { message.success('已删除'); fetchTemplates() } else message.error(res.message)
                      }}><Button size="small" danger icon={<DeleteOutlined />}>删除</Button></Popconfirm>}
                    </Space>
                  ) },
                ]} dataSource={templates} />
              </Card>
            ),
          },
          {
            key: 'permissions', label: '权限', children: (
              <Card variant="borderless" className="card-base" title="管理员工具级权限">
                <Alert type="info" showIcon style={{ marginBottom: 12 }}
                  message="未显式配置的管理员默认拥有全部权限；保存后以勾选为准。不能移除自己的「管理管理员权限」。" />
                {admins.map((a) => (
                  <Card key={a.adminId} size="small" style={{ marginBottom: 12 }}
                    title={`#${a.adminId} ${a.username} ${a.configured ? '' : '（默认全权限）'}`}
                    extra={<Button size="small" type="primary" disabled={savingAdmin === a.adminId} onClick={async () => {
                      setSavingAdmin(a.adminId)
                      try {
                        const res = await updateAdminPermissions(a.adminId, permissionMap[a.adminId] || [])
                        if (res.code === 200) { message.success('已保存'); fetchAdmins() } else message.error(res.message)
                      } catch (e) { message.error(extractErrorMessage(e)) } finally { setSavingAdmin(null) }
                    }}>保存</Button>}>
                    <Space wrap>
                      {Object.entries(PERMISSION_LABELS).map(([key, label]) => (
                        <Checkbox key={key} checked={(permissionMap[a.adminId] || []).includes(key)}
                          onChange={(e) => setPermissionMap((prev) => ({
                            ...prev,
                            [a.adminId]: e.target.checked
                              ? [...(prev[a.adminId] || []), key]
                              : (prev[a.adminId] || []).filter((k) => k !== key),
                          }))}>
                          {label}
                        </Checkbox>
                      ))}
                    </Space>
                  </Card>
                ))}
              </Card>
            ),
          },
          {
            key: 'audit', label: '操作日志', children: (
              <Card variant="borderless" className="card-base">
                <Button icon={<ReloadOutlined />} style={{ marginBottom: 12 }} onClick={() => fetchLogs()}>刷新</Button>
                <Table rowKey="id" columns={[
                  { title: '时间', dataIndex: 'createdAt', key: 'createdAt', render: (v) => v ? new Date(v).toLocaleString() : '-' },
                  { title: '动作', dataIndex: 'action', key: 'action' },
                  { title: '阶段', dataIndex: 'phase', key: 'phase' },
                  { title: '目标', dataIndex: 'targetCount', key: 'targetCount' },
                  { title: '成功', dataIndex: 'successCount', key: 'successCount' },
                  { title: '失败', dataIndex: 'failedCount', key: 'failedCount' },
                  { title: '跳过', dataIndex: 'skippedCount', key: 'skippedCount' },
                  { title: '摘要', dataIndex: 'detail', key: 'detail', render: (v) => v ? JSON.stringify(v) : '-', ellipsis: true },
                ]} dataSource={logs}
                  pagination={{ current: logPage, pageSize: 20, total: logTotal, onChange: (p) => fetchLogs(p) }} />
              </Card>
            ),
          },
        ]}
      />
    </AnimatedRoute>
  )
}
