<template>
	<view class="page">
		<view class="status-bar" :style="{ height: statusBarHeight + 'px' }"></view>
		<scroll-view scroll-y class="scroll-content">
			<view class="page-head">
				<view>
					<text class="page-title">家庭账本</text>
					<text class="page-subtitle">与家人共同记账、查看家庭统计与预算</text>
				</view>
				<view class="head-actions">
					<view class="small-btn" @click="acceptOpen = true">邀请码</view>
					<view class="small-btn small-btn--primary" @click="createOpen = true">创建家庭</view>
				</view>
			</view>

			<view v-if="myInvites.length" class="card">
				<text class="card-title">我的邀请申请</text>
				<view v-for="item in myInvites" :key="item.id" class="invite-row">
					<text>{{ item.codePrefix }}…</text>
					<text class="muted">{{ inviteStatusText(item.status) }}</text>
				</view>
			</view>

			<view v-if="families.length === 0" class="empty-card">
				<text class="empty-title">还没有家庭账本</text>
				<text class="empty-desc">创建家庭后，可邀请家人共同记账。</text>
				<view class="small-btn small-btn--primary empty-btn" @click="createOpen = true">创建家庭</view>
			</view>

			<view v-for="ledger in families" :key="ledger.id" class="card family-card">
				<view class="family-head">
					<view>
						<text class="family-name">{{ ledger.name }}</text>
						<view class="family-meta">
							<text class="role-tag">{{ roleText(ledger.role) }}</text>
							<text v-if="ledger.id === activeLedgerId" class="current-tag">当前账本</text>
						</view>
					</view>
					<view class="family-actions">
						<view class="text-btn" @click="switchLedger(ledger.id)">切换</view>
						<view class="text-btn" @click="openManage(ledger)">管理</view>
					</view>
				</view>
			</view>
		</scroll-view>

		<view v-if="createOpen" class="modal-mask" @click="createOpen = false">
			<view class="modal-card" @click.stop>
				<text class="modal-title">创建家庭账本</text>
				<input v-model="createForm.name" class="input" placeholder="家庭名称，例如：我们家" maxlength="50" />
				<input v-model="createForm.copyMonths" class="input" placeholder="复制月份（可选），如 2026-01,2026-02" />
				<text class="form-hint">只复制所选月份的有效账单，个人自定义分类会克隆为家庭分类。</text>
				<view class="modal-actions">
					<view class="modal-btn" @click="createOpen = false">取消</view>
					<view class="modal-btn modal-btn--primary" @click="handleCreate">创建</view>
				</view>
			</view>
		</view>

		<view v-if="acceptOpen" class="modal-mask" @click="acceptOpen = false">
			<view class="modal-card" @click.stop>
				<text class="modal-title">使用邀请码</text>
				<input v-model="acceptCode" class="input" placeholder="请输入邀请码" maxlength="32" />
				<view class="modal-actions">
					<view class="modal-btn" @click="acceptOpen = false">取消</view>
					<view class="modal-btn modal-btn--primary" @click="handleAccept">提交申请</view>
				</view>
			</view>
		</view>

		<view v-if="manageOpen" class="modal-mask" @click="manageOpen = false">
			<view class="modal-card modal-card--wide" @click.stop>
				<view class="manage-head">
					<text class="modal-title">管理 · {{ current.name }}</text>
					<text class="close" @click="manageOpen = false">✕</text>
				</view>

				<view class="rename-row">
					<input v-model="rename" class="input" maxlength="50" />
					<view class="small-btn" @click="handleRename">保存</view>
				</view>

				<view class="manage-actions">
					<view v-if="canManage" class="small-btn" @click="handleCreateInvite">创建邀请码</view>
					<view v-if="isOwner" class="small-btn" @click="transferOpen = true">转让 Owner</view>
					<view class="small-btn small-btn--danger" @click="handleLeave">退出</view>
					<view v-if="isOwner" class="small-btn small-btn--danger" @click="handleDissolve">解散</view>
				</view>

				<text class="section-title">成员</text>
				<view v-for="member in members" :key="member.userId" class="member-row">
					<view class="member-main">
						<text class="member-name">{{ member.nickname || member.username }}</text>
						<text class="muted">{{ roleText(member.role) }} · {{ member.status === 1 ? '已加入' : '已退出' }}</text>
					</view>
					<view v-if="canManage && member.role !== 1" class="member-actions">
						<picker
							v-if="isOwner"
							:range="['管理员', '成员']"
							:value="member.role === 2 ? 0 : 1"
							@change="(e) => handleRoleChange(member, Number(e.detail.value) + 2)"
						>
							<view class="text-btn">角色</view>
						</picker>
						<view class="text-btn text-btn--danger" @click="handleRemoveMember(member)">移除</view>
					</view>
				</view>

				<text class="section-title">邀请</text>
				<view v-if="invites.length === 0" class="muted">暂无邀请</view>
				<view v-for="invite in invites" :key="invite.id" class="invite-row">
					<view>
						<text>{{ invite.codePrefix }}…</text>
						<text class="muted"> · {{ inviteStatusText(invite.status) }}</text>
					</view>
					<view v-if="canManage" class="invite-actions">
						<view v-if="invite.status === 1" class="text-btn" @click="handleApprove(invite)">通过</view>
						<view v-if="invite.status === 1" class="text-btn text-btn--danger" @click="handleReject(invite)">拒绝</view>
						<view v-if="invite.status === 0 || invite.status === 3 || invite.status === 4 || invite.status === 5" class="text-btn" @click="handleRegenerateInvite(invite)">
							{{ invite.status === 0 ? '查看/复制' : '重新生成' }}
						</view>
						<view v-if="invite.status === 0 || invite.status === 1" class="text-btn" @click="handleRevoke(invite)">撤销</view>
					</view>
				</view>
			</view>
		</view>

		<view v-if="inviteCodeOpen" class="modal-mask" @click="inviteCodeOpen = false">
			<view class="modal-card" @click.stop>
				<text class="modal-title">邀请码</text>
				<text class="invite-code">{{ inviteCode }}</text>
				<text class="form-hint">旧邀请码已失效，新邀请码 7 天内有效。</text>
				<view class="modal-actions">
					<view class="modal-btn" @click="inviteCodeOpen = false">关闭</view>
					<view class="modal-btn modal-btn--primary" @click="copyInviteCode">复制邀请码</view>
				</view>
			</view>
		</view>

		<view v-if="transferOpen" class="modal-mask" @click="transferOpen = false">
			<view class="modal-card" @click.stop>
				<text class="modal-title">转让 Owner</text>
				<picker mode="selector" :range="transferNames" @change="onTransferChange">
					<view class="input">{{ transferTarget ? transferNames[transferTarget] : '选择新 Owner' }}</view>
				</picker>
				<view class="modal-actions">
					<view class="modal-btn" @click="transferOpen = false">取消</view>
					<view class="modal-btn modal-btn--primary" @click="handleTransfer">确认转让</view>
				</view>
			</view>
		</view>
	</view>
</template>

<script>
import {
	acceptInvite, approveInvite, changeMemberRole, createInvite, createLedger,
	dissolveLedger, getLedger, getMembers, getMyInvites, leaveLedger,
	listInvites, regenerateInvite, rejectInvite, removeMember, revokeInvite, transferOwner, updateLedger,
} from '../../api/ledger'
import { useLedgerStore } from '../../utils/store'

export default {
	setup() { return { ledgerStore: useLedgerStore() } },
	data() {
		return {
			statusBarHeight: 20,
			families: [],
			myInvites: [],
			createOpen: false,
			acceptOpen: false,
			acceptCode: '',
			createForm: { name: '', copyMonths: '' },
			manageOpen: false,
			current: null,
			members: [],
			invites: [],
			rename: '',
			transferOpen: false,
			transferTarget: 0,
			inviteCodeOpen: false,
			inviteCode: '',
		}
	},
	computed: {
		activeLedgerId() { return this.ledgerStore.activeLedgerId },
		canManage() { return this.current?.role === 1 || this.current?.role === 2 },
		isOwner() { return this.current?.role === 1 },
		transferMembers() { return this.members.filter((m) => m.status === 1 && m.userId !== this.current?.ownerId) },
		transferNames() { return this.transferMembers.map((m) => m.nickname || m.username) },
	},
	onLoad() {
		const info = uni.getSystemInfoSync()
		this.statusBarHeight = info.statusBarHeight || 20
	},
	onShow() {
		this.fetchAll()
	},
	methods: {
		roleText(role) { return { 1: 'Owner', 2: '管理员', 3: '成员' }[role] || '成员' },
		inviteStatusText(status) { return { 0: '有效', 1: '待审批', 2: '已使用', 3: '已撤销', 4: '已过期', 5: '已拒绝' }[status] || '未知' },
		async fetchAll() {
			await this.ledgerStore.fetchLedgers()
			this.families = this.ledgerStore.ledgers.filter((x) => x.type === 'family')
			try {
				const res = await getMyInvites()
				if (res.code === 200) this.myInvites = res.data || []
			} catch (e) {}
		},
		switchLedger(id) {
			this.ledgerStore.switchLedger(id)
			uni.showToast({ title: '已切换账本', icon: 'success' })
		},
		async handleCreate() {
			const name = this.createForm.name.trim()
			if (!name) return uni.showToast({ title: '请输入家庭名称', icon: 'none' })
			const copyMonths = this.createForm.copyMonths.split(/[,，\s]+/).filter(Boolean)
			try {
				const res = await createLedger({
					name,
					copyMonths,
					clientRequestId: `${Date.now()}-${Math.random().toString(16).slice(2)}`,
				})
				if (res.code === 200) {
					uni.showToast({ title: '创建成功', icon: 'success' })
					this.createOpen = false
					this.createForm = { name: '', copyMonths: '' }
					await this.fetchAll()
					this.switchLedger(res.data.id)
				} else uni.showToast({ title: res.message, icon: 'none' })
			} catch (e) { uni.showToast({ title: '创建失败', icon: 'none' }) }
		},
		async handleAccept() {
			const code = this.acceptCode.trim()
			if (!code) return uni.showToast({ title: '请输入邀请码', icon: 'none' })
			try {
				const res = await acceptInvite(code)
				if (res.code === 200) {
					uni.showToast({ title: '已提交审批', icon: 'success' })
					this.acceptOpen = false
					this.acceptCode = ''
					this.fetchAll()
				} else uni.showToast({ title: res.message, icon: 'none' })
			} catch (e) { uni.showToast({ title: '提交失败', icon: 'none' }) }
		},
		async openManage(ledger) {
			this.current = ledger
			this.manageOpen = true
			await this.loadManage()
		},
		async loadManage() {
			if (!this.current) return
			try {
				const [detailRes, membersRes, invitesRes] = await Promise.all([
					getLedger(this.current.id), getMembers(this.current.id), listInvites(this.current.id),
				])
				if (detailRes.code === 200) {
					this.current = detailRes.data
					this.rename = detailRes.data.name
				}
				if (membersRes.code === 200) this.members = membersRes.data || []
				if (invitesRes.code === 200) this.invites = invitesRes.data || []
			} catch (e) { uni.showToast({ title: '加载失败', icon: 'none' }) }
		},
		async handleRename() {
			if (!this.rename.trim()) return
			const res = await updateLedger(this.current.id, { name: this.rename.trim() })
			if (res.code === 200) { uni.showToast({ title: '已保存', icon: 'success' }); this.fetchAll() }
		},
		async handleCreateInvite() {
			const res = await createInvite(this.current.id)
			if (res.code === 200) {
				uni.showModal({ title: '邀请码', content: `${res.data.code}\n7 天内有效，可在邀请列表重新生成并查看。`, showCancel: false })
				this.loadManage()
			}
		},
		async handleRegenerateInvite(invite) {
			const res = await regenerateInvite(this.current.id, invite.id)
			if (res.code === 200) {
				this.inviteCode = res.data.code
				this.inviteCodeOpen = true
				this.loadManage()
			} else uni.showToast({ title: res.message, icon: 'none' })
		},
		copyInviteCode() {
			uni.setClipboardData({
				data: this.inviteCode,
				success: () => uni.showToast({ title: '已复制', icon: 'success' }),
			})
		},
		async handleApprove(invite) {
			const res = await approveInvite(this.current.id, invite.id)
			if (res.code === 200) { uni.showToast({ title: '已通过', icon: 'success' }); this.loadManage(); this.fetchAll() }
		},
		async handleReject(invite) {
			const res = await rejectInvite(this.current.id, invite.id)
			if (res.code === 200) { uni.showToast({ title: '已拒绝', icon: 'success' }); this.loadManage() }
		},
		async handleRevoke(invite) {
			const res = await revokeInvite(this.current.id, invite.id)
			if (res.code === 200) { uni.showToast({ title: '已撤销', icon: 'success' }); this.loadManage() }
		},
		async handleRoleChange(member, role) {
			const res = await changeMemberRole(this.current.id, member.userId, role)
			if (res.code === 200) { uni.showToast({ title: '角色已更新', icon: 'success' }); this.loadManage() }
		},
		handleRemoveMember(member) {
			uni.showModal({
				title: '移除成员', content: `确定移除 ${member.nickname || member.username}？`,
				success: async (res) => {
					if (!res.confirm) return
					const r = await removeMember(this.current.id, member.userId)
					if (r.code === 200) { uni.showToast({ title: '已移除', icon: 'success' }); this.loadManage() }
				},
			})
		},
		onTransferChange(e) { this.transferTarget = Number(e.detail.value) },
		async handleTransfer() {
			const target = this.transferMembers[this.transferTarget]
			if (!target) return uni.showToast({ title: '请选择成员', icon: 'none' })
			const res = await transferOwner(this.current.id, target.userId)
			if (res.code === 200) {
				uni.showToast({ title: '转让成功', icon: 'success' })
				this.transferOpen = false
				this.loadManage()
				this.fetchAll()
			}
		},
		handleLeave() {
			uni.showModal({
				title: '退出家庭', content: '确定退出家庭？共享记录会保留。',
				success: async (res) => {
					if (!res.confirm) return
					const r = await leaveLedger(this.current.id)
					if (r.code === 200) { this.manageOpen = false; uni.showToast({ title: '已退出', icon: 'success' }); this.fetchAll() }
				},
			})
		},
		handleDissolve() {
			uni.showModal({
				title: '解散家庭', content: '确定解散家庭？共享记录会保留但不可访问。',
				success: async (res) => {
					if (!res.confirm) return
					const r = await dissolveLedger(this.current.id)
					if (r.code === 200) { this.manageOpen = false; uni.showToast({ title: '已解散', icon: 'success' }); this.fetchAll() }
				},
			})
		},
	},
}
</script>

<style scoped>
.page { min-height: 100vh; background: var(--color-bg); display: flex; flex-direction: column; }
.status-bar { background: var(--color-bg); }
.scroll-content { flex: 1; box-sizing: border-box; padding: 24rpx; }
.page-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 16rpx; margin-bottom: 24rpx; }
.page-title { display: block; font-size: 44rpx; font-weight: 700; color: var(--color-text); }
.page-subtitle { display: block; margin-top: 8rpx; font-size: 24rpx; color: var(--color-text-secondary); }
.head-actions { display: flex; gap: 12rpx; }
.small-btn { padding: 12rpx 20rpx; border-radius: var(--radius-full); background: var(--color-surface); border: 1rpx solid var(--color-border); font-size: 24rpx; color: var(--color-text); }
.small-btn--primary { background: var(--color-primary); color: var(--color-text-inverse); border-color: var(--color-primary); }
.small-btn--danger { color: var(--color-danger); }
.card { background: var(--color-surface); border-radius: var(--radius-lg); padding: 24rpx; margin-bottom: 20rpx; border: 1rpx solid var(--color-border); }
.card-title, .section-title { display: block; font-size: 28rpx; font-weight: 600; color: var(--color-text); margin: 20rpx 0 12rpx; }
.family-head { display: flex; justify-content: space-between; align-items: center; gap: 16rpx; }
.family-name { font-size: 32rpx; font-weight: 600; color: var(--color-text); }
.family-meta { display: flex; gap: 12rpx; margin-top: 12rpx; }
.role-tag, .current-tag { padding: 4rpx 12rpx; border-radius: var(--radius-full); background: var(--color-primary-bg); color: var(--color-primary); font-size: 20rpx; }
.current-tag { background: var(--color-success-bg); color: var(--color-success); }
.family-actions { display: flex; gap: 16rpx; }
.text-btn { color: var(--color-primary); font-size: 24rpx; padding: 8rpx 4rpx; }
.text-btn--danger { color: var(--color-danger); }
.empty-card { padding: 80rpx 24rpx; text-align: center; }
.empty-title { display: block; font-size: 32rpx; font-weight: 600; color: var(--color-text); }
.empty-desc { display: block; margin: 12rpx 0 24rpx; color: var(--color-text-secondary); font-size: 24rpx; }
.empty-btn { display: inline-block; }
.modal-mask { position: fixed; inset: 0; background: rgba(0,0,0,.45); display: flex; align-items: center; justify-content: center; padding: 32rpx; z-index: 999; }
.modal-card { width: 100%; max-width: 640rpx; background: var(--color-surface); border-radius: var(--radius-xl); padding: 32rpx; box-sizing: border-box; }
.modal-card--wide { max-width: 760rpx; max-height: 84vh; overflow-y: auto; }
.modal-title { display: block; font-size: 32rpx; font-weight: 600; color: var(--color-text); margin-bottom: 24rpx; }
.input { min-height: 84rpx; padding: 0 20rpx; margin-bottom: 16rpx; border-radius: var(--radius-md); background: var(--color-bg); border: 1rpx solid var(--color-border); color: var(--color-text); }
.form-hint { display: block; font-size: 22rpx; color: var(--color-text-secondary); line-height: 1.6; }
.invite-code { display: block; padding: 24rpx; margin-bottom: 16rpx; border-radius: var(--radius-md); background: var(--color-bg); font-size: 40rpx; font-weight: 700; letter-spacing: 4rpx; text-align: center; color: var(--color-text); }
.modal-actions { display: flex; justify-content: flex-end; gap: 16rpx; margin-top: 24rpx; }
.modal-btn { padding: 16rpx 28rpx; border-radius: var(--radius-md); background: var(--color-bg); font-size: 26rpx; color: var(--color-text); }
.modal-btn--primary { background: var(--color-primary); color: var(--color-text-inverse); }
.manage-head { display: flex; justify-content: space-between; align-items: center; }
.close { font-size: 32rpx; color: var(--color-text-tertiary); }
.rename-row { display: flex; gap: 12rpx; align-items: center; }
.rename-row .input { flex: 1; margin-bottom: 0; }
.manage-actions { display: flex; gap: 12rpx; flex-wrap: wrap; margin: 20rpx 0; }
.member-row, .invite-row { display: flex; justify-content: space-between; align-items: center; gap: 16rpx; padding: 18rpx 0; border-bottom: 1rpx solid var(--color-border); }
.member-name { display: block; font-size: 26rpx; color: var(--color-text); }
.muted { color: var(--color-text-secondary); font-size: 22rpx; }
.member-actions, .invite-actions { display: flex; gap: 16rpx; }
</style>
