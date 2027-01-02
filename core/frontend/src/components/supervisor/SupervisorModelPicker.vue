<script setup lang="ts">
// 换模型和思考档（12-13 拍板，owner-decisions 第十一节）：只有目录里带了可选单（老板、管理员本人）才画出来。
// 电脑：输入框里发送键左边一颗小图标（做法 A，和手机一致，不另占一行；所有者 12-13 拍板，事项 #229），悬停说明现在用哪个，
// 点开向上的小浮层；手机：打字栏里一颗图标，点开底部弹层。选了从下一问生效，点“新会话”回默认。
// 每个模型只列它自己合法的思考档（比如 Kimi 没有“不思考”），不画灰死的按钮。
import { computed, ref } from 'vue'
import { Button, Popover, Tooltip } from 'frappe-ui'
import { Check, Sparkles } from '@lucide/vue'
import MobileSheet from '@/components/mobile/MobileSheet.vue'
import { useSupervisorStore, type ModelOption } from '@/composables/useSupervisorStore'

const props = defineProps<{ variant: 'desktop' | 'mobile' }>()
const store = useSupervisorStore()
const { modelSwitch, activeModel } = store
const sheetOpen = ref(false)
const menuOpen = ref(false)

const options = computed(() => modelSwitch.value?.options || [])
const defaultId = computed(() => modelSwitch.value?.default.option_id || '')
const summary = computed(() => {
  const active = activeModel.value
  if (!active) return ''
  return active.effort_label ? `${active.label} · ${active.effort_label}` : active.label
})

// 悬停说明：现在用的模型和思考档，以及是不是默认。
const hint = computed(() => (summary.value ? `${summary.value}（${activeModel.value?.is_default ? '默认' : '已切换'}）` : ''))

function effortFor(option: ModelOption) {
  // 换到别的模型：当前档它也有就沿用，没有就用设备间给它的默认档。
  const current = activeModel.value?.effort || ''
  if (option.efforts.some((effort) => effort.key === current)) return current
  return option.default_effort || option.efforts[0]?.key || ''
}
function pickModel(option: ModelOption) {
  if (option.option_id === activeModel.value?.option_id) return
  store.setModelChoice(option.option_id, effortFor(option))
}
function pickEffort(option: ModelOption, effort: string) {
  store.setModelChoice(option.option_id, effort)
}
function resetDefault() {
  const switcher = modelSwitch.value
  if (switcher) store.setModelChoice(switcher.default.option_id, switcher.default.effort)
}
</script>

<template>
  <template v-if="modelSwitch && activeModel">
    <!-- 手动开合：图标外面要套悬停说明（Tooltip），Popover 的点击触发只认最外层元素，所以自己管开关；点图标本身不算“点外面”。 -->
    <Popover v-if="props.variant === 'desktop'" v-model:open="menuOpen" trigger="manual" bare side="top" align="end" :offset="8">
      <template #trigger>
        <span class="sv-model__anchor">
          <Tooltip :text="hint" side="top" :hover-delay="300">
            <Button variant="ghost" :icon="Sparkles" :label="`换模型，现在用 ${hint}`" :data-state="menuOpen ? 'open' : undefined" aria-haspopup="dialog" :aria-expanded="menuOpen" @click="menuOpen = !menuOpen" />
          </Tooltip>
          <i v-if="!activeModel.is_default" class="sv-model__trigger-dot" aria-hidden="true"></i>
        </span>
      </template>
      <div class="sv-model__panel" role="group" aria-label="换模型和思考档">
        <ul class="sv-model__list">
          <li v-for="option in options" :key="option.option_id" class="sv-model__item" :class="{ 'is-on': option.option_id === activeModel.option_id }">
            <Button variant="ghost" size="sm" class="sv-model__name" :aria-pressed="option.option_id === activeModel.option_id" @click="pickModel(option)">
              <span>{{ option.label }}</span>
              <small v-if="option.option_id === defaultId">默认</small>
              <Check v-if="option.option_id === activeModel.option_id" :size="14" aria-hidden="true" />
            </Button>
            <div v-if="option.option_id === activeModel.option_id && option.efforts.length" class="sv-model__efforts" role="group" :aria-label="`${option.label} 思考档`">
              <Button v-for="effort in option.efforts" :key="effort.key" size="xs" :variant="effort.key === activeModel.effort ? 'solid' : 'outline'" :aria-pressed="effort.key === activeModel.effort"
                @click="pickEffort(option, effort.key)">{{ effort.label }}</Button>
            </div>
          </li>
        </ul>
        <p class="sv-model__foot">
          <span>下一问起生效</span>
          <Button variant="ghost" size="xs" v-if="!activeModel.is_default" @click="resetDefault">换回默认</Button>
        </p>
      </div>
    </Popover>
    <template v-else>
      <Button variant="ghost" size="sm" class="sv-model__icon" :aria-label="`换模型，现在用 ${summary}`" @click="sheetOpen = true">
        <Sparkles :size="20" aria-hidden="true" />
        <i v-if="!activeModel.is_default" class="sv-model__dot" aria-hidden="true"></i>
      </Button>
      <MobileSheet v-model:open="sheetOpen" title="换模型" :subtitle="`现在用 ${summary}，下一问起生效`">
        <ul class="sv-model__list is-mobile">
          <li v-for="option in options" :key="option.option_id" class="sv-model__item" :class="{ 'is-on': option.option_id === activeModel.option_id }">
            <Button variant="ghost" size="sm" class="sv-model__name" :aria-pressed="option.option_id === activeModel.option_id" @click="pickModel(option)">
              <span>{{ option.label }}</span>
              <small v-if="option.option_id === defaultId">默认</small>
              <Check v-if="option.option_id === activeModel.option_id" :size="18" aria-hidden="true" />
            </Button>
            <div v-if="option.option_id === activeModel.option_id && option.efforts.length" class="sv-model__efforts" role="group" :aria-label="`${option.label} 思考档`">
              <Button variant="ghost" size="sm" v-for="effort in option.efforts" :key="effort.key" class="sv-model__effort"
                :class="{ 'is-on': effort.key === activeModel.effort }" :aria-pressed="effort.key === activeModel.effort"
                @click="pickEffort(option, effort.key)">{{ effort.label }}</Button>
            </div>
          </li>
        </ul>
        <Button variant="ghost" size="sm" v-if="!activeModel.is_default" class="sv-model__reset" @click="resetDefault">换回默认</Button>
      </MobileSheet>
    </template>
  </template>
</template>

<style scoped>
/* 电脑：和发送键一样大，放在输入框里；换过模型右上角一颗小圆点。 */
.sv-model__anchor { position: relative; display: inline-flex; flex: none; }
.sv-model__trigger-dot { position: absolute; top: 4px; right: 4px; width: 6px; height: 6px; border-radius: 50%; background: var(--ds-plan, var(--ds-accent)); }
.sv-model__panel {
  display: grid; gap: var(--ds-space-2); width: min(300px, calc(100vw - 32px)); padding: var(--ds-space-2);
  border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card); box-shadow: var(--ds-shadow-pop, 0 8px 24px rgb(0 0 0 / 12%));
}
.sv-model__list { display: grid; gap: 2px; margin: 0; padding: 0; list-style: none; }
.sv-model__item { display: grid; gap: 4px; border-radius: var(--ds-radius-tag); }
.sv-model__item.is-on { background: var(--ds-selected); }
.sv-model__name {
  display: flex; align-items: center; gap: 6px; width: 100%; min-height: 32px; padding: 0 8px; border: 0; border-radius: var(--ds-radius-tag);
  background: none; color: var(--ds-text); font: inherit; font-size: var(--ds-fs-body); text-align: left; cursor: pointer;
}
.sv-model__name > :deep(.truncate) { display: flex; align-items: center; gap: 6px; flex: 1; text-align: left; }
.sv-model__name span { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sv-model__name small { flex: none; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.sv-model__efforts { display: flex; flex-wrap: wrap; gap: 4px; padding: 0 8px 8px; }
.sv-model__foot { display: flex; align-items: center; justify-content: space-between; margin: 0; padding: 0 8px; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
/* 手机：图标热区 44px，弹层里每行和每档都至少 44px 高。 */
.sv-model__icon { position: relative; display: grid; flex: none; place-items: center; width: 44px; height: 44px; border: 0; border-radius: 50%; background: none; color: var(--ds-text); }
.sv-model__dot { position: absolute; top: 9px; right: 9px; width: 7px; height: 7px; border-radius: 50%; background: var(--m-blue, var(--ds-accent)); }
.sv-model__list.is-mobile { gap: 6px; }
.sv-model__list.is-mobile .sv-model__item { border-radius: var(--ds-radius-card); }
.sv-model__list.is-mobile .sv-model__name { min-height: 48px; padding: 0 14px; font-size: max(16px, 1rem); border-radius: var(--ds-radius-card); }
.sv-model__list.is-mobile .sv-model__efforts { gap: 8px; padding: 0 14px 12px; }
.sv-model__effort { min-width: 64px; min-height: 44px; padding: 0 16px; border: 1px solid var(--ds-line); border-radius: 999px; background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: max(15px, .95rem); }
.sv-model__effort.is-on { border-color: var(--ds-accent); background: var(--ds-accent); color: var(--ds-accent-contrast); }
.sv-model__reset { align-self: center; min-height: 44px; padding: 0 16px; border: 0; background: none; color: var(--ds-accent); font: inherit; font-size: max(15px, .95rem); }
</style>
