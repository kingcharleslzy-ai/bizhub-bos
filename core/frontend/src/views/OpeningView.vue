<script setup lang="ts">
import { Badge, Button, TabButtons } from 'frappe-ui'
import { computed, onBeforeUnmount, ref } from 'vue'
import { useRouter } from 'vue-router'
import BosMark from '@/components/BosMark.vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiFilterBar from '@/components/ui/UiFilterBar.vue'
import UiCard from '@/components/ui/UiCard.vue'
import UiEmpty from '@/components/ui/UiEmpty.vue'
import { desktopDeskRole } from '@/components/settings/settingsSurface'
import TaxIntake from '@/components/opening/TaxIntake.vue'
import StatementImport from '@/components/opening/StatementImport.vue'
import ExpenseClaim from '@/components/opening/ExpenseClaim.vue'
import { financeWrite, useReview } from '@/components/opening/review'
import { taxReadable, useOpeningProgress } from '@/erpnext/opening'
import { canSeeBossFigures } from '@/erpnext/bossFigures'
import { deskSiteUrl } from '@/erpnext/documents'
import { erpnextBoot } from '@/erpnext/session'
import { writeReady } from '@/erpnext/write/gate'
import {
  authEpoch,
  currentSiteStage,
  hasPermission,
  reverifySession,
  siteBackupWarning,
} from '@/stores/auth'
import { ownerMaskingOn, privacyLocked, setOwnerMasking } from '@/privacyMask'

const ONLINE_DEMO_URL = 'https://qilinshuzhi.com/bizhub/try'
// 老账期初直达 ERPNext 自带页面，按依赖先后排：库存、往来欠款、其余科目。
const OPENING_PAGES: [label: string, path: string][] = [
  ['期初库存', 'stock-reconciliation/new?purpose=Opening+Stock'],
  ['期初应收应付', 'opening-invoice-creation-tool'],
  ['期初余额分录', 'journal-entry/new?voucher_type=Opening+Entry&is_opening=Yes'],
]
// 基础档案直达 ERPNext 自带的“数据导入”（模板、列对应、预览、逐行报错和重试都在那页）；按依赖先后排，价目最后。
const MASTER_IMPORTS: [label: string, doctype: string][] = [
  ['计量单位', 'UOM'], ['仓库', 'Warehouse'], ['货品', 'Item'], ['客户', 'Customer'], ['供应商', 'Supplier'], ['价目', 'Item Price'],
]
const importUrl = (doctype: string) =>
  deskSiteUrl(`/desk/data-import/new?${new URLSearchParams({ reference_doctype: doctype, import_type: 'Insert New Records' })}`)
const canImportOpening = computed(() => financeWrite.value && !!desktopDeskRole())
const canImportMasters = computed(() => financeWrite.value && desktopDeskRole() === 'System Manager')
const router = useRouter()
const { progress, mode, read } = useOpeningProgress()
const company = computed(() => erpnextBoot.value?.default_company)
const stagedGate = computed(() => currentSiteStage.value !== null && currentSiteStage.value !== 'live')

const siteOrigin = computed(() => (typeof window !== 'undefined' ? window.location.origin : ''))
const aiBootstrapPrompt = computed(() =>
  `我正在搭建必知企业系统（网址：${siteOrigin.value}）。请先读取 ${siteOrigin.value}/app/llms.txt（或服务器上已安装的 plugins/bizhub-core/skills/bizhub-bootstrap/SKILL.md），按手册先确认管理员已批准本站开始记账，再用我授权给你的开发者账号接入，帮我完成公司建账、业务开关配置、自定义栏位、打印单据与期初数据导入。全程请不要在聊天框向我索取任何管理员密码。`,
)

const promptCopied = ref(false)
const promptCopyError = ref('')
let copyTimer: number | undefined

async function copyBootstrapPrompt() {
  promptCopyError.value = ''
  try {
    await navigator.clipboard.writeText(aiBootstrapPrompt.value)
    promptCopied.value = true
    window.clearTimeout(copyTimer)
    copyTimer = window.setTimeout(() => { promptCopied.value = false }, 2400)
  } catch {
    promptCopied.value = false
    promptCopyError.value = '未能自动复制，请直接选中文本框内容复制。'
  }
}

const recheckingStage = ref(false)
const stageRecheckHint = ref('')
async function handleRecheckStage() {
  if (recheckingStage.value) return
  recheckingStage.value = true
  stageRecheckHint.value = ''
  try {
    const nextStatus = await reverifySession()
    if (nextStatus === 'ok') {
      await router.replace('/')
      return
    }
    if (nextStatus === 'unauthorized') {
      await router.replace('/login')
      return
    }
    if (currentSiteStage.value && currentSiteStage.value !== 'live') {
      stageRecheckHint.value = '站点仍处于当前阶段，请完成服务器操作后再试。'
    }
  } finally {
    recheckingStage.value = false
  }
}

onBeforeUnmount(() => window.clearTimeout(copyTimer))

interface ZeroPlan { status?: string; zero_opening_confirmed?: boolean }
interface ZeroOutcome { status: string; zero_opening_confirmed?: boolean; mode?: string }
const zeroReview = useReview<ZeroPlan, ZeroOutcome>(
  () => [company.value, mode.value],
  () => ({ action: 'opening/zero', data: {} }),
)

async function confirmZeroOpening() {
  await zeroReview.submit(true)
  if (zeroReview.result.value) {
    read.refresh()
  }
}

const workflowConflicts = computed(() =>
  progress.value?.steps.flatMap(step => step.facts.workflow_conflicts || []) || [],
)

const tabs = computed(() => [
  // 开箱是老板的事，财务看得到经营数字也不给这一页；账已经开好，只有还能进账本后台导资料的人用得着。
  { value: 'setup', label: '开箱建账', visible: canSeeBossFigures.value && hasPermission('operations.read')
    && (!!desktopDeskRole() || mode.value === 'undecided') },
  { value: 'tax', label: '数电票', visible: taxReadable.value },
  { value: 'funds', label: '导入资金流水', visible: financeWrite.value || hasPermission('sales.read') },
  { value: 'expense', label: '费用报销', visible: writeReady.value && hasPermission('procurement.write') },
].filter(tab => tab.visible))
const selected = ref('')
const tab = computed(() => tabs.value.find(item => item.value === selected.value)?.value || tabs.value[0]?.value)
</script>

<template>
  <main v-if="stagedGate" class="stage-gate">
    <section class="stage-shell" aria-labelledby="stage-heading">
      <header class="stage-head">
        <BosMark class="stage-mark" />
        <div>
          <h1 id="stage-heading">必知企业系统</h1>
          <Badge v-if="currentSiteStage === 'new_install'" theme="amber">第 0 步：装完由管理员批准一次即可开始记账</Badge>
          <Badge v-else-if="currentSiteStage === 'backup_pending_drill'" theme="blue">已完成备份，待恢复验通激活</Badge>
          <Badge v-else-if="currentSiteStage === 'backup_lease_expired'" theme="red">异地备份租约已到期</Badge>
          <Badge v-else-if="currentSiteStage === 'recovered_paused'" theme="amber">灾备还原核对暂停中</Badge>
          <Badge v-else theme="red">站点状态待核实</Badge>
        </div>
      </header>

      <template v-if="currentSiteStage === 'new_install' || currentSiteStage === 'backup_pending_drill'">
        <UiCard v-if="currentSiteStage === 'backup_pending_drill'" title="已完成备份，下一步：运行恢复验通激活正式账本">
          <div class="flow">
            <p>本站已完成首次异地加密备份，请在服务器运行异地快照恢复验通并执行激活重启，完成后即可登录正式账本。</p>
            <div class="actions">
              <Button variant="solid" size="md" :disabled="recheckingStage" @click="handleRecheckStage">
                {{ recheckingStage ? '正在核对…' : '已完成恢复验通，进入系统' }}
              </Button>
            </div>
          </div>
        </UiCard>

        <UiCard title="复制一句话交给你的智能助手，从零配好系统">
          <div class="flow">
            <pre class="prompt-box"><code>{{ aiBootstrapPrompt }}</code></pre>
            <small>装站与批准开用需在服务器终端或授予助手远程连接权限执行；日常配置与导账可在办公电脑远程连接。</small>
            <div class="actions">
              <Button :variant="currentSiteStage === 'new_install' ? 'solid' : 'outline'" size="md" @click="copyBootstrapPrompt">
                {{ promptCopied ? '已复制引导语' : '复制引导语' }}
              </Button>
              <Button v-if="currentSiteStage === 'new_install'" variant="outline" size="md" :disabled="recheckingStage" @click="handleRecheckStage">
                {{ recheckingStage ? '正在核对…' : '重新核对开用状态' }}
              </Button>
              <span class="copy-feedback" role="status" :data-visible="promptCopied || !!promptCopyError">
                {{ promptCopyError || (promptCopied ? '已复制到剪贴板' : '') }}
              </span>
            </div>
          </div>
        </UiCard>

        <div class="entry-grid">
          <UiCard title="在线体验样板厂">
            <div class="flow">
              <Button variant="outline" size="md" :href="ONLINE_DEMO_URL" icon-right="lucide-arrow-right">
                新窗口打开在线样板厂
              </Button>
            </div>
          </UiCard>
          <UiCard title="免智能助手，极简保底手工开账">
            <div class="flow">
              <small>管理员批准开用并登录后，直接零期初开工，或在账本自带页面批量导入老账期初。</small>
            </div>
          </UiCard>
        </div>
      </template>

      <UiCard v-else-if="currentSiteStage === 'backup_lease_expired'" title="异地加密备份租约已到期，业务访问已暂停">
        <div class="flow">
          <p>本站曾经激活正式账本，但最近一次异地加密备份租约已过期。为保护正式账务数据，当前暂停读写，请在服务器执行异地加密备份续期。</p>
          <div class="actions">
            <Button variant="solid" size="md" :disabled="recheckingStage" @click="handleRecheckStage">
              {{ recheckingStage ? '正在核对…' : '重新核对备份续期状态' }}
            </Button>
          </div>
        </div>
      </UiCard>

      <UiCard v-else-if="currentSiteStage === 'recovered_paused'" title="灾备还原已完成，等待核对后恢复营业">
        <div class="flow">
          <p>本站刚从备份快照还原并处于受控暂停核对态。请管理员在服务器完成还原账目核对并执行恢复放行命令后再进入工作台。</p>
          <div class="actions">
            <Button variant="solid" size="md" :disabled="recheckingStage" @click="handleRecheckStage">
              {{ recheckingStage ? '正在核对…' : '重新核对站点状态' }}
            </Button>
          </div>
        </div>
      </UiCard>

      <UiCard v-else title="站点状态未确认，已安全暂停访问">
        <div class="flow">
          <p>当前未读取到受认可的站点运行阶段，已按安全默认暂停访问。请管理员在服务器核查站点状态。</p>
          <div class="actions">
            <Button variant="solid" size="md" :disabled="recheckingStage" @click="handleRecheckStage">
              {{ recheckingStage ? '正在核对…' : '重新核对站点状态' }}
            </Button>
          </div>
        </div>
      </UiCard>

      <p v-if="stageRecheckHint" role="status">{{ stageRecheckHint }}</p>
    </section>
  </main>

  <div v-else class="opening">
    <UiPageHeader title="开箱与财务">
      <template #summary>{{ company }}</template>
      <template #actions><Button v-if="ownerMaskingOn" variant="outline" size="md" @click="setOwnerMasking(false)">显示金额</Button></template>
    </UiPageHeader>
    <p v-if="siteBackupWarning" role="alert">{{ siteBackupWarning }}</p>
    <UiFilterBar v-if="tab" label="办理事项" :refresh="tab === 'setup'" :refreshing="read.refreshing.value" @refresh="read.refresh()">
      <template #lead><TabButtons :model-value="tab" :options="tabs" @update:model-value="selected = $event" /></template>
    </UiFilterBar>
    <UiEmpty v-if="!company || !tab" text="当前公司或账号没有可用的办理入口" />
    <UiEmpty v-else-if="privacyLocked" text="金额已遮住，暂不展示办理资料" />
    <div v-else :key="[authEpoch, company, tab].join(':')" class="flow">
      <template v-if="tab === 'setup'">
        <p v-for="conflict in workflowConflicts" :key="conflict" role="alert">{{ conflict }}</p>

        <UiCard title="复制一句话交给你的智能助手，从零配好系统">
          <div class="flow">
            <pre class="prompt-box"><code>{{ aiBootstrapPrompt }}</code></pre>
            <div class="actions">
              <Button variant="solid" size="md" @click="copyBootstrapPrompt">
                {{ promptCopied ? '已复制引导语' : '复制引导语' }}
              </Button>
              <span class="copy-feedback" role="status" :data-visible="promptCopied || !!promptCopyError">
                {{ promptCopyError || (promptCopied ? '已复制到剪贴板' : '') }}
              </span>
            </div>
          </div>
        </UiCard>

        <div class="entry-grid">
          <UiCard title="在线体验样板厂">
            <div class="flow">
              <Button variant="outline" size="md" :href="ONLINE_DEMO_URL" icon-right="lucide-arrow-right">
                新窗口打开在线样板厂
              </Button>
            </div>
          </UiCard>

          <UiCard title="免智能助手，极简保底手工开账">
            <div class="flow">
              <div class="actions">
                <Badge v-if="mode === 'opened'" theme="green">已导入老账期初</Badge>
                <Badge v-else-if="mode === 'new_books'" theme="green">零期初新账已启用</Badge>
                <Badge v-else-if="read.error.value" theme="amber">开账状态待刷新</Badge>
                <Badge v-else-if="!progress">正在读取开账状态…</Badge>
                <template v-else-if="financeWrite && mode === 'undecided'">
                  <Button
                    v-if="!zeroReview.preview.value || zeroReview.result.value" variant="outline" size="md"
                    :disabled="zeroReview.busy.value"
                    @click="zeroReview.submit()"
                  >
                    {{ zeroReview.busy.value ? '正在核对…' : '零期初直接开工' }}
                  </Button>
                  <Button
                    v-else variant="outline" size="md"
                    :disabled="zeroReview.busy.value"
                    @click="confirmZeroOpening"
                  >
                    {{ zeroReview.busy.value ? '正在确认…' : '确认零期初直接开工' }}
                  </Button>
                </template>
              </div>
              <p v-if="zeroReview.error.value" role="alert">{{ zeroReview.error.value }}</p>
            </div>
          </UiCard>
        </div>

        <UiCard v-if="canImportMasters && mode" title="基础档案导入">
          <div class="actions">
            <Button v-for="[label, doctype] in MASTER_IMPORTS" :key="doctype" variant="outline" size="md" :href="importUrl(doctype)" icon-right="lucide-arrow-right">{{ label }}</Button>
          </div>
        </UiCard>
        <UiCard v-if="canImportOpening && mode && mode !== 'new_books'" title="老账期初">
          <div class="actions">
            <Button v-for="[label, path] in OPENING_PAGES" :key="path" variant="outline" size="md" :href="deskSiteUrl(`/desk/${path}`)" icon-right="lucide-arrow-right">{{ label }}</Button>
          </div>
        </UiCard>
      </template>
      <TaxIntake v-else-if="tab === 'tax'" />
      <StatementImport v-else-if="tab === 'funds'" />
      <template v-else-if="tab === 'expense'">
        <UiEmpty v-if="progress?.steps.find(s => s.step === 2)?.facts.hrms" text="已启用人事模块，请使用员工报销单" />
        <ExpenseClaim v-else />
      </template>
    </div>
  </div>
</template>

<style scoped>
.stage-gate { display:grid; min-height:100dvh; place-items:center; padding:var(--ds-space-6) var(--ds-space-4); background:var(--ds-bg); }
.stage-shell { display:grid; width:min(760px,100%); gap:var(--ds-space-4); }
.stage-head { display:flex; align-items:center; gap:var(--ds-space-3); }
.stage-head h1 { margin:0 0 var(--ds-space-1); font-size:var(--ds-fs-title); font-weight:var(--ds-weight-strong); color:var(--ds-text); }
.stage-mark { width:36px; height:auto; flex:none; color:var(--ds-text); }
.opening, .opening :deep(.flow), .stage-shell :deep(.flow) { display:grid; min-width:0; align-content:start; gap:var(--ds-space-4); overflow-wrap:anywhere; }
.opening :deep(.flow > :is(a, button)), .stage-shell :deep(.flow > :is(a, button)) { justify-self:start; }
.entry-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(280px,100%),1fr)); gap:var(--ds-space-4); }
.prompt-box { margin:0; padding:var(--ds-space-3); border:1px solid var(--ds-line); border-radius:var(--ds-radius); background:var(--ds-card-soft); color:var(--ds-text); font-size:var(--ds-fs-caption); line-height:1.6; white-space:pre-wrap; overflow-wrap:anywhere; }
.copy-feedback { color:var(--ds-secondary); font-size:var(--ds-fs-caption); opacity:0; transition:opacity var(--ds-motion-fast) var(--ds-ease-out); }
.copy-feedback[data-visible="true"] { opacity:1; }
.opening :deep(small), .stage-shell :deep(small) { display:block; color:var(--ds-muted); font-size:var(--ds-fs-caption); }
.opening :deep(strong), .stage-shell :deep(strong) { font-weight:var(--ds-weight-medium); }
.opening :deep(.fields), .opening :deep(.actions), .stage-shell :deep(.actions) { display:flex; flex-wrap:wrap; align-items:end; gap:var(--ds-space-3); }
.opening :deep(.actions), .stage-shell :deep(.actions) { align-items:center; }
.opening :deep(label) { display:grid; gap:6px; color:var(--ds-secondary); font-size:var(--ds-fs-caption); max-width:100%; }
.opening :deep(.ui-filter-bar label) { display:inline-flex; align-items:center; gap:var(--ds-space-2); }
.opening :deep(p), .stage-shell :deep(p) { margin:0; color:var(--ds-text); font-size:var(--ds-fs-body); }
.opening :deep([role=alert]:not(.text-ink-red-7)), .stage-shell :deep([role=alert]:not(.text-ink-red-7)) { color:var(--ds-warn); font-size:var(--ds-fs-caption); }
.opening :deep(.sheet) { overflow:auto; max-height:395px; }
.opening :deep(table) { width:100%; border-collapse:collapse; text-align:left; font-size:var(--ds-fs-caption); font-variant-numeric:tabular-nums; }
.opening :deep(th), .opening :deep(td) { padding:10px 12px; border-bottom:1px solid var(--ds-line); white-space:nowrap; }
.opening :deep(th) { color:var(--ds-secondary); font-weight:var(--ds-weight-medium); position:sticky; top:0; background:var(--ds-card-soft); }
.opening :deep(.columns) { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(235px,100%),1fr)); gap:var(--ds-space-3); }
</style>
