<script setup lang="ts">
// 同一张语义表。普通表按列名生成表头，排序、合并表头与分组表身由原页面提供。
type Heading = string | { label: string; class?: string } | null
defineProps<{ headers?: Heading[] }>()
</script>

<template>
  <table>
    <slot name="columns" />
    <thead v-if="$slots.head || headers">
      <slot name="head">
        <tr>
          <template v-for="(column, i) in headers" :key="i">
            <th v-if="column != null" scope="col" :class="typeof column === 'string' ? undefined : column.class">{{ typeof column === 'string' ? column : column.label }}</th>
          </template>
        </tr>
      </slot>
    </thead>
    <slot name="groups"><tbody><slot /></tbody></slot>
  </table>
</template>
