import { Card, Button, Typography, Avatar, Form, Input, Upload, Skeleton, App as AntdApp } from 'antd'
import { UserOutlined, EditOutlined, UploadOutlined, LockOutlined } from '@ant-design/icons'
import { useAuth } from '../context/AuthContext'
import { useNavigate } from 'react-router-dom'
import { updateUserInfo, uploadAvatar } from '../api/user'
import { AnimatedRoute } from '../components/ui'
import useMediaQuery from '../hooks/useMediaQuery'
import { formatDateTime } from '../utils/format'

const { Title, Text } = Typography
const USERNAME_REGEX = /^[A-Za-z0-9\u4e00-\u9fa5]{2,20}$/
const MAX_AVATAR_SIZE = 2 * 1024 * 1024

export default function UserInfo() {
  const { user, setUser } = useAuth()
  const navigate = useNavigate()
  const [form] = Form.useForm()
  const { message } = AntdApp.useApp()
  const isMobile = useMediaQuery('(max-width: 767px)')

  // 会话恢复期间展示骨架屏，避免白屏
  if (!user) {
    return (
      <AnimatedRoute>
        <Card variant="borderless" className="card-base" styles={{ body: { padding: 'var(--space-xl)' } }}>
          <Skeleton avatar active paragraph={{ rows: 6 }} />
        </Card>
      </AnimatedRoute>
    )
  }

  const avatarSrc = user.avatar || undefined

  const onUpdateProfile = async (values) => {
    try {
      const res = await updateUserInfo({ username: values.username })
      if (res.code === 200) {
        setUser(res.data)
        message.success('用户名更新成功')
      } else {
        message.error(res.message || '用户名更新失败')
      }
    } catch (error) {
      message.error(error?.response?.data?.message || '请求失败，请稍后重试')
    }
  }

  const beforeUpload = (file) => {
    const isAllowedType = file.type === 'image/jpeg' || file.type === 'image/png'
    if (!isAllowedType) {
      message.error('头像仅支持 JPG/PNG 格式')
      return Upload.LIST_IGNORE
    }
    const isLt2M = file.size <= MAX_AVATAR_SIZE
    if (!isLt2M) {
      message.error('头像大小不能超过 2MB')
      return Upload.LIST_IGNORE
    }
    return true
  }

  const customUpload = async ({ file, onSuccess, onError }) => {
    try {
      const res = await uploadAvatar(file)
      if (res.code === 200) {
        setUser(res.data)
        message.success('头像上传成功')
        onSuccess?.(res)
      } else {
        const err = new Error(res.message || '头像上传失败')
        onError?.(err)
      }
    } catch (error) {
      message.error(error?.response?.data?.message || '头像上传失败，请稍后重试')
      onError?.(error)
    }
  }

  return (
    <AnimatedRoute>
      {/* 原型口径：单卡 max-w-2xl，头像区 + 表单 + 账户元信息 */}
      <div style={{ maxWidth: 672, margin: '0 auto' }}>
        <Card variant="borderless" className="card-base" styles={{ body: { padding: 'var(--space-lg) var(--space-xl) var(--space-xl)' } }}>
          {/* 头像区 */}
          <div style={{ display: 'flex', flexDirection: isMobile ? 'column' : 'row', alignItems: 'center', gap: 'var(--space-lg)' }}>
            <div style={{ position: 'relative', flexShrink: 0 }}>
              <Avatar
                key={avatarSrc || 'default-avatar'}
                size={80}
                src={avatarSrc}
                icon={<UserOutlined />}
                style={{
                  backgroundColor: 'var(--color-primary)',
                  boxShadow: 'var(--shadow-sm)',
                }}
              />
              <Upload
                showUploadList={false}
                beforeUpload={beforeUpload}
                customRequest={customUpload}
                accept=".jpg,.jpeg,.png,image/jpeg,image/png"
              >
                <button
                  type="button"
                  aria-label="更换头像"
                  style={{
                    position: 'absolute',
                    right: -6,
                    bottom: -6,
                    width: 28,
                    height: 28,
                    borderRadius: 'var(--radius-full)',
                    border: 'none',
                    cursor: 'pointer',
                    background: 'var(--color-primary)',
                    color: 'var(--color-text-inverse)',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    boxShadow: 'var(--shadow-sm)',
                  }}
                >
                  <UploadOutlined style={{ fontSize: 12 }} />
                </button>
              </Upload>
            </div>
            <div style={{ flex: 1, minWidth: 0 }}>
              <Title level={4} style={{ margin: 0, color: 'var(--color-text)', fontWeight: 'var(--font-weight-bold)' }}>
                {user.username}
              </Title>
              {/* 与用户管理页的角色标签同色（accent），角色标识全站一致 */}
              <span style={{
                display: 'inline-block',
                marginTop: 'var(--space-xs)',
                padding: '2px var(--space-md)',
                borderRadius: 'var(--radius-full)',
                background: 'var(--color-accent-bg)',
                border: '1px solid var(--color-accent-border)',
                color: 'var(--color-accent)',
                fontSize: 'var(--font-size-xs)',
                fontWeight: 'var(--font-weight-semibold)',
              }}>
                {user.role === 1 ? '系统管理员' : '标准用户'}
              </span>
            </div>
          </div>

          <div style={{ height: 1, background: 'var(--color-border)', margin: 'var(--space-lg) 0' }} />

          {/* 资料表单 */}
          <Form
            form={form}
            layout="vertical"
            initialValues={{ username: user.username }}
            onFinish={onUpdateProfile}
          >
            <Form.Item
              name="username"
              label="用户昵称"
              rules={[
                { required: true, message: '请输入用户名' },
                { pattern: USERNAME_REGEX, message: '用户名需为2-20位中英文或数字组合' },
              ]}
              style={{ marginBottom: 'var(--space-base)' }}
            >
              <Input
                size="large"
                placeholder="请输入2-20位中英文或数字组合"
                maxLength={20}
                style={{ borderRadius: 'var(--radius-md)' }}
              />
            </Form.Item>
            <Form.Item style={{ marginBottom: 0 }}>
              <Button type="primary" htmlType="submit" icon={<EditOutlined />} size="large" style={{ borderRadius: 'var(--radius-md)' }}>
                保存修改
              </Button>
            </Form.Item>
          </Form>

          <div style={{ height: 1, background: 'var(--color-border)', margin: 'var(--space-lg) 0 var(--space-base)' }} />

          {/* 账户元信息 */}
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 'var(--space-xl)', fontSize: 'var(--font-size-sm)' }}>
            <div>
              <Text style={{ color: 'var(--color-text-tertiary)' }}>用户ID</Text>
              <div className="money" style={{ color: 'var(--color-text)', fontWeight: 'var(--font-weight-semibold)' }}>{user.id}</div>
            </div>
            <div>
              <Text style={{ color: 'var(--color-text-tertiary)' }}>注册时间</Text>
              <div style={{ color: 'var(--color-text)' }}>{formatDateTime(user.created_at)}</div>
            </div>
            <div>
              <Text style={{ color: 'var(--color-text-tertiary)' }}>最近更新</Text>
              <div style={{ color: 'var(--color-text)' }}>{formatDateTime(user.updated_at)}</div>
            </div>
            <div>
              <Text style={{ color: 'var(--color-text-tertiary)' }}>账户状态</Text>
              <div style={{ color: 'var(--color-success)', fontWeight: 'var(--font-weight-semibold)' }}>正常</div>
            </div>
          </div>

          <div style={{ marginTop: 'var(--space-lg)', display: 'flex', justifyContent: 'flex-end' }}>
            <Button
              icon={<LockOutlined />}
              onClick={() => navigate('/settings/password')}
              style={{ borderRadius: 'var(--radius-md)' }}
            >
              修改安全密码
            </Button>
          </div>
        </Card>
      </div>
    </AnimatedRoute>
  )
}
