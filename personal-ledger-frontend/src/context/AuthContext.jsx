import { createContext, useContext, useState, useCallback, useEffect, useMemo, useRef } from 'react'
import { getUserInfo } from '../api/user'

const AuthContext = createContext(null)

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null)
  // loading 只表示「启动时静默恢复登录态」这一个阶段，用完即可。
  // 后续 fetchUserInfo 一律当后台刷新，绝不回置 loading——
  // 三个路由守卫都是 `if (loading) return null`，一旦刷新期间把 loading 拨回 true，
  // AuthRoute 就会卸载 MainLayout 整棵子树；重挂载后 ref 归零，兜底 effect 再发一次
  // user/info，于是「请求 → loading → 卸载 → 重挂载 → 请求」无限循环。
  const [loading, setLoading] = useState(() => !!localStorage.getItem('token'))
  const fetchedOnMountRef = useRef(false)

  const fetchUserInfo = useCallback(async () => {
    const token = localStorage.getItem('token')
    if (!token) return null
    try {
      const res = await getUserInfo()
      if (res.code === 200) {
        setUser(res.data)
        return res.data
      }
    } catch {
      localStorage.removeItem('token')
      setUser(null)
    }
    return null
  }, [])

  // 启动时带 token 则静默恢复登录态。
  // StrictMode dev 会在 mount→unmount→remount 触发两次此 effect，
  // 用 ref 去重确保只发一次请求（与 Login 的显式 fetch 保持各自路径独立）。
  useEffect(() => {
    if (fetchedOnMountRef.current) return
    fetchedOnMountRef.current = true
    if (!localStorage.getItem('token')) {
      setLoading(false)
      return
    }
    // 恢复完成（无论成功失败）才解锁守卫，且此后不再改动 loading
    fetchUserInfo().finally(() => setLoading(false))
  }, [fetchUserInfo])

  // api/request.js 拦截到 401（token 过期/失效）时广播 auth-expired，
  // 立即清掉内存 user，避免「localStorage 已无 token 但 UI 仍显示登录」的中间态
  useEffect(() => {
    const onExpired = () => setUser(null)
    window.addEventListener('auth-expired', onExpired)
    return () => window.removeEventListener('auth-expired', onExpired)
  }, [])

  const logout = useCallback(() => {
    localStorage.removeItem('token')
    setUser(null)
  }, [])

  // value 用 useMemo 固定：否则每次 Provider 渲染都会产出新对象，
  // 让所有 useAuth 消费组件跟着重渲染
  const value = useMemo(
    () => ({ user, setUser, loading, fetchUserInfo, logout }),
    [user, loading, fetchUserInfo, logout],
  )

  return (
    <AuthContext.Provider value={value}>
      {children}
    </AuthContext.Provider>
  )
}

export const useAuth = () => useContext(AuthContext)
