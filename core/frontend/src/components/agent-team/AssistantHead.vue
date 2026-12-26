<script setup lang="ts">
// 助手那一页的页头：像素头像、名字、哪来的。
import { onMounted, ref, watch } from 'vue'
import UiTag from '../ui/UiTag.vue'
import { drawAvatar } from './officeScene'

const props = defineProps<{ name: string; figure?: string | null; from?: string }>()
const avatar = ref<HTMLCanvasElement | null>(null)
const draw = () => { if (avatar.value) drawAvatar(avatar.value, props.figure) }
onMounted(draw)
watch(() => props.figure, draw)
</script>

<template>
  <h2 class="assistant-head"><canvas ref="avatar" width="24" height="24" aria-hidden="true"></canvas>{{ name }}<UiTag v-if="from" meaning="info" quiet>{{ from }}</UiTag></h2>
</template>

<style scoped>
.assistant-head { display: flex; align-items: center; gap: var(--ds-space-3); margin: 0 0 var(--ds-space-3); font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.assistant-head canvas { flex: none; width: 36px; height: 36px; image-rendering: pixelated; }
</style>
