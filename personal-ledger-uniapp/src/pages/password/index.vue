<template>
	<view class="container">
		<view class="form-card">
			<view class="form-header">
				<view class="form-icon-wrap">
					<app-icon name="lock-ink" :size="48"></app-icon>
				</view>
				<text class="form-title">修改密码</text>
				<text class="form-subtitle">验证原密码后，设置新的 6 位数字密码</text>
			</view>

			<view class="input-group">
				<input
					class="input"
					v-model="oldPassword"
					placeholder="请输入原密码"
					placeholder-class="placeholder"
					:password="true"
				/>
			</view>

			<view class="input-group">
				<input
					class="input"
					v-model="newPassword"
					placeholder="6-20位新密码"
					placeholder-class="placeholder"
					:password="true"
				/>
			</view>

			<view class="input-group">
				<input
					class="input"
					v-model="confirmPassword"
					placeholder="再次输入新密码"
					placeholder-class="placeholder"
					:password="true"
				/>
			</view>

			<button
				class="btn-primary"
				:loading="submitting"
				:disabled="submitting"
				@click="handleSubmit"
			>
				确认修改
			</button>
		</view>
	</view>
</template>

<script>
import { updatePassword } from '../../api/user'
import AppIcon from '../../components/AppIcon.vue'

export default {
	components: { AppIcon },
	data() {
		return {
			oldPassword: '',
			newPassword: '',
			confirmPassword: '',
			submitting: false,
		}
	},
	methods: {
		async handleSubmit() {
			if (!this.oldPassword || !this.newPassword) {
				uni.showToast({ title: '请填写完整信息', icon: 'none' })
				return
			}
			if (this.newPassword.length !== 6 || !/^\d{6}$/.test(this.newPassword)) {
				uni.showToast({ title: '新密码需为6位数字', icon: 'none' })
				return
			}
			if (this.newPassword !== this.confirmPassword) {
				uni.showToast({ title: '两次密码不一致', icon: 'none' })
				return
			}
			this.submitting = true
			try {
				const res = await updatePassword({
					oldPassword: this.oldPassword,
					newPassword: this.newPassword,
				})
				if (res.code === 200) {
					uni.showToast({ title: '修改成功', icon: 'success' })
					setTimeout(() => {
						uni.navigateBack()
					}, 1500)
				} else {
					uni.showToast({ title: res.message || '修改失败', icon: 'none' })
				}
			} catch (e) {
				uni.showToast({ title: '网络连接失败', icon: 'none' })
			} finally {
				this.submitting = false
			}
		}
	}
}
</script>

<style scoped>
.container {
	min-height: 100vh;
	background-color: var(--color-bg);
	display: flex;
	align-items: center;
	justify-content: center;
	padding: var(--space-4xl) var(--space-3xl);
	/* 矮屏 / 大字号无障碍模式下内容超高时顶部不被裁掉 */
	overflow-y: auto;
	-webkit-overflow-scrolling: touch;
}

.form-card {
	background-color: var(--color-surface);
	border-radius: var(--radius-2xl);
	padding: var(--space-3xl);
	width: 100%;
	border: none;
	box-shadow: var(--shadow-card);
}

.form-header {
	display: flex;
	flex-direction: column;
	align-items: center;
	text-align: center;
	margin-bottom: var(--space-2xl);
}

/* 设计稿01：黄色圆角图标块 */
.form-icon-wrap {
	width: 104rpx;
	height: 104rpx;
	border-radius: var(--radius-xl);
	background-color: var(--color-accent);
	display: flex;
	align-items: center;
	justify-content: center;
	box-shadow: var(--shadow-accent);
	margin-bottom: var(--space-lg);
}

.form-title {
	font-size: var(--font-2xl);
	font-weight: var(--weight-extrabold);
	color: var(--color-text-heading);
	display: block;
	margin-bottom: var(--space-xs);
}

.form-subtitle {
	font-size: var(--font-sm);
	color: var(--color-text-secondary);
	display: block;
}

.input-group {
	margin-bottom: var(--space-lg);
}

.input {
	height: 104rpx;
	border: none;
	border-radius: var(--radius-lg);
	padding: 0 var(--space-xl);
	font-size: var(--font-base);
	color: var(--color-text);
	background-color: var(--color-surface-raised);
}

.input:focus {
	background-color: var(--color-divider);
}

.placeholder {
	color: var(--color-text-tertiary);
}

/* ── 确认按钮（设计稿01：黑色胶囊） ── */
.btn-primary {
	margin-top: var(--space-xl);
	height: 104rpx;
	line-height: 104rpx;
	background-color: var(--color-primary);
	color: var(--color-text-inverse);
	font-size: var(--font-lg);
	font-weight: var(--weight-semibold);
	border-radius: var(--radius-full);
	border: none;
	box-shadow: var(--shadow-primary);
}

.btn-primary::after {
	border: none;
}

.btn-primary[disabled] {
	opacity: 0.5;
	box-shadow: none;
}
</style>
