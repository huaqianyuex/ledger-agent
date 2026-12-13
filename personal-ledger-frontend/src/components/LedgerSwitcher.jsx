import { Button, Select, Space } from 'antd'
import { TeamOutlined } from '@ant-design/icons'
import { useNavigate } from 'react-router-dom'
import { useLedger } from '../context/LedgerContext'

export default function LedgerSwitcher() {
  const { ledgers, activeLedgerId, switchLedger, loading } = useLedger()
  const navigate = useNavigate()

  return (
    <Space size={8} wrap>
      <Select
        aria-label="切换账本"
        value={activeLedgerId}
        loading={loading}
        onChange={switchLedger}
        style={{ minWidth: 150, maxWidth: 220 }}
        options={ledgers.map((x) => ({
          value: x.id,
          label: x.type === 'personal' ? '个人账本' : x.name,
        }))}
      />
      <Button
        type="text"
        icon={<TeamOutlined />}
        onClick={() => navigate('/ledgers')}
        aria-label="家庭账本管理"
      >
        家庭
      </Button>
    </Space>
  )
}
