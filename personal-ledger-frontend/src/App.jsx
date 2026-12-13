import './styles/design-tokens.css'
import { HashRouter, Routes, Route, Navigate } from 'react-router-dom'
import { ConfigProvider, App as AntdApp } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { AuthProvider, useAuth } from './context/AuthContext'
import { LedgerProvider } from './context/LedgerContext'
import { antdTheme } from './theme/antdTheme'
import MainLayout from './components/MainLayout'
import AuthRoute from './components/guards/AuthRoute'
import AdminRoute from './components/guards/AdminRoute'
import RegularUserRoute from './components/guards/RegularUserRoute'
import Login from './pages/auth/Login'
import Register from './pages/auth/Register'
import Dashboard from './pages/Dashboard'
import AnnualReport from './pages/AnnualReport'
import Records from './pages/Records'
import Categories from './pages/Categories'
import Budgets from './pages/Budgets'
import UserInfo from './pages/UserInfo'
import ChangePassword from './pages/ChangePassword'
import Membership from './pages/Membership'
import Ledgers from './pages/Ledgers'
import AiChatPage from './pages/AiChat'
import SettingsLayout from './pages/settings/SettingsLayout'
import AdminDashboard from './pages/admin/AdminDashboard'
import AdminUsers from './pages/admin/AdminUsers'
import AdminRecords from './pages/admin/AdminRecords'
import AdminFaq from './pages/admin/AdminFaq'
import AdminMembership from './pages/admin/AdminMembership'
import AdminRecharges from './pages/admin/AdminRecharges'
import AdminKnowledgeBase from './pages/admin/AdminKnowledgeBase'
import AdminProfiles from './pages/admin/AdminProfiles'
import AdminAssistant from './pages/admin/AdminAssistant'

/** 首页落地：管理员进管理后台，普通用户进账单页 */
function HomeRedirect() {
  const { user, loading } = useAuth()
  if (loading) return null
  return <Navigate to={user?.role === 1 ? '/admin/dashboard' : '/records'} replace />
}

function AppContent() {
  return (
    <Routes>
      <Route path="/login" element={<Login />} />
      <Route path="/register" element={<Register />} />
      <Route path="/" element={
        <AuthRoute>
          <MainLayout />
        </AuthRoute>
      }>
        <Route index element={<HomeRedirect />} />
        <Route path="dashboard" element={<RegularUserRoute><Dashboard /></RegularUserRoute>} />
        <Route path="annual-report" element={<RegularUserRoute><AnnualReport /></RegularUserRoute>} />
        <Route path="records" element={<RegularUserRoute><Records /></RegularUserRoute>} />
        <Route path="categories" element={<RegularUserRoute><Categories /></RegularUserRoute>} />
        <Route path="budgets" element={<RegularUserRoute><Budgets /></RegularUserRoute>} />
        <Route path="settings" element={<SettingsLayout />}>
          <Route index element={<Navigate to="profile" replace />} />
          <Route path="profile" element={<UserInfo />} />
          <Route path="password" element={<ChangePassword />} />
        </Route>
        <Route path="user-info" element={<Navigate to="/settings/profile" replace />} />
        <Route path="change-password" element={<Navigate to="/settings/password" replace />} />
        <Route path="admin/dashboard" element={<AdminRoute><AdminDashboard /></AdminRoute>} />
        <Route path="admin/users" element={<AdminRoute><AdminUsers /></AdminRoute>} />
        <Route path="admin/assistant" element={<AdminRoute><AdminAssistant /></AdminRoute>} />
        <Route path="admin/records" element={<AdminRoute><AdminRecords /></AdminRoute>} />
        <Route path="admin/faq" element={<AdminRoute><AdminFaq /></AdminRoute>} />
        <Route path="admin/kb" element={<AdminRoute><AdminKnowledgeBase /></AdminRoute>} />
        <Route path="admin/profiles" element={<AdminRoute><AdminProfiles /></AdminRoute>} />
        <Route path="ai-chat" element={<RegularUserRoute><AiChatPage /></RegularUserRoute>} />
        <Route path="membership" element={<RegularUserRoute><Membership /></RegularUserRoute>} />
        <Route path="ledgers" element={<RegularUserRoute><Ledgers /></RegularUserRoute>} />
        <Route path="admin/membership" element={<AdminRoute><AdminMembership /></AdminRoute>} />
        <Route path="admin/recharges" element={<AdminRoute><AdminRecharges /></AdminRoute>} />
      </Route>
    </Routes>
  )
}

export default function App() {
  return (
    <ConfigProvider locale={zhCN} theme={antdTheme}>
      <AntdApp>
        <AuthProvider>
          <LedgerProvider>
            <HashRouter>
              <AppContent />
            </HashRouter>
          </LedgerProvider>
        </AuthProvider>
      </AntdApp>
    </ConfigProvider>
  )
}
