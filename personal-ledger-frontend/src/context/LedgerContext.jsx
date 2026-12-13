import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react'
import { getLedgers } from '../api/ledger'
import { useAuth } from './AuthContext'

const LedgerContext = createContext(null)
const STORAGE_KEY = 'activeLedgerId'

export function LedgerProvider({ children }) {
  const { user } = useAuth()
  const [ledgers, setLedgers] = useState([])
  const [activeLedgerId, setActiveLedgerId] = useState(() => Number(localStorage.getItem(STORAGE_KEY) || 0))
  const [loading, setLoading] = useState(true)

  const refresh = useCallback(async () => {
    if (!localStorage.getItem('token')) {
      setLedgers([])
      setLoading(false)
      return
    }
    setLoading(true)
    try {
      const res = await getLedgers()
      if (res.code === 200) {
        const list = res.data || []
        setLedgers(list)
        setActiveLedgerId((current) => {
          const next = list.some((x) => x.id === current) ? current : 0
          localStorage.setItem(STORAGE_KEY, String(next))
          return next
        })
      }
    } catch {
      setLedgers([])
    } finally {
      setLoading(false)
    }
  }, [])

  // 等登录态就绪再拉账本列表：原来在 Provider 挂载时就 refresh，
  // 此时 login 还没写 token（或 user 还没回来），会直接 early return，
  // 登录后整个会话里账本下拉都是空的。管理员没有账本权限，跳过避免 403。
  const userId = user?.id
  const isAdmin = user?.role === 1

  useEffect(() => {
    if (!userId) {
      // 未登录 / 刚退出：清掉上一个会话残留的账本，避免下拉框短暂显示旧数据
      setLedgers([])
      setLoading(false)
      return
    }
    if (isAdmin) {
      setLoading(false)
      return
    }
    refresh()
  }, [userId, isAdmin, refresh])

  useEffect(() => {
    const onExpired = () => {
      setLedgers([])
      setActiveLedgerId(0)
      localStorage.removeItem(STORAGE_KEY)
    }
    window.addEventListener('auth-expired', onExpired)
    return () => window.removeEventListener('auth-expired', onExpired)
  }, [])

  const switchLedger = useCallback((id) => {
    const next = Number(id) || 0
    setActiveLedgerId(next)
    localStorage.setItem(STORAGE_KEY, String(next))
    window.dispatchEvent(new CustomEvent('ledger-changed', { detail: { ledgerId: next } }))
  }, [])

  const activeLedger = useMemo(
    () => ledgers.find((x) => x.id === activeLedgerId) || ledgers[0] || null,
    [ledgers, activeLedgerId],
  )

  const value = useMemo(() => ({
    ledgers,
    activeLedgerId,
    activeLedger,
    loading,
    refresh,
    switchLedger,
  }), [ledgers, activeLedgerId, activeLedger, loading, refresh, switchLedger])

  return <LedgerContext.Provider value={value}>{children}</LedgerContext.Provider>
}

export function useLedger() {
  const ctx = useContext(LedgerContext)
  if (!ctx) throw new Error('useLedger 必须在 LedgerProvider 内使用')
  return ctx
}
