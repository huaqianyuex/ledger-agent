import { Typography } from 'antd'
import { WalletOutlined } from '@ant-design/icons'
import useMediaQuery from '../../hooks/useMediaQuery'

const { Title, Text } = Typography

/**
 * AuthLayout - 登录/注册共享外壳（原型 login/register 口径）
 *
 * 居中单卡：min-h-screen 居中，卡片 max-w-md rounded-xl，
 * Logo 区（图标圆 + 标题 + 副标题）在卡内顶部，表单在下。
 *
 * @param {string} props.brandTitle - 卡内主标题
 * @param {string} props.brandSubtitle - 卡内副标题
 * @param {ReactNode} props.children - 表单内容
 */
export default function AuthLayout({ brandTitle, brandSubtitle, children }) {
  return (
    <div style={{
      minHeight: '100vh',
      display: 'flex',
      alignItems: 'center',
      justifyContent: 'center',
      padding: 'var(--space-2xl) var(--space-base)',
      background: 'var(--color-bg)',
    }}>
      <div style={{
        width: '100%',
        maxWidth: 448 /* max-w-md */,
        borderRadius: 'var(--radius-xl)',
        border: '1px solid var(--color-border)',
        boxShadow: 'var(--shadow-md)',
        background: 'var(--color-surface)',
        overflow: 'hidden',
      }}>
        {/* Logo 区 */}
        <div style={{
          padding: 'var(--space-3xl) var(--space-3xl) var(--space-2xl)',
          textAlign: 'center',
          borderBottom: '1px solid var(--color-border)',
        }}>
          <div style={{
            width: 48,
            height: 48,
            borderRadius: 'var(--radius-full)',
            background: 'var(--color-primary-bg)',
            color: 'var(--color-primary)',
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            marginBottom: 'var(--space-md)',
          }}>
            <WalletOutlined style={{ fontSize: 24 }} />
          </div>
          <Title
            level={2}
            style={{
              color: 'var(--color-text)',
              margin: 0,
              fontWeight: 'var(--font-weight-bold)',
              fontSize: 'var(--font-size-2xl)',
            }}
          >
            {brandTitle}
          </Title>
          <Text style={{ color: 'var(--color-text-secondary)', fontSize: 'var(--font-size-md)' }}>
            {brandSubtitle}
          </Text>
        </div>

        {/* 表单区 */}
        <div style={{ padding: 'var(--space-3xl)' }}>
          {children}
        </div>
      </div>
    </div>
  )
}
