<script setup lang="ts">
// 一步步来：去哪、点什么、抄什么；要扫、要填、要取的那一步把格子放在原地，不用来回翻。
// 连接器页一次列全，聊天里的流程卡一次给一步，同一份。
import { Button } from 'frappe-ui'
import ConnectorForm from './ConnectorForm.vue'
import CopyText from './CopyText.vue'
import ScanCode from './ScanCode.vue'
import type { Step } from './connectors'
import type { ConnectorSetup } from './connectorSetup'

const props = defineProps<{ steps: Step[]; setup?: ConnectorSetup }>()
const emit = defineEmits<{ saved: [message: string] }>()
const { about, canFill, cannotFill, way, server, fields, fill, busy, said, register, prepare, byHand } = props.setup ?? ({} as ConnectorSetup)
</script>

<template>
  <ol class="steps">
    <li v-for="step in steps" :key="step.t">
      <div>
        <b>{{ step.t }}</b>
        <p v-if="step.d">{{ step.d }}</p>
        <img v-if="step.qr" class="steps__qr" :src="step.qr" alt="加好友的码" />
        <slot v-if="step.slot" :name="step.slot" />
        <Button v-if="step.link" variant="ghost" size="xs" :href="step.link[1]" icon-right="lucide-arrow-right">{{ step.link[0] }}</Button>
        <Button v-if="step.go" variant="ghost" size="xs" :route="step.go[1]" icon-right="lucide-arrow-right">{{ step.go[0] }}</Button>
        <CopyText v-if="step.copy" :text="step.copy" />
        <template v-if="step.register && register">
          <CopyText label="服务器地址" :text="register.address" />
          <CopyText label="公钥" :text="register.public_key" />
        </template>
        <Button v-else-if="step.register && canFill" variant="outline" size="md" :disabled="Boolean(busy)" @click="prepare">{{ busy === 'register' ? '正在取…' : '取出这两样' }}</Button>
        <p v-if="(step.form || step.scan) && !canFill">{{ cannotFill }}</p>
        <ConnectorForm v-else-if="step.form" :key="`${about.key}-${way}`" :target="about.key" :fields="fields" :also="server ? { server } : undefined" :fill="fill" @start="said = null" @saved="emit('saved', $event)" />
        <ScanCode v-else-if="step.scan" :key="about.key" :target="about.key" @start="said = null" @saved="emit('saved', $event)" @unsupported="byHand" />
      </div>
    </li>
  </ol>
</template>

<style scoped>
.steps { display: grid; gap: var(--ds-space-4); margin: 0; padding: 0; list-style: none; counter-reset: step; }
.steps li { display: grid; grid-template-columns: 24px minmax(0, 1fr); gap: var(--ds-space-3); }
.steps li::before { counter-increment: step; content: counter(step); display: grid; place-items: center; width: 22px; height: 22px; border-radius: 50%; background: var(--ds-neutral-bg); color: var(--ds-secondary); font-size: var(--ds-fs-tag); }
.steps li > div { display: grid; justify-items: start; gap: var(--ds-space-1); min-width: 0; }
.steps b { font-size: var(--ds-fs-body); font-weight: var(--ds-weight-regular); }
.steps p { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); line-height: 1.6; }
.steps__qr { width: 160px; aspect-ratio: 1; margin-top: var(--ds-space-1); border: 1px solid var(--ds-line); border-radius: var(--ds-radius); }
.steps .copy, .steps :deep(.fill) { width: 100%; }
</style>
