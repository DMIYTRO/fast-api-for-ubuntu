<script setup>
import { computed } from "vue";
import { sourceTypes } from "./sourceTypes.js";

// Иконки типов исходников (CorelDRAW / PDF / TIFF / JPEG / PNG): в шапке карточки заказа
// и в строке заказа таблицы комплекта.
const props = defineProps({ files: { type: Array, default: () => [] } });
const types = computed(() => sourceTypes(props.files));
</script>

<template>
  <span v-for="type in types" :key="type.key" class="source-type-icon" :class="`source-type-${type.key}`" :data-testid="`source-type-${type.key}`" :title="type.title" :aria-label="type.title" role="img">
    <svg viewBox="0 0 24 28" aria-hidden="true"><path class="sheet" d="M3 1.5h12l6 6v19H3z" /><path class="fold" d="M15 1.5v6h6" /><rect class="tag" x="0.5" y="13" width="19" height="9" rx="1.5" /><text x="10" y="20" text-anchor="middle">{{ type.label }}</text></svg>
  </span>
</template>

<style scoped>
.source-type-icon {
  display: inline-grid;
  width: 22px;
  height: 26px;
  flex: none;
  cursor: help;
  --source-type-color: var(--muted);
}

.source-type-icon svg {
  width: 100%;
  height: 100%;
  overflow: visible;
}

.source-type-icon .sheet {
  fill: var(--surface);
  stroke: var(--line-strong);
  stroke-width: 1.3;
  stroke-linejoin: round;
}

.source-type-icon .fold {
  fill: none;
  stroke: var(--line-strong);
  stroke-width: 1.3;
  stroke-linejoin: round;
}

.source-type-icon .tag {
  fill: var(--source-type-color);
}

.source-type-icon text {
  fill: #fff;
  font-size: 6.6px;
  font-weight: 900;
  letter-spacing: -0.2px;
  font-family: inherit;
}

.source-type-cdr { --source-type-color: #2e9e3e; }
.source-type-pdf { --source-type-color: #d93025; }
.source-type-tiff { --source-type-color: #6a4fc9; }
.source-type-jpeg { --source-type-color: #e07b00; }
.source-type-png { --source-type-color: #1a73e8; }
</style>
