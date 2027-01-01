<script setup lang="ts">
// “投一张”的面板（电脑右侧抽屉、手机底部抽屉共用）：选文件或拖进来 → 交给读单 → 原地看到结果 → 再投或撤回。
// 回执从“正在看”跟着读单状态变到结果；读完直接记，记不了的停在待办里，不在这里确认。
import { Button, Textarea } from 'frappe-ui'
import FileDrop from './FileDrop.vue'
import IntakeResult from './IntakeResult.vue'
import { computed } from 'vue'
import { INTAKE_ACCEPT, INTAKE_MAX_FILES, useDirectIntake, useSubmissionDetail } from '@/erpnext/directIntake'
import { hasPermission } from '@/stores/auth'

const props = withDefaults(defineProps<{ mobile?: boolean }>(), { mobile: false })
const intake = useDirectIntake()
const size = (bytes: number) => bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`
const receipt = computed(() => intake.receipt.value)
const read = useSubmissionDetail(() => receipt.value?.receipt)
const recalled = computed(() => receipt.value?.media_status === 'recalled')
</script>

<template>
  <div class="intake" :class="{ 'intake--mobile': props.mobile }">
    <template v-if="!receipt">
      <FileDrop :accept="INTAKE_ACCEPT" multiple :disabled="intake.busy.value || intake.halfway.value"
        :button="props.mobile ? '拍照或从相册选' : '选文件'" @select="intake.add">
        {{ props.mobile ? `可多选，一次最多 ${INTAKE_MAX_FILES} 张，每张不超过 10 MB` : `或把送货单、发票、表格拖到这里，一次最多 ${INTAKE_MAX_FILES} 件，每件不超过 10 MB` }}
      </FileDrop>

      <ul v-if="intake.files.value.length" class="intake__files" aria-label="要交的原件">
        <li v-for="(file, index) in intake.files.value" :key="`${file.name}:${file.size}:${index}`">
          <span>{{ file.name }}</span><small>{{ size(file.size) }}</small>
          <small v-if="intake.halfway.value && index < intake.taken.value">已收下</small>
          <Button v-else variant="ghost" size="xs" :disabled="!intake.canRemove(index)" @click="intake.remove(index)">移除</Button>
        </li>
      </ul>
      <p v-if="intake.problem.value" class="intake__error" role="alert">{{ intake.problem.value }}</p>

      <Textarea v-if="intake.files.value.length" v-model="intake.note.value" class="intake__note" size="md" variant="outline" label="补一句（可不填）" :rows="2" maxlength="4000" :disabled="intake.busy.value || intake.phase.value === 'failed'" placeholder="比如：这是今天到的第二批" />

      <p v-if="intake.error.value" class="intake__error" role="alert">{{ intake.error.value }}</p>
      <div class="intake__actions">
        <Button variant="solid" size="md" :disabled="!intake.files.value.length || Boolean(intake.problem.value) || intake.busy.value" @click="intake.submit()">
          {{ intake.phase.value === 'sending' ? (intake.halfway.value ? `正在交，还有 ${intake.unsent.value} 张…` : '正在交…') : intake.phase.value === 'failed' ? (intake.halfway.value && intake.error.value === '' ? '接着交' : '重试') : '交给读单' }}
        </Button>
        <Button v-if="intake.halfway.value && !intake.busy.value" variant="outline" size="md" @click="intake.stopHere()">不交了，看收下的</Button>
      </div>
    </template>

    <section v-else class="intake__receipt">
      <p v-if="recalled" role="status">已撤回</p>
      <IntakeResult v-else-if="read.data.value" :detail="read.data.value" :mobile="props.mobile" />
      <p v-else-if="read.missed.value" role="status">收到了，暂时看不到读到哪了，正在自己再试。<Button variant="ghost" size="xs" @click="read.refresh()">再看一次</Button></p>
      <p v-else role="status">收到了，正在看</p>
      <Button v-if="!recalled && read.data.value?.needs_reader && hasPermission('operations.write')" variant="ghost" size="xs" route="/customize/connectors" icon-right="lucide-arrow-right">去接大模型</Button>
      <small v-if="!recalled">可以关掉这里，结果在首页和工作台也看得到。收件编号 {{ receipt.receipt }}，{{ receipt.item_count }} 件</small>
      <p v-if="intake.error.value" class="intake__error" role="alert">{{ intake.error.value }}</p>
      <div class="intake__actions">
        <Button variant="outline" size="md" :disabled="intake.busy.value" @click="intake.reset()">再投一张</Button>
        <Button v-if="!recalled" variant="ghost" size="xs" :disabled="intake.busy.value" @click="intake.recall()">
          {{ intake.phase.value === 'recalling' ? '正在撤回…' : '撤回' }}
        </Button>
      </div>
    </section>
  </div>
</template>

<style scoped>
.intake { display: grid; gap: var(--ds-space-3); font-size: var(--ds-fs-body); }
.intake__files { display: grid; gap: 4px; margin: 0; padding: 0; list-style: none; }
.intake__files li { display: flex; align-items: center; gap: 10px; min-height: 36px; }
.intake__files span { flex: 1 1 auto; min-width: 0; overflow-wrap: anywhere; }
.intake__files small { flex: none; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
/* 手机上小于 16 的字，一点输入框整页会放大。 */
:deep(.intake__note textarea) { font-size: 16px; }
.intake__actions { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.intake__error { margin: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.intake__receipt { display: grid; justify-items: start; gap: var(--ds-space-3); }
.intake__receipt p { margin: 0; }
.intake__receipt small { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
/* 手机抽屉里所有按钮（选文件、移除、回执操作）点按高度都够 44。 */
.intake--mobile :deep(button) { min-height: 44px; }
</style>
