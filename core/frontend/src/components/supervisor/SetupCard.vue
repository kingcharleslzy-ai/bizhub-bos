<script setup lang="ts">
// 总管弹出来的流程卡。总管只说弹哪一张（连接器的名字），别的都由卡自己去读连接器页那份数：换一个助手引擎，卡不用动。
import { computed, ref } from 'vue'
import ConnectorFlow from '../connectors/ConnectorFlow.vue'
import { useConnectors } from '../connectors/connectors'
import UiButton from '../ui/UiButton.vue'
import { hasPermission } from '@/stores/auth'

const props = defineProps<{ name: string; label: string }>()
const data = useConnectors()
const item = computed(() => data.items.value.find(one => one.about.key === props.name))
const closed = ref(false)
</script>

<template>
  <p v-if="closed" class="setup-line">{{ label }}先放着了。<UiButton variant="link" @click="closed = false">接着弄</UiButton></p>
  <p v-else-if="data.loading.value || !data.settled.value" class="setup-line" role="status">正在看{{ label }}现在怎样…</p>
  <!-- 手机上也能办：连接器页在手机上只看不改，是因为整页太长；这里一次一步，放得下。 -->
  <ConnectorFlow v-else-if="item" :item="item" :data="data" :read-only="!hasPermission('operations.write')" @close="closed = true" />
  <p v-else class="setup-line" role="alert">没读到{{ label }}现在怎样。<UiButton variant="link" @click="data.refresh()">再读一次</UiButton></p>
</template>

<style scoped>
.setup-line { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
</style>
