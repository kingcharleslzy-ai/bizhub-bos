<script setup lang="ts">
// 让我的 AI 来改（所有者 12-24 点头的样图）：客户自己的 AI 用他的账号连账本官方接口，照“怎么定制”手册改。
// 登录、允许、收回都是账本官方的登录授权。只许跳回本人电脑（所有者 12-24，#4834）；弹不出登录页的用钥匙连。
import { ref } from 'vue'
import { Button, call, toast, useCall } from 'frappe-ui'
import { downloadWorkbuddyPluginZip } from '../api/bots'
import { currentUser } from '../erpnext/accounts'
import { deskSiteUrl } from '../erpnext/documents'
import { errorText } from '../components/connectors/connectors'
import CustomizeRow from '../components/customize/CustomizeRow.vue'
import { isReactivePhoneSurface } from '../components/settings/settingsSurface'
import UiCard from '../components/ui/UiCard.vue'
import UiFold from '../components/ui/UiFold.vue'

// WorkBuddy 要他自己在“添加 MCP”里贴一行。为什么不叫它自己写配置文件：写了界面不刷新，显示“暂无 MCP 服务器”，点不到“信任”（12-26 真装，#5011）。步骤同公开仓安装说明。
const ADDRESS = deskSiteUrl('/api/v2/mcp')
const PASTE = `{"mcpServers": {"bizhub": {"type": "http", "url": "${ADDRESS}"}}}`
const SAY = `连上我的必知 BOS（${ADDRESS}），先读里面的“怎么定制”（用 get_document 打开 Flow Skill 的 bizhub_erp/customize），再听我说要改什么。`
const copied = ref({ text: '', word: '' })
async function copy(text: string, event: Event) {
  const line = (event.currentTarget as HTMLElement).previousElementSibling!
  const done = await navigator.clipboard.writeText(text).then(() => true, () => {
    window.getSelection()?.selectAllChildren(line)
    return document.execCommand('copy')
  })
  copied.value = { text, word: done ? '复制了' : '选中了，按 Ctrl+C' }
  window.setTimeout(() => { copied.value = { text: '', word: '' } }, 2400)
}
const downloading = ref(false)
async function download() {
  downloading.value = true
  await downloadWorkbuddyPluginZip().then(() => toast.success('已开始下载插件包'), () => toast.error('插件包下载失败，请稍后重试。'))
  downloading.value = false
}
// 连着的 AI：我账号名下的官方凭证，按 AI 合成一行。凭证单的编号就是令牌本身，绝不能取到页面上来。
const linked = useCall<{ client: string; app_name: string; since: string }[], Record<string, unknown>>({
  url: '/api/v2/method/frappe.client.get_list', method: 'POST',
  params: { doctype: 'OAuth Bearer Token', fields: ['client', 'client.app_name', { MIN: 'creation', as: 'since' }], filters: { user: currentUser(), status: 'Active' }, group_by: 'client', order_by: 'since desc', limit_page_length: 50 },
  cacheKey: ['own-ai-linked', currentUser()],
})
const cutting = ref('')
async function cut(client: string) {
  cutting.value = client
  // 官方“第三方应用”页用的就是它：这个 AI 在我名下的凭证，新的旧的一次删光，马上进不来，也续不了期。
  await call('frappe.www.third_party_apps.delete_client', { client_id: client })
    .then(() => toast.success('已收回，它现在进不来了'), error => toast.error(errorText(error, '没收回成功，请再试一次')))
  await linked.reload()
  cutting.value = ''
}
const EXAMPLE = [['名字', '仓库管家'], ['管什么', '盯库存。快没货的、放了很久没动的，列出来给我。'], ['谁能找它', '老板、仓管']]
</script>

<template>
  <UiCard class="customize-card" title="让您自己的 AI 来改">
    <p>WorkBuddy、Codex 都行。它用您的账号登录，您能改的它才能改。说明里叫它改之前先给您看；没给看就改了的，到“改过什么”里撤回。</p>
    <h3>用 WorkBuddy，头一回先连上</h3>
    <ol>
      <li>点左边“专家·技能·连接器”，点“连接器”，再点右上角“自定义连接器”，点“添加 MCP”。</li>
      <li>
        把框里的字全选删掉，贴上这一行，点“保存”。以前加过别的连接的先别删，把这一行发给 WorkBuddy，让它并好了给您贴。
        <div class="own-ai__say"><span>{{ PASTE }}</span><Button variant="outline" size="md" @click="copy(PASTE, $event)">{{ copied.text === PASTE ? copied.word : '复制' }}</Button></div>
      </li>
      <li>点“返回 MCP 列表”，在 bizhub 那一行点“信任”。</li>
      <li>浏览器会弹出来。没登录过的先用您的账号登录（标题是英文 Sign In，正常），再点“允许”（英文界面写着 Allow），看到“授权完成”就连上了。</li>
    </ol>
    <h3>连上以后，把这句话发给它</h3>
    <div class="own-ai__say"><span>{{ SAY }}</span><Button variant="outline" size="md" @click="copy(SAY, $event)">{{ copied.text === SAY ? copied.word : '复制' }}</Button></div>
    <div class="own-ai__plugin"><span>用 Codex 这些别的 AI，不用贴上面那一行，直接发这句话，弹出登录页就登录、点“允许”。</span></div>
    <div v-if="!isReactivePhoneSurface()" class="own-ai__plugin">
      <span>只想让 WorkBuddy 查账、不让它改，装这个插件包。</span>
      <Button variant="outline" size="md" :disabled="downloading" @click="download">{{ downloading ? '正在打包…' : '下载' }}</Button>
    </div>
    <UiFold title="怎么分清是您改的，还是它改的">
      <div class="own-ai__plugin"><span>到设置的“成员”里给它单开一个账号，“改过什么”里就写它的名字。</span></div>
    </UiFold>
    <UiFold title="没弹出登录页？用钥匙连">
      <div class="own-ai__plugin">
        <span>打开您的账号，在“更多信息”里展开“API访问”，点“生成密钥”，再点“复制令牌至剪贴板”。粘进它的连接设置，前面加上“token ”，别发在聊天里。以前生成过的，再点一次老的就作废了。</span>
        <Button v-if="!isReactivePhoneSurface()" variant="ghost" size="xs" :href="deskSiteUrl(`/desk/user/${encodeURIComponent(currentUser())}`)" icon-right="lucide-arrow-right" target="_self">打开我的账号</Button>
      </div>
    </UiFold>
  </UiCard>
  <UiCard v-if="linked.data?.length" class="customize-card" title="连着的 AI" subtitle="用您的账号进来的">
    <ul>
      <CustomizeRow v-for="ai in linked.data" :key="ai.client" :title="ai.app_name" :note="`${ai.since.slice(5, 16)} 连上`">
        <Button variant="outline" size="md" :disabled="Boolean(cutting)" @click="cut(ai.client)">{{ cutting === ai.client ? '正在收回…' : '收回' }}</Button>
      </CustomizeRow>
    </ul>
  </UiCard>
  <UiCard class="customize-card" title="试一次" subtitle="在 WorkBuddy 里大概是这样">
    <figure aria-label="示例">
      <p class="own-ai__me">加一个仓库管家，盯着快没货的</p>
      <div class="own-ai__card">
        <b>助手 · 加一位</b>
        <div v-for="[label, text] in EXAMPLE" :key="label"><span>{{ label }}</span>{{ text }}</div>
        <span>只查账；要改的先给您看。</span>
        <div class="own-ai__acts"><i>就这么改</i><i>不改</i></div>
      </div>
    </figure>
  </UiCard>
</template>

<style scoped>
h3 { margin: 0; padding: var(--ds-space-3) 0; border-top: 1px solid var(--ds-line); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
ol { display: grid; gap: var(--ds-space-2); margin: 0; padding-left: 1.4em; list-style: decimal; font-size: var(--ds-fs-body); line-height: 1.6; }
ol + h3 { margin-top: var(--ds-space-4); }
li .own-ai__say { margin-top: var(--ds-space-2); }
.own-ai__say { display: flex; align-items: flex-start; justify-content: space-between; gap: var(--ds-space-3); padding: var(--ds-space-3); border-radius: var(--ds-radius); background: var(--ds-hover); font-size: var(--ds-fs-body); line-height: 1.6; }
.own-ai__say span { min-width: 0; overflow-wrap: anywhere; }
.own-ai__plugin { display: flex; align-items: center; justify-content: space-between; gap: var(--ds-space-3); margin-top: var(--ds-space-4); color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.ui-fold { border-top: 1px solid var(--ds-line); }
.own-ai__plugin + .ui-fold { margin-top: var(--ds-space-4); }
.ui-fold .own-ai__plugin { margin-top: 0; }
figure { display: grid; gap: var(--ds-space-3); margin: 0; font-size: var(--ds-fs-body); }
.own-ai__me { justify-self: end; max-width: 80%; padding: var(--ds-space-2) var(--ds-space-3); border: 0; border-radius: var(--ds-radius-card) var(--ds-radius-card) 0; background: var(--ds-text); color: var(--ds-card); font-size: inherit; }
.own-ai__card { display: grid; gap: var(--ds-space-2); justify-self: start; max-width: 480px; padding: var(--ds-space-3) var(--ds-space-4); border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius-card); background: var(--ds-card-soft); }
.own-ai__card b { font-weight: var(--ds-weight-medium); }
.own-ai__card span { color: var(--ds-muted); }
.own-ai__card div > span { margin-right: var(--ds-space-2); }
.own-ai__acts { display: flex; gap: var(--ds-space-2); }
.own-ai__acts i { padding: 4px 10px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); font-size: var(--ds-fs-caption); font-style: normal; }
.own-ai__acts i:first-child { border-color: var(--ds-text); background: var(--ds-text); color: var(--ds-card); }
</style>
