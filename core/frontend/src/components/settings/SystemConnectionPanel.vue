<script setup lang="ts">
// 备份和版本：备份做没做成、现在是哪天的版本，两样给老板看；账本后台入口和给技术支持的东西默认收起（#4795 第 13 条）。
import UiFold from '@/components/ui/UiFold.vue'
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { Button, call, SettingsBody, SettingsHeader, SettingsRow, toast } from 'frappe-ui'
import { formatMinute } from '../../directorSession'
import { isGenericSite } from '../../stores/auth'
import { downloadSupportBundleJson } from '../../api/bots'
import { currentUser } from '../../erpnext/accounts'
import { deskSiteUrl } from '../../erpnext/documents'
import { desktopDeskRole } from './settingsSurface'

defineProps<{ admin: boolean }>()

type DeskLink = [label: string, slug: string]
const finance: DeskLink[] = [
  ['批量收付款与预收对账', 'payment-reconciliation'],
  ['已核销收付款解绑记录', 'unreconcile-payment'],
  ['会计科目表与银行科目', 'account/view/tree'],
  ['会计期间管理', 'accounting-period'],
]
const management: DeskLink[] = [
  ['库存设置与库存冻结日', 'stock-settings'],
  ['单据打印格式设计器', 'print-format'],
  ['Excel 批量主档导入', 'data-import'],
  ['自定义栏位', 'customize-form'],
  ['角色权限', 'permission-manager'],
  ['版本审计', 'version'],
]
const deskLinks = computed(() => (desktopDeskRole() === 'System Manager' ? [...finance, ...management]
  : desktopDeskRole() === 'Accounts Manager' ? finance : []))

// 备份：通用版安装器自己公布的状态文件，分开写本机备份、异地备份两件事。读不到就说读不到，不猜。
type BackupPart = { status?: string; last_ok_at?: string | null; at?: string | null }
type Backup = { version?: string | null; local_backup?: BackupPart; offsite_backup?: BackupPart; alert_message?: string | null }
const backup = ref<Backup | null>(null)
const loading = ref(true)
const lastOk = (part: BackupPart | undefined, never: string) => {
  const at = formatMinute(part?.last_ok_at || part?.at || '')
  return part?.status === 'failed' ? `上一次没成功${at ? `，最近成功 ${at}` : ''}` : at || never
}
const backupRows = computed(() => (backup.value?.local_backup ? [
  { title: '本机备份', text: lastOk(backup.value.local_backup, '还没备份过') },
  { title: '异地备份', text: backup.value.offsite_backup?.status === 'not_configured' ? '还没设' : lastOk(backup.value.offsite_backup, '还没备份过') },
] : []))

// 下载到自己电脑（只有通用版的管理员有）：用账本自带的“下载备份”，点一次现做一份，不停写，旧的它自己清。
// 为什么不直接送去账本后台那一页：那页只列账，附件的链接要寄到邮箱才拿得到，新客户多半没配发信，管理员的邮箱也是装机时编的。
const COPY_JOB = 'frappe.desk.page.backups.backups.'
const canCopy = computed(() => Boolean(backupRows.value.length) && desktopDeskRole() === 'System Manager')
const copies = ref<{ label: string; href: string }[]>([])
const copyTime = ref('')
const copying = ref(false)
let onPage = true
onUnmounted(() => { onPage = false })
async function followCopy() {
  copying.value = true
  try {
    const running = async () => (await call<{ status: string }[]>('frappe.client.get_list', {
      doctype: 'RQ Job', filters: { job_name: `${COPY_JOB}backup_files_and_notify_user` }, limit_page_length: 1, order_by: 'creation desc',
    }))[0]?.status
    while (onPage && ['queued', 'started'].includes(await running() || '')) await new Promise(done => setTimeout(done, 5000))
    const files = await call<Record<string, string | null>>('frappe.utils.backups.fetch_latest_backups')
    copies.value = [['账本', files.database], ['附件', files.private], ['公开图片', files.public]].flatMap(([label, path]) =>
      label && path ? [{ label, href: `/backups/${path.split('/').pop()}` }] : [])
    const at = /(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)/.exec(files.database || '')
    copyTime.value = at ? formatMinute(`${at[1]}-${at[2]}-${at[3]} ${at[4]}:${at[5]}:00`) : ''
  } finally {
    copying.value = false
  }
}
async function makeCopy() {
  exportError.value = ''
  copying.value = true
  const before = copies.value[0]?.href
  try {
    await call(`${COPY_JOB}schedule_files_backup`, { user_email: currentUser() })
    await followCopy()
    if (onPage && copies.value[0]?.href === before) exportError.value = '这一份没做成，请稍后再试。'
  } catch (error) {
    copying.value = false
    exportError.value = error instanceof Error ? error.message : '这一份没做成，请稍后再试。'
  }
}

const webBuild = ref<{ commit: string; time: string } | null>(null)
async function readJson(path: string) {
  try {
    const response = await fetch(path, { cache: 'no-store', credentials: 'omit' })
    return response.ok ? await response.json() : null
  } catch {
    return null
  }
}
onMounted(async () => {
  const [build, status] = await Promise.all([
    readJson('/app/version.json'), isGenericSite.value ? readJson('/backup-status.json') : null])
  const commit = build?.git?.shortCommit || build?.git?.commit
  const time = formatMinute(typeof build?.buildTime === 'string' ? build.buildTime : '')
  webBuild.value = typeof commit === 'string' && commit && time ? { commit, time } : null
  backup.value = status
  loading.value = false
  if (canCopy.value) followCopy().catch(() => { exportError.value = '没读到能下载的备份。' })
})

const downloading = ref('')
const exportError = ref('')
async function download(key: string, run: () => Promise<unknown>, done: string, failed: string) {
  if (downloading.value) return
  exportError.value = ''
  downloading.value = key
  try {
    await run()
    toast.success(done)
  } catch (error) {
    exportError.value = error instanceof Error ? error.message : failed
  } finally {
    downloading.value = ''
  }
}
</script>

<template>
  <SettingsHeader class="settings-heading" title="备份和版本" />
  <SettingsBody class="settings-body">
    <p v-if="loading" class="system-note" role="status">正在读取…</p>
    <template v-else>
      <p v-if="backup?.alert_message" class="system-error" role="alert">{{ backup.alert_message }}</p>
      <SettingsRow v-for="row in backupRows" :key="row.title" :title="row.title">{{ row.text }}</SettingsRow>
      <SettingsRow v-if="!backupRows.length" title="备份">这里读不到备份情况</SettingsRow>
      <SettingsRow v-if="canCopy" title="下载到自己电脑" :description="copyTime ? `最近做的一份 ${copyTime}` : ''">
        <div class="system-copies">
          <a v-for="file in copies" :key="file.href" :href="file.href" download>{{ file.label }}</a>
          <Button variant="outline" size="md" :disabled="copying" @click="makeCopy">{{ copying ? '正在做…' : '做一份' }}</Button>
        </div>
      </SettingsRow>
      <SettingsRow title="当前版本">{{ backup?.version ? `${backup.version}，` : '' }}{{ webBuild ? `${webBuild.time} 更新` : '没读到' }}</SettingsRow>
    </template>
    <UiFold v-if="deskLinks.length" class="system-fold" title="账本后台">
      <div class="system-links">
        <Button v-for="[label, slug] in deskLinks" :key="slug" variant="ghost" size="xs" :href="deskSiteUrl('/desk/' + slug)" icon-right="lucide-arrow-right">{{ label }}</Button>
      </div>
      <p class="system-note">{{ deskSiteUrl() }}</p>
    </UiFold>
    <UiFold v-if="admin || webBuild" class="system-fold" title="给技术支持看的">
      <SettingsRow v-if="webBuild" title="版本编号">{{ webBuild.commit }}</SettingsRow>
      <SettingsRow v-if="admin" title="诊断包" description="出了问题发给技术支持。里面是运行状态、错误编号和模型用量，没有客户和单据。">
        <Button variant="outline" size="md" :disabled="Boolean(downloading)" @click="download('support', downloadSupportBundleJson, '已开始下载诊断包', '诊断包导出失败，请稍后重试。')">
          {{ downloading === 'support' ? '正在导出…' : '下载' }}
        </Button>
      </SettingsRow>
    </UiFold>
    <p v-if="exportError" class="system-error" role="alert">{{ exportError }}</p>
  </SettingsBody>
</template>

<style scoped>
.system-fold { margin-top: var(--ds-space-4); padding-top: var(--ds-space-3); border-top: 1px solid var(--ds-line); }
.system-fold :deep(> summary) { color: var(--ds-text); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.system-links { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); margin-top: var(--ds-space-3); }
.system-copies { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); }
.system-note, .system-error { margin: var(--ds-space-3) 0; font-size: var(--ds-fs-caption); overflow-wrap: anywhere; }
.system-note { color: var(--ds-muted); user-select: all; }
.system-error { color: var(--ds-danger); }
</style>
