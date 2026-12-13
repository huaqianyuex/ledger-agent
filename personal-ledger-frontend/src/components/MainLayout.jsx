import { useState, useEffect, useMemo, useRef } from 'react'
import { Menu, Avatar, Dropdown, Button, Typography, Modal, Form, Input, Select, InputNumber, DatePicker, Tabs, App as AntdApp } from 'antd'
import {
  BookOutlined,
  AppstoreOutlined,
  UserOutlined,
  LogoutOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  WalletOutlined,
  LockOutlined,
  SafetyOutlined,
  TeamOutlined,
  FileTextOutlined,
  QuestionCircleOutlined,
  RobotOutlined,
  SettingOutlined,
  PlusCircleOutlined,
  LineChartOutlined,
  PieChartOutlined,
  BarChartOutlined,
  ArrowUpOutlined,
  ArrowDownOutlined,
  CrownOutlined,
  TransactionOutlined,
  DatabaseOutlined,
  IdcardOutlined,
} from '@ant-design/icons'
import { Outlet, useNavigate, useLocation } from 'react-router-dom'
import { useAuth } from '../context/AuthContext'
import { useLedger } from '../context/LedgerContext'
import LedgerSwitcher from './LedgerSwitcher'
import { getCategoryList } from '../api/category'
import { getMyPermissions } from '../api/adminAssistant'
import { addRecord } from '../api/record'
import useMediaQuery from '../hooks/useMediaQuery'
import CommandPalette from './CommandPalette'
import dayjs from 'dayjs'

const { Text } = Typography

/* 菜单顺序与文案对齐原型侧边栏（UserSidebar / AdminSidebar） */
const menuItems = [
  { key: '/dashboard',  icon: <LineChartOutlined />, label: '仪表盘' },
  { key: '/records',    icon: <BookOutlined />,      label: '收支记录' },
  { key: '/categories', icon: <AppstoreOutlined />,  label: '分类管理' },
  { key: '/budgets',    icon: <PieChartOutlined />,  label: '预算' },
  { key: '/annual-report', icon: <BarChartOutlined />, label: '年度报告' },
  { key: '/membership', icon: <CrownOutlined />,     label: '会员中心' },
  { key: '/ledgers',    icon: <TeamOutlined />,      label: '家庭账本' },
  { key: '/ai-chat',   icon: <RobotOutlined />,     label: 'AI 记账助手' },
]

const adminMenuItems = [
  { key: '/admin/dashboard', icon: <SafetyOutlined />,        label: '管理后台首页' },
  { key: '/admin/users',     icon: <TeamOutlined />,          label: '用户管理' },
  { key: '/admin/assistant', icon: <RobotOutlined />,         label: '管理助手' },
  { key: '/admin/records',   icon: <FileTextOutlined />,      label: '全部账单' },
  { key: '/admin/recharges', icon: <TransactionOutlined />,   label: '充值记录' },
  { key: '/admin/profiles',  icon: <IdcardOutlined />,        label: '档案' },
  { key: '/admin/membership', icon: <CrownOutlined />,        label: '会员管理' },
  { key: '/admin/faq',       icon: <QuestionCircleOutlined />, label: 'FAQ 管理' },
  { key: '/admin/kb',        icon: <DatabaseOutlined />,      label: '知识库' },
]

const breadcrumbMap = {
  '/dashboard':         '仪表盘',
  '/budgets':           '预算',
  '/annual-report':     '年度报告',
  '/records':           '收支记录',
  '/categories':        '分类管理',
  '/settings/profile':  '设置',
  '/settings/password': '设置',
  '/ai-chat':           'AI 记账助手',
  '/membership':        '会员中心',
  '/ledgers':           '家庭账本',
  '/admin/dashboard':   '管理后台首页',
  '/admin/users':       '用户管理',
  '/admin/assistant':   '管理助手',
  '/admin/records':     '全部账单',
  '/admin/faq':         'FAQ 管理',
  '/admin/kb':          '知识库',
  '/admin/profiles':    '档案',
  '/admin/membership':  '会员管理',
  '/admin/recharges':   '充值记录',
}

export default function MainLayout() {
  const [collapsed, setCollapsed]     = useState(false)
  const [drawerOpen, setDrawerOpen]   = useState(false)
  const isMobile                      = useMediaQuery('(max-width: 767px)')
  const isMidWidth                    = useMediaQuery('(min-width: 768px) and (max-width: 1279px)')
  const [addModalOpen, setAddModalOpen] = useState(false)
  const [paletteOpen, setPaletteOpen] = useState(false)
  const [categories, setCategories]   = useState([])
  const [form]                        = Form.useForm()
  const [addLoading, setAddLoading]   = useState(false)
  const [quickType, setQuickType]     = useState('0')
  const [assistantEnabled, setAssistantEnabled] = useState(true)
  const navigate                      = useNavigate()
  const location                      = useLocation()
  const { user, fetchUserInfo, logout } = useAuth()
  const userId = user?.id
  const { activeLedgerId, activeLedger, refresh: refreshLedgers } = useLedger()
  const { message }                   = AntdApp.useApp()

  // 管理员的功能范围是管理后台，不参与记账与对话（权限矩阵见 utils/auth.py）
  const isAdmin = user?.role === 1

  // StrictMode dev-only double-mount guard: 避免 StrictMode 下 remount 重复请求
  const fetchedInfoRef = useRef(false)

  useEffect(() => {
    // 等登录态就绪再判断：管理员无记账功能，拉分类列表会被后端 403，直接跳过。
    // 依赖 userId 而不是整个 user 对象：fetchUserInfo 每次都会 setUser 一个新对象，
    // 用对象做依赖会在每次后台刷新后重复拉一次分类。
    if (!userId || isAdmin) return
    getCategoryList({ ledgerId: activeLedgerId || undefined }).then(res => {
      if (res.code === 200) setCategories(res.data)
    })
  }, [userId, isAdmin, activeLedgerId])

  useEffect(() => {
    if (!isAdmin) return
    getMyPermissions().then((res) => {
      setAssistantEnabled(res.code === 200 && Array.isArray(res.data?.permissions) && res.data.permissions.includes('assistant.use'))
    }).catch(() => setAssistantEnabled(true))
  }, [isAdmin])

  useEffect(() => { if (!isMobile) setDrawerOpen(false) }, [isMobile])

  // 三档响应式：笔电/平板宽度自动收起为 icon rail，宽屏自动展开（用户仍可手动切换）
  useEffect(() => { if (!isMobile) setCollapsed(isMidWidth) }, [isMidWidth, isMobile])

  const handleQuickAdd = async () => {
    try {
      const values = await form.validateFields()
      setAddLoading(true)
      const res = await addRecord({
        ...values,
        recordDate: values.recordDate.format('YYYY-MM-DD'),
        ledgerId: activeLedgerId || undefined,
      })
      if (res.code === 200) {
        message.success('记账成功')
        setAddModalOpen(false)
        form.resetFields()
        setQuickType('0')
        window.dispatchEvent(new CustomEvent('record-added'))
        refreshLedgers()
      } else {
        message.error(res.message)
      }
    } catch { /* validation */ } finally { setAddLoading(false) }
  }

  useEffect(() => {
    // 只做兜底：登录态已由 AuthProvider 启动恢复 / Login 登录后拉取覆盖，
    // user 已存在时再刷一次纯属重复请求（历史上还会和守卫的 loading 互相触发，
    // 形成「卸载→重挂→再请求」的死循环）。ref 依然防 StrictMode 双执行。
    if (fetchedInfoRef.current || user) return
    fetchedInfoRef.current = true
    fetchUserInfo()
  }, [user, fetchUserInfo])

  const handleLogout = () => { logout(); navigate('/login', { replace: true }) }

  const userMenuItems = [
    { key: 'info',     icon: <UserOutlined />,   label: '个人信息', onClick: () => navigate('/settings/profile') },
    { key: 'password', icon: <LockOutlined />,   label: '修改密码', onClick: () => navigate('/settings/password') },
    { type: 'divider' },
    { key: 'logout',   icon: <LogoutOutlined />, label: '退出登录', onClick: handleLogout },
  ]

  const allMenuItems = useMemo(() => {
    // 管理员只看到管理菜单：记账 / 分类 / AI 助手 / 会员中心对管理员均不可用（后端 403）
    if (isAdmin) return assistantEnabled ? adminMenuItems : adminMenuItems.filter((m) => m.key !== '/admin/assistant')
    return menuItems
  }, [isAdmin, assistantEnabled])

  const currentPageTitle = useMemo(() => breadcrumbMap[location.pathname] || '', [location.pathname])
  const quickCategories  = categories.filter(c => c.type === Number(quickType))

  useEffect(() => {
    const onKey = (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        setPaletteOpen(o => !o)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const paletteCommands = useMemo(() => {
    const navCmds = (isAdmin ? adminMenuItems : menuItems)
      .map(m => ({ key: m.key, label: m.label, icon: m.icon, hint: '跳转', run: () => navigate(m.key) }))
    const baseCmds = [
      { key: '/settings/profile', label: '设置', icon: <SettingOutlined />, hint: '跳转', run: () => navigate('/settings/profile') },
      ...navCmds,
    ]
    // 「快速记账」是用户侧功能，管理员不提供该入口
    if (isAdmin) return baseCmds
    return [
      { key: 'quick-add', label: '快速记账', icon: <PlusCircleOutlined />, hint: '操作', run: () => setAddModalOpen(true) },
      ...baseCmds,
    ]
  }, [isAdmin])

  /* ── Mobile Overlay ── */
  const mobileDrawer = drawerOpen && isMobile && (
    <>
      {/* Backdrop —— 遮罩配色/模糊度由 .overlay-mask 统一提供 */}
      <div
        className="overlay-mask"
        aria-hidden="true"
        onClick={() => setDrawerOpen(false)}
        style={{ zIndex: 'var(--z-overlay)' }}
      />
      {/* Sidebar Panel */}
      <nav style={{
        position: 'fixed', top: 0, left: 0, bottom: 0,
        width: 260,
        background: 'var(--color-surface)',
        borderRight: '1px solid var(--color-border)',
        boxShadow: 'var(--shadow-xl)',
        zIndex: 'calc(var(--z-overlay) + 1)',
        display: 'flex', flexDirection: 'column',
        transform: 'translateX(0)',
        transition: 'transform var(--transition-slow)',
      }}>
        {sidebarInner(true)}
      </nav>
    </>
  )

  function sidebarInner(isMobilePanel = false) {
    const logoHidden = !isMobilePanel && collapsed
    return (
      <>
        {/* Logo —— 底边为主色实线（原型侧边栏 Logo 区 border-b-primary） */}
        <div style={{
          height: 'var(--header-height)',
          display: 'flex',
          alignItems: 'center',
          gap: 10,
          padding: logoHidden ? '0 18px' : '0 20px',
          borderBottom: '1px solid var(--color-primary)',
          flexShrink: 0,
          justifyContent: logoHidden ? 'center' : 'flex-start',
          transition: 'padding var(--transition-slow)',
        }}>
          <div
            className="gradient-icon gradient-icon--primary"
            style={{ width: 36, height: 36, borderRadius: 'var(--radius-md)', flexShrink: 0 }}
          >
            <WalletOutlined style={{ fontSize: 'var(--font-size-lg)', color: 'var(--color-text-inverse)' }} />
          </div>
          {!logoHidden && (
            <div style={{ overflow: 'hidden', flex: 1 }}>
              <Text style={{
                fontSize: 'var(--font-size-md)',
                fontWeight: 'var(--font-weight-bold)',
                color: 'var(--color-text)',
                letterSpacing: '0.3px',
                whiteSpace: 'nowrap',
                display: 'block',
              }}>
                记账本
              </Text>
              <Text style={{ fontSize: 'var(--font-size-xs)', color: 'var(--color-text-tertiary)', whiteSpace: 'nowrap' }}>
                Personal Ledger
              </Text>
            </div>
          )}
        </div>

        {/* CTA Button —— 记账入口，仅普通用户可见 */}
        {!isAdmin && (
          <div style={{ padding: logoHidden ? '12px 8px 6px' : '12px 12px 6px' }}>
            <Button
              type="primary"
              icon={<PlusCircleOutlined />}
              block
              aria-label="快速记账"
              onClick={() => { setAddModalOpen(true); if (isMobilePanel) setDrawerOpen(false) }}
              style={{
                height: 36,
                /* 收起态只隐藏文案即可（下方已条件渲染），
                   不能再靠 fontSize: 0 隐藏 —— 图标字号继承自按钮，
                   会被一起清零，rail 里只剩一个空的色块。 */
                fontSize: 'var(--font-size-base)',
                fontWeight: 'var(--font-weight-semibold)',
                borderRadius: 'var(--radius-md)',
                boxShadow: 'var(--shadow-primary)',
                transition: 'all var(--transition-base)',
                paddingInline: logoHidden ? 0 : undefined,
              }}
            >
              {!logoHidden && '快速记账'}
            </Button>
          </div>
        )}

        {/* Nav Menu */}
        <div style={{ flex: 1, overflow: 'auto', paddingBottom: 12 }}>
          <Menu
            theme="light"
            mode="inline"
            selectedKeys={[location.pathname]}
            items={allMenuItems}
            inlineCollapsed={!isMobilePanel && collapsed}
            style={{ borderRight: 0, padding: '4px 8px' }}
            onClick={({ key }) => { navigate(key); if (isMobilePanel) setDrawerOpen(false) }}
          />
        </div>

        {/* User entry at bottom — the single user/menu affordance (visible when collapsed too) */}
        <Dropdown menu={{ items: userMenuItems }} placement="topLeft" trigger={['click']}>
          <div
            role="button"
            tabIndex={0}
            onKeyDown={e => { if (e.key === 'Enter') e.currentTarget.click() }}
            style={{
              padding: logoHidden ? '12px 0' : '12px 16px',
              borderTop: '1px solid var(--color-border)',
              display: 'flex',
              alignItems: 'center',
              gap: 10,
              justifyContent: logoHidden ? 'center' : 'flex-start',
              cursor: 'pointer',
              transition: 'background-color var(--transition-fast)',
            }}
            onMouseEnter={e => { e.currentTarget.style.backgroundColor = 'var(--color-bg-subtle)' }}
            onMouseLeave={e => { e.currentTarget.style.backgroundColor = '' }}
          >
            <Avatar
              key={user?.avatar || 'default-avatar'}
              size={32}
              src={user?.avatar}
              icon={<UserOutlined />}
              style={{ backgroundColor: 'var(--color-primary)', flexShrink: 0 }}
            />
            {!logoHidden && (
              <div style={{ minWidth: 0, flex: 1 }}>
                <Text style={{
                  fontSize: 'var(--font-size-sm)',
                  fontWeight: 'var(--font-weight-semibold)',
                  color: 'var(--color-text)',
                  display: 'block',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                }}>
                  {user?.username || '加载中...'}
                </Text>
                <Text style={{ fontSize: 'var(--font-size-xs)', color: 'var(--color-text-tertiary)' }}>
                  {user?.role === 1 ? '管理员' : '普通用户'}
                </Text>
              </div>
            )}
          </div>
        </Dropdown>

        {/* 原型口径：侧边栏底部独立「退出登录」按钮。
            原型管理端底部为「返回用户端」，但本项目守卫（RegularUserRoute）
            会把管理员弹回管理后台，该按钮无有效落点，不复刻。 */}
        <button
          type="button"
          onClick={handleLogout}
          style={{
            width: '100%',
            borderTop: '1px solid var(--color-border)',
            padding: 'var(--space-md) var(--space-lg)',
            background: 'transparent',
            borderLeft: 'none',
            borderRight: 'none',
            borderBottom: 'none',
            display: 'flex',
            alignItems: 'center',
            gap: 10,
            fontSize: 'var(--font-size-sm)',
            fontWeight: 'var(--font-weight-medium)',
            color: 'var(--color-text-secondary)',
            cursor: 'pointer',
            transition: 'background-color var(--transition-fast), color var(--transition-fast)',
          }}
          onMouseEnter={e => { e.currentTarget.style.backgroundColor = 'var(--color-danger-bg)'; e.currentTarget.style.color = 'var(--color-danger)' }}
          onMouseLeave={e => { e.currentTarget.style.backgroundColor = 'transparent'; e.currentTarget.style.color = 'var(--color-text-secondary)' }}
        >
          <LogoutOutlined style={{ fontSize: 16 }} />
          {!logoHidden && '退出登录'}
        </button>
      </>
    )
  }

  return (
    /* ── App Shell: full-height flex row ── */
    <div style={{ display: 'flex', minHeight: '100vh', background: 'var(--color-bg)' }}>

      {/* ── Desktop Sidebar ── */}
      {!isMobile && (
        <aside style={{
          width: collapsed ? 'var(--sider-collapsed-width)' : 'var(--sider-width)',
          flexShrink: 0,
          background: 'var(--color-surface)',
          borderRight: '1px solid var(--color-border)',
          display: 'flex',
          flexDirection: 'column',
          transition: 'width var(--transition-slow)',
          position: 'sticky',
          top: 0,
          height: '100vh',
          overflow: 'hidden',
        }}>
          {sidebarInner(false)}
        </aside>
      )}

      {/* ── Mobile Sidebar Overlay ── */}
      {mobileDrawer}

      {/* ── Main Column: Header + Content ── */}
      <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column' }}>

        {/* ── Sticky Top Header ── */}
        <header style={{
          height: 'var(--header-height)',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          padding: isMobile ? '0 var(--space-base)' : '0 var(--space-xl)',
          background: 'var(--color-surface)',
          borderBottom: '1px solid var(--color-border)',
          position: 'sticky',
          top: 0,
          zIndex: 'var(--z-sticky)',
          flexShrink: 0,
          gap: 12,
        }}>
          {/* Left: toggle (+ mobile page title only; desktop titles live in page content) */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 12, minWidth: 0 }}>
            <Button
              type="text"
              icon={isMobile
                ? <MenuUnfoldOutlined />
                : (collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />)
              }
              onClick={() => isMobile ? setDrawerOpen(true) : setCollapsed(!collapsed)}
              aria-label={isMobile ? '打开导航菜单' : (collapsed ? '展开侧边栏' : '收起侧边栏')}
              style={{ fontSize: 'var(--font-size-lg)', flexShrink: 0 }}
            />
            {isMobile && currentPageTitle && (
              <Text style={{
                fontSize: 'var(--font-size-md)',
                fontWeight: 'var(--font-weight-semibold)',
                color: 'var(--color-text)',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
              }}>
                {currentPageTitle}
              </Text>
            )}
          </div>
          {!isAdmin && (
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
              <LedgerSwitcher />
            </div>
          )}
        </header>

        {/* ── Scrollable Content Area ── */}
        <main style={{
          flex: 1,
          padding: isMobile
            ? 'var(--space-base) var(--space-base) var(--space-2xl)'
            : 'var(--space-xl)',
          maxWidth: 'calc(var(--content-max-width) + 48px)',
          width: '100%',
          margin: '0 auto',
          boxSizing: 'border-box',
        }}>
          <Outlet />
        </main>
      </div>

      {/* ── Mobile FAB —— 记账入口，仅普通用户可见 ── */}
      {isMobile && !isAdmin && (
        <button
          className="fab"
          onClick={() => setAddModalOpen(true)}
          aria-label="快速记账"
        >
          <PlusCircleOutlined style={{ fontSize: 'var(--font-size-2xl)', color: 'var(--color-text-inverse)' }} />
        </button>
      )}

      {/* ── Command Palette (⌘K / Ctrl+K) ── */}
      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        commands={paletteCommands}
      />

      {/* ── Quick-Add Modal —— 记账入口，仅普通用户可见 ── */}
      {!isAdmin && (
        <Modal
          title="快速记账"
          open={addModalOpen}
          onOk={handleQuickAdd}
          onCancel={() => { setAddModalOpen(false); form.resetFields(); setQuickType('0') }}
          confirmLoading={addLoading}
          okText="保存"
          cancelText="取消"
          width={480}
          styles={{ body: { paddingTop: 'var(--space-sm)' } }}
        >
          <Tabs
            activeKey={quickType}
            onChange={k => { setQuickType(k); form.setFieldValue('categoryId', undefined) }}
            items={[
              { key: '0', label: <span><ArrowUpOutlined style={{ color: 'var(--color-expense)' }} /> 支出</span> },
              { key: '1', label: <span><ArrowDownOutlined style={{ color: 'var(--color-income)' }} /> 收入</span> },
            ]}
            style={{ marginBottom: 'var(--space-sm)' }}
          />
          <Form form={form} layout="vertical" initialValues={{ recordDate: dayjs() }}>
            <Form.Item name="categoryId" label="分类" rules={[{ required: true, message: '请选择分类' }]}>
              <Select placeholder="选择分类">
                {quickCategories.map(c => <Select.Option key={c.id} value={c.id}>{c.name}</Select.Option>)}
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
      )}
    </div>
  )
}
