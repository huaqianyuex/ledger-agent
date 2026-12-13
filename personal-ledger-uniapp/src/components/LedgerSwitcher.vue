<template>
	<view class="ledger-switcher">
		<picker
			mode="selector"
			:range="ledgerNames"
			:value="activeIndex"
			@change="onChange"
		>
			<view class="ledger-pill">
				<text class="ledger-name">{{ activeName }}</text>
				<text class="ledger-arrow">⌄</text>
			</view>
		</picker>
	</view>
</template>

<script>
import { useLedgerStore } from '../utils/store'

export default {
	name: 'LedgerSwitcher',
	setup() {
		const store = useLedgerStore()
		return { store }
	},
	computed: {
		ledgers() { return this.store.ledgers },
		ledgerNames() { return this.ledgers.map((x) => x.type === 'personal' ? '个人账本' : x.name) },
		activeIndex() {
			const index = this.ledgers.findIndex((x) => x.id === this.store.activeLedgerId)
			return index < 0 ? 0 : index
		},
		activeName() { return this.ledgerNames[this.activeIndex] || '个人账本' },
	},
	mounted() {
		this.store.fetchLedgers()
	},
	methods: {
		onChange(e) {
			const ledger = this.ledgers[Number(e.detail.value)]
			if (ledger) this.store.switchLedger(ledger.id)
		},
	},
}
</script>

<style scoped>
.ledger-switcher { display: flex; align-items: center; }
.ledger-pill {
	display: flex; align-items: center; gap: 8rpx;
	padding: 10rpx 18rpx; border-radius: var(--radius-full);
	background: var(--color-surface); border: 1rpx solid var(--color-border);
	max-width: 300rpx;
}
.ledger-name { font-size: var(--font-size-sm); color: var(--color-text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ledger-arrow { color: var(--color-text-tertiary); font-size: var(--font-size-sm); }
</style>
