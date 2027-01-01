<script setup lang="ts">
// 一张 ERPNext 原单的内容（只读）：单头、各明细表、单头里排在明细后面的栏（运单号、客户订单号这类，放详情底部）。
// 登记过中文栏目的单据按登记显示；没登记的按 ERPNext 元数据显示中文栏名（nativeDocOps 的 useNativeDocContents，#4009）。
// “查看原单”（NativeDocEditPanel）和全站单据卡（ErpnextDocumentCard）共用这一份。
import { Button } from 'frappe-ui'
import UiFold from '@/components/ui/UiFold.vue'
import UiSourceTag from '@/components/ui/UiSourceTag.vue'
import ReadBlock from '../ReadBlock.vue'
import { sayStatus, useScopedRead } from '../documents'
import { useDocumentSourceOrigin } from '../sourceOrigin'
import { editableStatus, useNativeDocContents } from './nativeDocOps'

const props = defineProps<{ doctype: string; name: string; canEdit?: boolean }>()
defineEmits<{ edit: [] }>()
const contents = useScopedRead(() => JSON.stringify([props.doctype, props.name]), () => useNativeDocContents(props.doctype, props.name))
const sourceOrigin = useDocumentSourceOrigin(() => contents.value?.original.doc
  ? { doc: contents.value.original.doc as Record<string, unknown>, doctype: props.doctype }
  : null)
</script>

<template>
  <ReadBlock :reads="contents?.original || []" label="原单">
    <section v-if="contents?.original.doc" class="native-contents write-panel">
      <p class="native-contents__meta">
        <span>{{ sayStatus(contents.original.doc.docstatus) }}</span>
        <UiSourceTag :origin="sourceOrigin" />
      </p>
      <p v-if="contents.layoutFailed" role="alert">原单栏位没读到。 <Button variant="outline" size="md" @click="contents.readLayout">重新读取</Button></p>
      <template v-else>
        <p v-if="contents.wording === 'missed'" role="alert">栏名没读到，先看内容。 <Button variant="ghost" size="xs" @click="contents.readLayout">重新读取</Button></p>
        <Button v-if="canEdit && editableStatus(contents.original.doc)" variant="outline" size="md" @click="$emit('edit')">办理更正或作废</Button>
        <dl><template v-for="cell in contents.header" :key="cell.key"><dt>{{ cell.label }}</dt><dd>{{ cell.text }}</dd></template></dl>
        <section v-for="table in contents.tables" :key="table.key">
          <h3>{{ table.label || '明细' }} · {{ table.rows.length }} 行</h3>
          <UiFold v-for="(row, index) in table.rows" :key="row.key">
            <template #title>第 {{ index + 1 }} 行 {{ row.title }}</template>
            <dl><template v-for="cell in row.cells" :key="cell.key"><dt>{{ cell.label }}</dt><dd>{{ cell.text }}</dd></template></dl>
          </UiFold>
        </section>
        <dl v-if="contents.footer.length"><template v-for="cell in contents.footer" :key="cell.key"><dt>{{ cell.label }}</dt><dd>{{ cell.text }}</dd></template></dl>
      </template>
    </section>
  </ReadBlock>
</template>

<style src="./forms.css"></style>
<style scoped>
.native-contents__meta { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); margin: 0; }
.native-contents dl { display: grid; grid-template-columns: minmax(6em, 35%) 1fr; gap: var(--ds-space-2); margin: 0; }
.native-contents dt { color: var(--ds-muted); }
.native-contents dd { min-width: 0; margin: 0; overflow-wrap: anywhere; white-space: pre-line; }
.native-contents details { border-bottom: 1px solid var(--ds-line); }
</style>
