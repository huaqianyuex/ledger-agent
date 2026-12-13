import { useEffect, useMemo, useState } from 'react'
import {
  App as AntdApp, Button, Card, Empty, Form, Input, List, Modal,
  Popconfirm, Select, Space, Tabs, Tag, Typography,
} from 'antd'
import { PlusOutlined, TeamOutlined, CopyOutlined, DeleteOutlined, LogoutOutlined } from '@ant-design/icons'
import dayjs from 'dayjs'
import {
  acceptInvite, approveInvite, changeMemberRole, createInvite, createLedger,
  dissolveLedger, getLedger, getMembers, getMyInvites, leaveLedger,
  listInvites, rejectInvite, regenerateInvite, removeMember,
  revokeInvite, transferOwner, updateLedger,
} from '../api/ledger'
import { useLedger } from '../context/LedgerContext'
import { AnimatedRoute, EmptyState, ErrorState, PageHeader, SkeletonCard } from '../components/ui'
import { extractErrorMessage } from '../utils/error'

const { Text, Paragraph } = Typography
const ROLE_LABEL = { 1: 'Owner', 2: '管理员', 3: '成员' }
const INVITE_STATUS = { 0: '有效', 1: '待审批', 2: '已使用', 3: '已撤销', 4: '已过期', 5: '已拒绝' }

function monthOptions() {
  const now = dayjs()
  return Array.from({ length: 12 }, (_, i) => {
    const d = now.subtract(i, 'month')
    return { value: d.format('YYYY-MM'), label: d.format('YYYY年M月') }
  })
}

export default function Ledgers() {
  const { ledgers, activeLedgerId, switchLedger, refresh, loading } = useLedger()
  const { message, modal } = AntdApp.useApp()
  const [error, setError] = useState(null)
  const [createOpen, setCreateOpen] = useState(false)
  const [acceptOpen, setAcceptOpen] = useState(false)
  const [manageLedger, setManageLedger] = useState(null)
  const [members, setMembers] = useState([])
  const [invites, setInvites] = useState([])
  const [myInvites, setMyInvites] = useState([])
  const [manageLoading, setManageLoading] = useState(false)
  const [transferOpen, setTransferOpen] = useState(false)
  const [createForm] = Form.useForm()
  const [acceptForm] = Form.useForm()
  const [renameForm] = Form.useForm()
  const [transferForm] = Form.useForm()

  const families = useMemo(() => ledgers.filter((x) => x.type === 'family'), [ledgers])
  const options = useMemo(monthOptions, [])

  const loadMyInvites = async () => {
    try {
      const res = await getMyInvites()
      if (res.code === 200) setMyInvites(res.data || [])
    } catch { /* 非主流程，忽略 */ }
  }

  useEffect(() => { loadMyInvites() }, [])

  const loadManage = async (ledger) => {
    if (!ledger) return
    setManageLoading(true)
    try {
      const [detailRes, membersRes, invitesRes] = await Promise.all([
        getLedger(ledger.id), getMembers(ledger.id), listInvites(ledger.id),
      ])
      if (detailRes.code === 200) {
        setManageLedger(detailRes.data)
        renameForm.setFieldsValue({ name: detailRes.data.name })
      }
      if (membersRes.code === 200) setMembers(membersRes.data || [])
      if (invitesRes.code === 200) setInvites(invitesRes.data || [])
    } catch (e) {
      message.error(extractErrorMessage(e))
    } finally {
      setManageLoading(false)
    }
  }

  const openManage = (ledger) => {
    setManageLedger(ledger)
    setMembers([])
    setInvites([])
    loadManage(ledger)
  }

  const handleCreate = async () => {
    try {
      const values = await createForm.validateFields()
      const res = await createLedger({
        name: values.name,
        copyMonths: values.copyMonths || [],
        clientRequestId: (globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(16).slice(2)}`),
      })
      if (res.code === 200) {
        message.success(`家庭账本已创建，复制 ${res.data.copiedRecordCount} 条账单`)
        setCreateOpen(false)
        createForm.resetFields()
        await refresh()
        switchLedger(res.data.id)
      } else message.error(res.message)
    } catch (e) {
      if (!e?.errorFields) message.error(extractErrorMessage(e))
    }
  }

  const handleAccept = async () => {
    try {
      const values = await acceptForm.validateFields()
      const res = await acceptInvite(values.code)
      if (res.code === 200) {
        message.success(res.message || '已提交审批')
        setAcceptOpen(false)
        acceptForm.resetFields()
        loadMyInvites()
      } else message.error(res.message)
    } catch (e) {
      if (!e?.errorFields) message.error(extractErrorMessage(e))
    }
  }

  const handleInvite = async () => {
    if (!manageLedger) return
    try {
      const res = await createInvite(manageLedger.id)
      if (res.code === 200) {
        modal.info({
          title: '邀请码已创建',
          content: (
            <div>
              <Paragraph copyable={{ text: res.data.code }} style={{ fontSize: 20 }}>
                {res.data.code}
              </Paragraph>
              <Text type="secondary">邀请码 7 天内有效；可在邀请列表重新生成并查看，旧码会失效。</Text>
            </div>
          ),
        })
        loadManage(manageLedger)
      } else message.error(res.message)
    } catch (e) { message.error(extractErrorMessage(e)) }
  }

  const handleRegenerateInvite = async (invite) => {
    if (!manageLedger) return
    try {
      const res = await regenerateInvite(manageLedger.id, invite.id)
      if (res.code === 200) {
        try { await navigator.clipboard.writeText(res.data.code) } catch { /* 浏览器不允许时仍可手动复制 */ }
        modal.info({
          title: '新邀请码',
          content: (
            <div>
              <Paragraph copyable={{ text: res.data.code }} style={{ fontSize: 20 }}>
                {res.data.code}
              </Paragraph>
              <Text type="secondary">旧邀请码已失效，新邀请码 7 天内有效。</Text>
            </div>
          ),
        })
        loadManage(manageLedger)
      } else message.error(res.message)
    } catch (e) { message.error(extractErrorMessage(e)) }
  }

  const handleRename = async () => {
    try {
      const values = await renameForm.validateFields()
      const res = await updateLedger(manageLedger.id, values)
      if (res.code === 200) {
        message.success('名称已更新')
        setManageLedger((prev) => ({ ...prev, ...values }))
        refresh()
      } else message.error(res.message)
    } catch (e) { message.error(extractErrorMessage(e)) }
  }

  const handleTransfer = async () => {
    try {
      const values = await transferForm.validateFields()
      const res = await transferOwner(manageLedger.id, values.targetUserId)
      if (res.code === 200) {
        message.success('Owner 已转让')
        setTransferOpen(false)
        transferForm.resetFields()
        loadManage(manageLedger)
        refresh()
      } else message.error(res.message)
    } catch (e) { message.error(extractErrorMessage(e)) }
  }

  const canManage = (ledger) => ledger?.role === 1 || ledger?.role === 2
  const isOwner = (ledger) => ledger?.role === 1

  if (loading && !ledgers.length) {
    return <AnimatedRoute><PageHeader title="家庭账本" /><SkeletonCard type="table" rows={5} /></AnimatedRoute>
  }
  if (error) {
    return <AnimatedRoute><PageHeader title="家庭账本" /><ErrorState description={error} /></AnimatedRoute>
  }

  return (
    <AnimatedRoute>
      <PageHeader
        title="家庭账本"
        action={[
          <Button key="accept" onClick={() => setAcceptOpen(true)}>使用邀请码</Button>,
          <Button key="create" type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>创建家庭</Button>,
        ]}
      />

      {myInvites.length > 0 && (
        <Card title="我的邀请申请" size="small" style={{ marginBottom: 16 }}>
          <List
            dataSource={myInvites}
            renderItem={(item) => (
              <List.Item>
                <Space><Tag>{INVITE_STATUS[item.status] || '未知'}</Tag><Text>{item.codePrefix}…</Text></Space>
              </List.Item>
            )}
          />
        </Card>
      )}

      {families.length === 0 ? (
        <EmptyState
          icon={<TeamOutlined />}
          title="还没有家庭账本"
          description="创建家庭后，可邀请家人共同记账、查看家庭统计与预算。"
          action={<Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>创建家庭</Button>}
        />
      ) : (
        <List
          grid={{ gutter: 16, xs: 1, sm: 2, lg: 3 }}
          dataSource={families}
          renderItem={(ledger) => (
            <List.Item>
              <Card
                hoverable
                style={ledger.id === activeLedgerId ? { borderColor: 'var(--color-primary)' } : undefined}
                actions={[
                  <Button key="switch" type="link" onClick={() => switchLedger(ledger.id)}>
                    {ledger.id === activeLedgerId ? '当前账本' : '切换'}
                  </Button>,
                  <Button key="manage" type="link" onClick={() => openManage(ledger)}>管理</Button>,
                ]}
              >
                <Space align="start" style={{ width: '100%', justifyContent: 'space-between' }}>
                  <div>
                    <Text strong style={{ fontSize: 18 }}>{ledger.name}</Text>
                    <div style={{ marginTop: 8 }}><Tag color="blue">{ROLE_LABEL[ledger.role]}</Tag></div>
                  </div>
                  <TeamOutlined style={{ fontSize: 28, color: 'var(--color-primary)' }} />
                </Space>
              </Card>
            </List.Item>
          )}
        />
      )}

      <Modal title="创建家庭账本" open={createOpen} onCancel={() => setCreateOpen(false)} onOk={handleCreate} okText="创建">
        <Form form={createForm} layout="vertical" initialValues={{ copyMonths: [] }}>
          <Form.Item name="name" label="家庭名称" rules={[{ required: true, message: '请输入家庭名称' }]}>
            <Input maxLength={50} placeholder="例如：我们家" />
          </Form.Item>
          <Form.Item name="copyMonths" label="复制个人账单（可选）" extra="只复制所选月份的有效账单，个人自定义分类会克隆为家庭分类。">
            <Select mode="multiple" options={options} placeholder="选择要复制的月份" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal title="使用邀请码" open={acceptOpen} onCancel={() => setAcceptOpen(false)} onOk={handleAccept} okText="提交申请">
        <Form form={acceptForm} layout="vertical">
          <Form.Item name="code" label="邀请码" rules={[{ required: true, message: '请输入邀请码' }]}>
            <Input maxLength={32} placeholder="输入 8 位邀请码" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={manageLedger ? `管理 · ${manageLedger.name}` : '家庭管理'}
        open={!!manageLedger}
        onCancel={() => setManageLedger(null)}
        footer={null}
        width={720}
      >
        {manageLoading ? <SkeletonCard type="table" rows={5} /> : (
          <>
            <Space style={{ marginBottom: 16, width: '100%', justifyContent: 'space-between' }} wrap>
              <Form form={renameForm} layout="inline" onFinish={handleRename}>
                <Form.Item name="name" rules={[{ required: true, message: '请输入名称' }]}>
                  <Input maxLength={50} />
                </Form.Item>
                <Button htmlType="submit" disabled={!canManage(manageLedger)}>保存名称</Button>
              </Form>
              <Space wrap>
                {canManage(manageLedger) && <Button icon={<CopyOutlined />} onClick={handleInvite}>创建邀请码</Button>}
                {isOwner(manageLedger) && <Button onClick={() => setTransferOpen(true)}>转让 Owner</Button>}
                <Popconfirm title="确定退出家庭？共享记录会保留。" onConfirm={async () => {
                  const res = await leaveLedger(manageLedger.id)
                  if (res.code === 200) { message.success('已退出'); setManageLedger(null); refresh() }
                }}>
                  <Button danger icon={<LogoutOutlined />}>退出</Button>
                </Popconfirm>
                {isOwner(manageLedger) && (
                  <Popconfirm title="确定解散家庭？共享记录会保留但不可访问。" onConfirm={async () => {
                    const res = await dissolveLedger(manageLedger.id)
                    if (res.code === 200) { message.success('家庭已解散'); setManageLedger(null); refresh() }
                  }}>
                    <Button danger icon={<DeleteOutlined />}>解散</Button>
                  </Popconfirm>
                )}
              </Space>
            </Space>
            <Tabs items={[
              {
                key: 'members', label: '成员',
                children: (
                  <List
                    dataSource={members}
                    renderItem={(m) => (
                      <List.Item actions={canManage(manageLedger) && m.role !== 1 ? [
                        isOwner(manageLedger) && (
                          <Select
                            key="role" size="small" value={m.role} style={{ width: 90 }}
                            onChange={async (role) => {
                              const res = await changeMemberRole(manageLedger.id, m.userId, role)
                              if (res.code === 200) { message.success('角色已更新'); loadManage(manageLedger) }
                            }}
                            options={[{ value: 2, label: '管理员' }, { value: 3, label: '成员' }]}
                          />
                        ),
                        <Popconfirm key="remove" title="确定移除该成员？" onConfirm={async () => {
                          const res = await removeMember(manageLedger.id, m.userId)
                          if (res.code === 200) { message.success('成员已移除'); loadManage(manageLedger) }
                        }}>
                          <Button size="small" danger>移除</Button>
                        </Popconfirm>,
                      ].filter(Boolean) : []}
                      >
                        <List.Item.Meta
                          avatar={<div>{m.nickname || m.username}</div>}
                          title={<Space>{m.nickname || m.username}<Tag>{ROLE_LABEL[m.role]}</Tag></Space>}
                          description={m.status === 1 ? '已加入' : '已退出/移除'}
                        />
                      </List.Item>
                    )}
                  />
                ),
              },
              {
                key: 'invites', label: '邀请',
                children: invites.length ? (
                  <List
                    dataSource={invites}
                    renderItem={(invite) => (
                      <List.Item actions={canManage(manageLedger) ? [
                        invite.status === 1 && <Button key="ok" size="small" type="primary" onClick={async () => {
                          const res = await approveInvite(manageLedger.id, invite.id)
                          if (res.code === 200) { message.success('已通过'); loadManage(manageLedger); refresh() }
                        }}>通过</Button>,
                        invite.status === 1 && <Button key="no" size="small" danger onClick={async () => {
                          const res = await rejectInvite(manageLedger.id, invite.id)
                          if (res.code === 200) { message.success('已拒绝'); loadManage(manageLedger) }
                        }}>拒绝</Button>,
                        [0, 3, 4, 5].includes(invite.status) && <Button
                          key="view"
                          size="small"
                          icon={<CopyOutlined />}
                          title="将生成新邀请码，旧码立即失效"
                          onClick={() => handleRegenerateInvite(invite)}
                        >
                          {invite.status === 0 ? '查看/复制' : '重新生成'}
                        </Button>,
                        [0, 1].includes(invite.status) && <Button key="revoke" size="small" onClick={async () => {
                          const res = await revokeInvite(manageLedger.id, invite.id)
                          if (res.code === 200) { message.success('已撤销'); loadManage(manageLedger) }
                        }}>撤销</Button>,
                      ].filter(Boolean) : []}
                      >
                        <List.Item.Meta
                          title={<Space><Text code>{invite.codePrefix}…</Text><Tag>{INVITE_STATUS[invite.status]}</Tag></Space>}
                          description={`有效期至 ${dayjs(invite.expiresAt).format('YYYY-MM-DD HH:mm')}`}
                        />
                      </List.Item>
                    )}
                  />
                ) : <Empty description="暂无邀请" />,
              },
            ]} />
          </>
        )}
      </Modal>

      <Modal title="转让 Owner" open={transferOpen} onCancel={() => setTransferOpen(false)} onOk={handleTransfer} okText="确认转让">
        <Form form={transferForm} layout="vertical">
          <Form.Item name="targetUserId" label="新 Owner" rules={[{ required: true, message: '请选择成员' }]}>
            <Select
              options={members.filter((m) => m.status === 1 && m.userId !== manageLedger?.ownerId)
                .map((m) => ({ value: m.userId, label: m.nickname || m.username }))}
            />
          </Form.Item>
        </Form>
      </Modal>
    </AnimatedRoute>
  )
}
