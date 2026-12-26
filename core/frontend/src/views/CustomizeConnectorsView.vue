<script setup lang="ts">
// 定制 → 连接器：首页四块，点进去（?open=哪一个）每个连接器单独一页。
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import ConnectorHome from '../components/connectors/ConnectorHome.vue'
import ConnectorPage from '../components/connectors/ConnectorPage.vue'
import { lookOnly, useConnectors } from '../components/connectors/connectors'
import UiEmpty from '../components/ui/UiEmpty.vue'

const route = useRoute()
const data = useConnectors()
const readOnly = computed(lookOnly)
const opened = computed(() => data.items.value.find(item => item.about.key === route.query.open))
</script>

<template>
  <UiEmpty v-if="data.loading.value" text="正在读取…" role="status" />
  <UiEmpty v-else-if="data.failed.value" text="没读到，请刷新再看" role="alert" />
  <ConnectorPage v-else-if="opened" :key="opened.about.key" :item="opened" :data="data" :read-only="readOnly" />
  <ConnectorHome v-else :data="data" />
</template>
