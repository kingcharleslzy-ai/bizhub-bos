<script setup lang="ts">
// 改过什么（所有者 12-24 点头的样图）：谁、什么时候、把什么改成了什么，能撤回。最新那条的“撤回”一直在，别的鼠标移上去才出来。
import { computed, ref } from 'vue'
import { Button, toast } from 'frappe-ui'
import { publishPageWrite } from '../api'
import { requestCardAction } from '../composables/useCardActions'
import { currentUser } from '../erpnext/accounts'
import { siteAgeSeconds, usePeople } from '../erpnext/documents'
import { errorText } from '../components/connectors/connectors'
import { isReactivePhoneSurface } from '../components/settings/settingsSurface'
import UiCard from '../components/ui/UiCard.vue'
import type { Change } from '../components/customize/changeLog'
import CustomizeRow from '../components/customize/CustomizeRow.vue'

const props = defineProps<{ changes: Change[]; more: boolean; loading: boolean; failed: boolean }>()
const emit = defineEmits<{ more: []; retry: [] }>()

const { say } = usePeople(() => [currentUser(), ...new Set(props.changes.map(change => change.who))])
// 笔记里记的是人名，别处是账号；两种都认得出是不是本人。
const name = (who: string) => (who === currentUser() || who === say(currentUser()) ? '您' : say(who))
function when(at: string) {
  const age = siteAgeSeconds(at)
  if (age < 60) return '刚刚'
  if (age < 3600) return `${Math.floor(age / 60)} 分钟前`
  return age < 300 * 86400 ? at.slice(5, 16) : at.slice(0, 10)
}
const newest = computed(() => props.changes.find(change => change.back)?.id)
const busy = ref('')

async function takeBack(change: Change) {
  busy.value = change.id
  try {
    const { since, run } = await change.back!()
    const done = !since ? await run().then(() => true) : await requestCardAction({
      title: '撤回这一条', description: `${change.text}。${since}。`, fields: [], confirmLabel: '还是撤回', run })
    if (done) toast.success('已撤回')
  } catch (error) {
    toast.error(errorText(error, '没撤回成功，请再试一次'))
  } finally {
    busy.value = ''
    publishPageWrite()
  }
}
</script>

<template>
  <UiCard class="customize-card" title="改过什么">
    <ul v-if="changes.length">
      <CustomizeRow v-for="change in changes" :key="change.id" :title="change.text" :note="`${name(change.who)}　${when(change.at)}`">
        <Button v-if="!isReactivePhoneSurface() && change.back" variant="outline" size="md" class="change-back" :class="{ 'change-back--always': change.id === newest }" :disabled="Boolean(busy) || loading || failed" @click="takeBack(change)">
          {{ busy === change.id ? '正在撤回…' : '撤回' }}
        </Button>
      </CustomizeRow>
    </ul>
    <p v-else-if="loading" role="status">正在读取…</p>
    <p v-if="failed" role="alert">改动记录没读到。<Button variant="ghost" size="xs" @click="emit('retry')">再试一次</Button></p>
    <p v-else-if="!loading && !changes.length">还没改过。</p>
    <Button v-if="more" variant="ghost" size="xs" class="change-more" :disabled="loading" @click="emit('more')">再看更早的</Button>
  </UiCard>
</template>

<style scoped>
.change-more { margin-top: var(--ds-space-3); }
@media (hover: hover) {
  .change-back:not(.change-back--always) { opacity: 0; }
  .customize-row:hover .change-back, .change-back:focus-visible { opacity: 1; }
}
</style>
