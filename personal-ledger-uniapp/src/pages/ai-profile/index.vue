<template>
	<view class="container">
		<!-- 加载骨架：与真实版式同构（称号头 / 描述行 / 统计格 / 亮点行） -->
		<view v-if="loading" class="scroll-content">
			<view class="card hero">
				<view class="skl skl-chip"></view>
				<view class="skl skl-line" style="width: 320rpx"></view>
				<view class="skl skl-line" style="width: 220rpx"></view>
			</view>
			<view class="card">
				<view class="skl skl-line" style="width: 100%"></view>
				<view class="skl skl-line" style="width: 88%"></view>
				<view class="skl skl-line" style="width: 60%"></view>
			</view>
			<view class="card">
				<view class="stats-grid">
					<view v-for="i in 4" :key="i" class="skl skl-stat"></view>
				</view>
			</view>
		</view>

		<!-- 加载失败：显式错误态 + 重试 -->
		<view v-else-if="loadError" class="scroll-content">
			<empty-state mode="error" icon="alert" title="画像加载失败" :description="loadError">
				<template #action>
					<view class="retry-btn" @click="fetchProfile">
						<text class="retry-text">重试</text>
					</view>
				</template>
			</empty-state>
		</view>

		<view v-else class="scroll-content">
			<!-- ── 未达标：连续记账进度 + 达标预估 ── -->
			<view v-if="!eligibility.eligible" class="card progress-card">
				<view class="card-head">
					<text class="card-title">连续记账进度</text>
				</view>
				<view class="progress-row">
					<text class="progress-num">{{ eligibility.consecutiveDays }}</text>
					<text class="progress-sep">/ {{ eligibility.requiredDays }} 天</text>
				</view>
				<view class="progress-track">
					<view class="progress-fill" :style="{ width: progressPercent + '%' }"></view>
				</view>
				<text class="progress-hint">
					坚持每天记账，{{ eligibility.earliestEligibleDate || '预计 ' + eligibility.requiredDays + ' 天后' }}即可生成专属财务画像
				</text>
			</view>

			<!-- ── 有画像：称号 hero ── -->
			<view v-if="profile && profile.stats" class="card hero">
				<view class="hero-top">
					<text class="hero-label">我的财务画像</text>
					<view class="risk-tag" :class="'risk-tag--' + riskLevelKey">
						<text class="risk-tag-text">{{ profile.riskLevel }}风险</text>
					</view>
				</view>
				<text class="hero-title">{{ profile.title }}</text>
				<text class="hero-meta">
					{{ profile.stats.periodStart }} ~ {{ profile.stats.periodEnd }} ·
					记账 {{ profile.stats.recordedDays }} 天 / {{ profile.stats.recordCount }} 笔
				</text>
			</view>

			<!-- ── AI 描述 ── -->
			<view v-if="profile && profile.description" class="card">
				<view class="card-head">
					<text class="card-title">画像解读</text>
					<text v-if="profile.descriptionSource === 0" class="card-side">模板文案</text>
				</view>
				<text class="desc-text">{{ profile.description }}</text>
				<text v-if="profile.descriptionSource === 0" class="desc-note">
					AI 描述暂未生成成功，以上为系统模板文案
				</text>
			</view>

			<!-- ── 亮点 / 提示 ── -->
			<view v-if="profile && profile.highlights && profile.highlights.length" class="card">
				<view class="card-head">
					<text class="card-title">亮点与提示</text>
				</view>
				<view v-for="(h, i) in profile.highlights" :key="i" class="highlight-row">
					<view class="highlight-dot"></view>
					<text class="highlight-text">{{ h }}</text>
				</view>
			</view>

			<!-- ── 统计快照 ── (stats 由后端保证存在，防御旧数据回包) -->
			<view v-if="profile && profile.stats" class="card">
				<view class="card-head">
					<text class="card-title">统计快照</text>
					<text class="card-side">近 90 天口径</text>
				</view>
				<view class="stats-grid">
					<view class="stat-cell">
						<text class="stat-label">总收入</text>
						<text class="stat-value">¥{{ formatAmount(profile.stats.totalIncome) }}</text>
					</view>
					<view class="stat-cell">
						<text class="stat-label">总支出</text>
						<text class="stat-value">¥{{ formatAmount(profile.stats.totalExpense) }}</text>
					</view>
					<view class="stat-cell">
						<text class="stat-label">结余率</text>
						<text class="stat-value">{{ profile.stats.savingsRate === null ? '—' : profile.stats.savingsRate + '%' }}</text>
					</view>
					<view class="stat-cell">
						<text class="stat-label">日均支出</text>
						<text class="stat-value">¥{{ formatAmount(profile.stats.avgDailyExpense) }}</text>
					</view>
				</view>
				<!-- Top 分类条形 -->
				<view v-if="profile.stats.topCategories && profile.stats.topCategories.length" class="cat-block">
					<text class="cat-block-title">支出方向 Top{{ Math.min(profile.stats.topCategories.length, 3) }}</text>
					<view v-for="cat in profile.stats.topCategories.slice(0, 3)" :key="cat.categoryId" class="cat-row">
						<text class="cat-name">{{ cat.name }}</text>
						<view class="cat-track">
							<view class="cat-fill" :style="{ width: Math.min(cat.share, 100) + '%' }"></view>
						</view>
						<text class="cat-share">{{ cat.share }}%</text>
					</view>
				</view>
			</view>

			<!-- ── 操作区：刷新 + 历史 ── -->
			<view class="card action-card">
				<view class="refresh-btn" :class="{ 'refresh-btn--loading': refreshing }" @click="onRefresh">
					<text class="refresh-text">{{ refreshing ? '正在生成画像…' : (profile ? '刷新画像' : '生成我的画像') }}</text>
				</view>
				<text class="refresh-hint">每天可手动刷新 1 次，日常由系统自动更新</text>
				<view v-if="profile" class="history-toggle" @click="toggleHistory">
					<text class="history-toggle-text">{{ showHistory ? '收起历史版本' : '查看历史版本' }}</text>
				</view>
				<view v-if="showHistory" class="history-list">
					<view v-if="historyLoading" class="history-empty">
						<text class="history-empty-text">加载中…</text>
					</view>
					<view v-else-if="!history.length" class="history-empty">
						<text class="history-empty-text">暂无历史版本</text>
					</view>
					<view v-for="item in history" :key="item.version" class="history-row">
						<view class="history-left">
							<text class="history-title">v{{ item.version }} · {{ item.title }}</text>
							<text class="history-meta">{{ item.periodEnd }} 生成</text>
						</view>
						<text class="history-status" :class="'history-status--' + item.status">{{ statusText(item.status) }}</text>
					</view>
				</view>
			</view>
		</view>
	</view>
</template>

<script setup>
/**
 * 财务画像页（M2 后端配套）
 *
 * 后端契约（docs/后端接口文档.md §13，裸 JSON）：
 * - GET /api/ai/profile：{profile:{...}|null, eligibility:{eligible,requiredDays,consecutiveDays,earliestEligibleDate}}
 *   无画像**不是错误**；profile.stats 金额为字符串 Decimal（禁 float 契约），展示用 formatAmount 转换；
 * - POST /api/ai/profile/refresh：成功 {success,profile}；业务失败 HTTP 200 裸 {error,code}；
 *   并发满 HTTP 429 {error,code:"CONCURRENCY_LIMIT"}（request 层 429 会 resolve）；
 * - GET /api/ai/profile/history：{items:[{version,title,riskLevel,status,periodEnd,generatedBy,updatedAt}]}。
 *
 * 错误码 → 文案映射集中在下方 ERROR_TEXT，新增 code 只改这一处。
 */
import { ref, computed } from 'vue'
import { onShow } from '@dcloudio/uni-app'
import { getProfile, refreshProfile, getProfileHistory } from '@/api/ai'
import { formatAmount } from '@/utils/format'
import EmptyState from '@/components/EmptyState.vue'

const loading = ref(true)
const loadError = ref('')
const profile = ref(null)
const eligibility = ref({ eligible: false, requiredDays: 30, consecutiveDays: 0, earliestEligibleDate: null })
const refreshing = ref(false)
const showHistory = ref(false)
const historyLoading = ref(false)
const history = ref([])

/** 业务错误码 → 用户文案（与后端 services/profile.py 的 ProfileError 对应） */
const ERROR_TEXT = {
	PROFILE_NOT_ELIGIBLE: '连续记账满 30 天后可生成财务画像，再坚持一下',
	PROFILE_GENERATING: '画像正在生成中，请稍后查看',
	PROFILE_RATE_LIMITED: '今天已经刷新过啦，明天再来吧',
	PROFILE_FAILED: '画像生成暂时失败，请稍后再试',
	CONCURRENCY_LIMIT: '操作太频繁，请稍后再试',
}

const riskLevelKey = computed(() => {
	const level = profile.value && profile.value.riskLevel
	return level === '低' ? 'low' : (level === '高' ? 'high' : 'mid')
})

const progressPercent = computed(() => {
	const done = Math.min(eligibility.value.consecutiveDays || 0, eligibility.value.requiredDays || 30)
	return Math.round((done / (eligibility.value.requiredDays || 30)) * 100)
})

function statusText(status) {
	return { 0: '生成中', 1: '生效', 2: '失败', 3: '历史' }[status] || '—'
}

async function fetchProfile() {
	loading.value = true
	loadError.value = ''
	try {
		const data = await getProfile()
		profile.value = data.profile || null
		eligibility.value = data.eligibility || eligibility.value
	} catch (err) {
		loadError.value = (err && err.message) || '网络异常，请稍后重试'
	} finally {
		loading.value = false
	}
}

async function onRefresh() {
	if (refreshing.value) return
	refreshing.value = true
	try {
		const data = await refreshProfile()
		// 业务失败：HTTP 200 裸 {error, code}（后端 ProfileError.body）
		if (data && data.error) {
			uni.showToast({ title: ERROR_TEXT[data.code] || data.error, icon: 'none', duration: 2500 })
			return
		}
		if (data && data.profile) {
			profile.value = data.profile
			eligibility.value = data.eligibility || eligibility.value
			uni.showToast({ title: '画像已更新', icon: 'success' })
			if (showHistory.value) loadHistory()
		}
	} catch (err) {
		uni.showToast({ title: (err && err.message) || '刷新失败，请稍后重试', icon: 'none', duration: 2500 })
	} finally {
		refreshing.value = false
	}
}

async function loadHistory() {
	historyLoading.value = true
	try {
		const data = await getProfileHistory(10)
		history.value = (data && data.items) || []
	} catch (err) {
		history.value = []
	} finally {
		historyLoading.value = false
	}
}

function toggleHistory() {
	showHistory.value = !showHistory.value
	if (showHistory.value && !history.value.length) loadHistory()
}

onShow(() => {
	fetchProfile()
})
</script>

<style lang="scss" scoped>
.container {
	min-height: 100vh;
	background-color: var(--color-bg);
}

.scroll-content {
	padding: var(--space-lg) var(--space-xl) var(--space-4xl);
	box-sizing: border-box;
}

/* ── 卡片 ── */
.card {
	margin-bottom: var(--space-lg);
	padding: var(--space-xl);
	background-color: var(--color-surface);
	border-radius: var(--radius-xl);
}

.card-head {
	display: flex;
	justify-content: space-between;
	align-items: baseline;
	margin-bottom: var(--space-md);
}

.card-title {
	font-size: 28rpx;
	font-weight: var(--weight-bold);
	color: var(--color-text-heading);
}

.card-side {
	font-size: 22rpx;
	color: var(--color-text-tertiary);
}

/* ── 骨架（与 membership 页同款）── */
.skl {
	background-color: var(--color-surface-raised);
	border-radius: var(--radius-md);
}

.skl-line {
	height: 32rpx;
	margin-bottom: var(--space-md);
}

.skl-chip {
	width: 160rpx;
	height: 48rpx;
	border-radius: var(--radius-full);
	margin-bottom: var(--space-lg);
}

.skl-stat {
	height: 96rpx;
	border-radius: var(--radius-lg);
}

/* ── 称号 hero ── */
.hero {
	background: linear-gradient(135deg, var(--color-accent-light, #fbeedb) 0%, var(--color-surface) 46%);
}

.hero-top {
	display: flex;
	justify-content: space-between;
	align-items: center;
	margin-bottom: var(--space-sm);
}

.hero-label {
	font-size: 24rpx;
	color: var(--color-text-tertiary);
	letter-spacing: 0.08em;
}

.risk-tag {
	padding: var(--space-2xs) var(--space-sm);
	border-radius: var(--radius-full);
}

.risk-tag-text {
	font-size: 22rpx;
	font-weight: var(--weight-semibold);
}

.risk-tag--low {
	background-color: var(--color-success-light);

	.risk-tag-text {
		color: var(--color-success);
	}
}

.risk-tag--mid {
	background-color: var(--color-warning-light, #fbeedb);

	.risk-tag-text {
		color: var(--color-warning, #b45309);
	}
}

.risk-tag--high {
	background-color: var(--color-danger-light);

	.risk-tag-text {
		color: var(--color-danger);
	}
}

.hero-title {
	display: block;
	font-size: 64rpx;
	font-weight: var(--weight-extrabold);
	color: var(--color-text-heading);
	line-height: var(--leading-tight);
	margin-bottom: var(--space-sm);
	/* AI 生成的标题可能是整句：窄屏最多三行，不撑爆 hero 卡 */
	display: -webkit-box;
	-webkit-box-orient: vertical;
	-webkit-line-clamp: 3;
	overflow: hidden;
}

.hero-meta {
	display: block;
	font-size: 24rpx;
	color: var(--color-text-tertiary);
}

/* ── 描述 ── */
.desc-text {
	display: block;
	font-size: 28rpx;
	line-height: var(--leading-relaxed);
	color: var(--color-text);
}

.desc-note {
	display: block;
	margin-top: var(--space-sm);
	font-size: 22rpx;
	color: var(--color-text-tertiary);
}

/* ── 亮点 ── */
.highlight-row {
	display: flex;
	align-items: flex-start;
	gap: var(--space-sm);
	padding: var(--space-xs) 0;
}

.highlight-dot {
	flex-shrink: 0;
	width: 10rpx;
	height: 10rpx;
	border-radius: var(--radius-full);
	background-color: var(--color-accent);
	margin-top: 14rpx;
}

.highlight-text {
	flex: 1;
	font-size: 26rpx;
	line-height: var(--leading-normal);
	color: var(--color-text);
}

/* ── 统计 ── */
.stats-grid {
	display: flex;
	flex-wrap: wrap;
	gap: var(--space-md);
}

.stat-cell {
	width: calc((100% - var(--space-md)) / 2);
	padding: var(--space-md) var(--space-lg);
	background-color: var(--color-bg);
	border-radius: var(--radius-lg);
	box-sizing: border-box;
}

.stat-label {
	display: block;
	font-size: 22rpx;
	color: var(--color-text-tertiary);
	margin-bottom: var(--space-2xs);
}

.stat-value {
	display: block;
	font-family: var(--font-numeric-mixed);
	font-size: 32rpx;
	font-weight: var(--weight-bold);
	color: var(--color-text-heading);
}

.cat-block {
	margin-top: var(--space-lg);
}

.cat-block-title {
	display: block;
	font-size: 24rpx;
	color: var(--color-text-secondary);
	margin-bottom: var(--space-sm);
}

.cat-row {
	display: flex;
	align-items: center;
	gap: var(--space-sm);
	padding: var(--space-xs) 0;
}

.cat-name {
	width: 96rpx;
	font-size: 24rpx;
	color: var(--color-text-secondary);
	/* 多级分类长名窄屏截断，不挤压进度条与占比 */
	overflow: hidden;
	text-overflow: ellipsis;
	white-space: nowrap;
}

.cat-track {
	flex: 1;
	height: 14rpx;
	background-color: var(--color-surface-raised);
	border-radius: var(--radius-full);
	overflow: hidden;
}

.cat-fill {
	height: 100%;
	background-color: var(--color-accent);
	border-radius: var(--radius-full);
}

.cat-share {
	width: 88rpx;
	text-align: right;
	font-family: var(--font-numeric-mixed);
	font-size: 24rpx;
	color: var(--color-text-secondary);
}

/* ── 进度（未达标态）── */
.progress-card {
	background: linear-gradient(135deg, var(--color-accent-light, #fbeedb) 0%, var(--color-surface) 46%);
}

.progress-row {
	display: flex;
	align-items: baseline;
	gap: var(--space-xs);
	margin-bottom: var(--space-sm);
}

.progress-num {
	font-family: var(--font-numeric-mixed);
	font-size: 72rpx;
	font-weight: var(--weight-extrabold);
	color: var(--color-text-heading);
	line-height: 1.05;
}

.progress-sep {
	font-size: 26rpx;
	color: var(--color-text-secondary);
}

.progress-track {
	height: 18rpx;
	background-color: var(--color-surface-raised);
	border-radius: var(--radius-full);
	overflow: hidden;
	margin-bottom: var(--space-md);
}

.progress-fill {
	height: 100%;
	background-color: var(--color-accent);
	border-radius: var(--radius-full);
	transition: width var(--transition-slow, 0.4s) ease;
}

.progress-hint {
	display: block;
	font-size: 24rpx;
	line-height: var(--leading-normal);
	color: var(--color-text-secondary);
}

/* ── 操作区 ── */
.refresh-btn {
	display: flex;
	justify-content: center;
	align-items: center;
	padding: var(--space-lg);
	background-color: var(--color-accent);
	border-radius: var(--radius-lg);
}

.refresh-btn--loading {
	opacity: 0.6;
}

.refresh-text {
	font-size: 30rpx;
	font-weight: var(--weight-bold);
	color: #ffffff;
}

.refresh-hint {
	display: block;
	margin-top: var(--space-sm);
	font-size: 22rpx;
	color: var(--color-text-tertiary);
	text-align: center;
}

.history-toggle {
	margin-top: var(--space-lg);
	padding-top: var(--space-lg);
	border-top: 1rpx solid var(--color-divider);
	/* 展开行触控区不低于 88rpx */
	min-height: 88rpx;
}

.history-toggle-text {
	font-size: 26rpx;
	color: var(--color-text-secondary);
}

.history-list {
	margin-top: var(--space-md);
}

.history-empty {
	padding: var(--space-md) 0;
}

.history-empty-text {
	font-size: 24rpx;
	color: var(--color-text-tertiary);
}

.history-row {
	display: flex;
	justify-content: space-between;
	align-items: center;
	padding: var(--space-sm) 0;
	border-bottom: 1rpx solid var(--color-divider);
}

.history-row:last-child {
	border-bottom: none;
}

.history-left {
	display: flex;
	flex-direction: column;
	gap: var(--space-2xs);
}

.history-title {
	font-size: 26rpx;
	color: var(--color-text);
}

.history-meta {
	font-size: 22rpx;
	color: var(--color-text-tertiary);
}

.history-status {
	font-size: 22rpx;
	color: var(--color-text-tertiary);
}

.history-status--1 {
	color: var(--color-success);
}

.history-status--2 {
	color: var(--color-danger);
}

/* ── 错误重试 ── */
.retry-btn {
	display: inline-flex;
	justify-content: center;
	/* 重试按钮触控区不低于 88rpx */
	min-height: 88rpx;
	padding: var(--space-sm) var(--space-2xl);
	background-color: var(--color-accent);
	border-radius: var(--radius-full);
}

.retry-text {
	font-size: 26rpx;
	color: #ffffff;
	font-weight: var(--weight-semibold);
}
</style>
