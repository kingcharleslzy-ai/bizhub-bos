<script setup lang="ts">
// 收哪些群：机器人见过的群都列出来，打开的才收。平台没给群名的，先请人起个名。
import { ref } from 'vue'
import { Switch } from 'frappe-ui'
import { snapshotDateTime } from '@bizhub-shared/snapshotFreshness'
import { setIntakeGroup } from '../../api'
import { requestCardAction } from '../../composables/useCardActions'
import UiCard from '../ui/UiCard.vue'
import { errorText, type Group } from './connectors'

const props = defineProps<{ channel: string; groups: Group[]; canEdit: boolean }>()
const emit = defineEmits<{ changed: [] }>()
const busy = ref('')
const failed = ref('')
const seen = (group: Group) => (group.at ? `${group.sender || '有人'} ${snapshotDateTime(group.at)} 发过` : '')

async function toggle(group: Group, enabled: boolean) {
  failed.value = ''
  const save = async (name = '') => {
    await setIntakeGroup({ channel: props.channel, group: group.id, enabled, name })
    emit('changed')
  }
  if (enabled && !group.name) {
    await requestCardAction({ title: '收这个群', description: `平台没给群名。${seen(group)}`, confirmLabel: '开始收',
      fields: [{ key: 'name', label: '给它起个名字', required: true }], run: values => save(values.name) })
    return
  }
  busy.value = group.id
  try { await save() } catch (error) { failed.value = errorText(error, '没保存成功，请再试一次') } finally { busy.value = '' }
}
</script>

<template>
  <UiCard title="收哪些群" subtitle="打开的才收，没打开的不留内容">
    <p v-if="!groups.length" class="groups__note">还没见到群。机器人进群以后，在群里说一句，群就会列在这里</p>
    <ul v-else class="groups">
      <li v-for="group in groups" :key="group.id">
        <div><span>{{ group.name || '没有群名的群' }}</span><small>{{ seen(group) }}</small></div>
        <span v-if="group.on_server" class="groups__note">一直在收</span>
        <Switch v-else :model-value="group.enabled" :disabled="!canEdit || Boolean(busy)" :aria-label="`收${group.name || '没有群名的群'}`" @update:model-value="toggle(group, $event)" />
      </li>
    </ul>
    <p v-if="failed" class="groups__failed" role="alert">{{ failed }}</p>
  </UiCard>
</template>

<style scoped>
.groups { margin: 0; padding: 0; list-style: none; }
.groups li { display: flex; align-items: center; justify-content: space-between; gap: var(--ds-space-3); padding: var(--ds-space-3) 0; border-top: 1px solid var(--ds-line); }
.groups li:first-child { padding-top: 0; border-top: 0; }
.groups div { display: grid; gap: 2px; min-width: 0; font-size: var(--ds-fs-body); overflow-wrap: anywhere; }
.groups small, .groups__note { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.groups li > :last-child { flex: none; }
.groups__failed { margin: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
</style>
