import request from './request'

export const register = (data) => request.post('/user/register', data)

export const login = (data) => request.post('/user/login', data)

export const getUserInfo = () => request.get('/user/info')

export const updateUserInfo = (data) => request.put('/user/info', data)

export const updatePassword = (data) => request.put('/user/password', data)

export const uploadAvatar = (file) => {
  const formData = new FormData()
  formData.append('file', file)
  // 不手动设置 Content-Type：Axios 检测到 FormData 会自动附加 boundary，
  // 手动设置反而会覆盖 boundary 导致后端解析失败
  return request.post('/user/avatar', formData)
}
