<script setup>
import { computed, ref } from "vue";
import {
  FOLD_MIN_PANEL_MM, FOLD_STEP_MM, clientToSheet, crossRange, formatMm, moveLine, panelsFromLines, safeZones, sideAxis, trimRange,
} from "./foldLayout.js";

// Разметка сгиба поверх базовой картинки превью: viewBox в мм листа (с вылетом), вписывается так же,
// как картинка (object-fit: contain ↔ preserveAspectRatio="xMidYMid meet").
const props = defineProps({
  // fold_layout.sides.<side>: sheet_mm, trim_box_mm, safe_zone_mm, axis, lines_mm, panels_mm.
  side: { type: Object, required: true },
  // Линии в мм листа вместо side.lines_mm (ручное положение или пересчёт оборота).
  lines: { type: Array, default: null },
  editable: { type: Boolean, default: false },
  label: { type: String, default: "" },
});
// update:lines(lines) — новые позиции всех линий стороны в мм листа.
const emit = defineEmits(["update:lines"]);

const svg = ref(null);
const dragging = ref(null);
const focused = ref(null);

const sheet = computed(() => {
  const [width, height] = props.side?.sheet_mm || [0, 0];
  return [Number(width) || 1, Number(height) || 1];
});
const axis = computed(() => sideAxis(props.side));
const horizontal = computed(() => axis.value === "height");
const range = computed(() => trimRange(props.side));
const cross = computed(() => crossRange(props.side));
const currentLines = computed(() => (props.lines || props.side?.lines_mm || []).map(Number));
const panels = computed(() => props.lines || !Array.isArray(props.side?.panels_mm)
  ? panelsFromLines(currentLines.value, range.value)
  : props.side.panels_mm.map(([a, b]) => [Number(a), Number(b)]));
const zones = computed(() => safeZones(props.side, panels.value, axis.value));
const trimRect = computed(() => {
  const box = props.side?.trim_box_mm;
  if (!Array.isArray(box) || box.length !== 4) return null;
  return { x: box[0], y: box[1], width: box[2] - box[0], height: box[3] - box[1] };
});
const segments = computed(() => currentLines.value.map((position, index) => (horizontal.value
  ? { index, position, x1: cross.value[0], x2: cross.value[1], y1: position, y2: position }
  : { index, position, x1: position, x2: position, y1: cross.value[0], y2: cross.value[1] })));
const fontSize = computed(() => Math.max(sheet.value[0], sheet.value[1]) / 26);
const activeIndex = computed(() => dragging.value ?? focused.value);
const activeLabel = computed(() => {
  const index = activeIndex.value;
  if (index == null || currentLines.value[index] == null) return null;
  const position = currentLines.value[index];
  const text = `${formatMm(position - range.value[0])} мм`;
  const offset = fontSize.value * 0.4;
  return horizontal.value
    ? { text, x: cross.value[0] + offset, y: position - offset, anchor: "start" }
    : { text, x: position + offset, y: cross.value[0] + fontSize.value * 1.2, anchor: "start" };
});

function setLine(index, value) {
  const next = moveLine(currentLines.value, index, value, range.value, { step: FOLD_STEP_MM, minPanel: FOLD_MIN_PANEL_MM });
  if (next[index] !== currentLines.value[index]) emit("update:lines", next);
}
function pointerPosition(event) {
  const rect = svg.value?.getBoundingClientRect?.();
  if (!rect) return null;
  const point = clientToSheet(rect, sheet.value, event.clientX, event.clientY);
  return point ? (horizontal.value ? point.y : point.x) : null;
}
function onPointerDown(event, index) {
  if (!props.editable) return;
  event.preventDefault();
  event.currentTarget?.setPointerCapture?.(event.pointerId);
  event.currentTarget?.focus?.();
  dragging.value = index;
}
function onPointerMove(event, index) {
  if (dragging.value !== index) return;
  const position = pointerPosition(event);
  if (position != null) setLine(index, position);
}
function onPointerUp(event, index) {
  if (dragging.value !== index) return;
  event.currentTarget?.releasePointerCapture?.(event.pointerId);
  dragging.value = null;
}
function onKeydown(event, index) {
  if (!props.editable) return;
  const delta = { ArrowLeft: -1, ArrowUp: -1, ArrowRight: 1, ArrowDown: 1 }[event.key];
  if (!delta) return;
  event.preventDefault();
  setLine(index, currentLines.value[index] + delta * FOLD_STEP_MM);
}
</script>

<template>
  <svg
    ref="svg"
    class="fold-overlay"
    :class="{ 'fold-overlay-editable': editable }"
    :viewBox="`0 0 ${sheet[0]} ${sheet[1]}`"
    preserveAspectRatio="xMidYMid meet"
    role="group"
    :aria-label="label || 'Разметка сгиба'"
  >
    <rect v-if="trimRect" class="fold-trim" :x="trimRect.x" :y="trimRect.y" :width="trimRect.width" :height="trimRect.height" fill="none" stroke="#1f2937" stroke-width="1" vector-effect="non-scaling-stroke" />
    <rect v-for="(zone, index) in zones" :key="`safe-${index}`" class="fold-safe" :x="zone.x" :y="zone.y" :width="zone.width" :height="zone.height" fill="none" stroke="#00ff00" stroke-width="1.5" vector-effect="non-scaling-stroke" />
    <g
      v-for="segment in segments"
      :key="`line-${segment.index}`"
      class="fold-line"
      :class="{ 'fold-line-active': activeIndex === segment.index, 'fold-line-horizontal': horizontal }"
      :data-index="segment.index"
      :tabindex="editable ? 0 : undefined"
      :role="editable ? 'slider' : undefined"
      :aria-label="editable ? `Линия сгиба ${segment.index + 1}` : undefined"
      :aria-orientation="editable ? (horizontal ? 'vertical' : 'horizontal') : undefined"
      :aria-valuenow="editable ? segment.position - range[0] : undefined"
      :aria-valuemin="editable ? 0 : undefined"
      :aria-valuemax="editable ? range[1] - range[0] : undefined"
      :aria-valuetext="editable ? `${formatMm(segment.position - range[0])} мм от края обреза` : undefined"
      @pointerdown="onPointerDown($event, segment.index)"
      @pointermove="onPointerMove($event, segment.index)"
      @pointerup="onPointerUp($event, segment.index)"
      @pointercancel="onPointerUp($event, segment.index)"
      @keydown="onKeydown($event, segment.index)"
      @focus="focused = segment.index"
      @blur="focused = null"
    >
      <line v-if="editable" class="fold-line-hit" :x1="segment.x1" :y1="segment.y1" :x2="segment.x2" :y2="segment.y2" stroke="transparent" stroke-width="18" vector-effect="non-scaling-stroke" pointer-events="stroke" />
      <line class="fold-line-stroke" :x1="segment.x1" :y1="segment.y1" :x2="segment.x2" :y2="segment.y2" stroke="#ff00ff" stroke-width="1.6" stroke-dasharray="7 4" vector-effect="non-scaling-stroke" />
    </g>
    <text v-if="activeLabel" class="fold-line-label" :x="activeLabel.x" :y="activeLabel.y" :font-size="fontSize" :text-anchor="activeLabel.anchor" fill="#ff00ff" stroke="#fff" stroke-width="3" paint-order="stroke" vector-effect="non-scaling-stroke">{{ activeLabel.text }}</text>
  </svg>
</template>

<style>
.fold-overlay{position:absolute;inset:0;width:100%;height:100%;overflow:visible;pointer-events:none}
.fold-overlay-editable .fold-line{pointer-events:auto;cursor:ew-resize;touch-action:none;outline:none}
.fold-overlay-editable .fold-line-horizontal{cursor:ns-resize}
.fold-overlay-editable .fold-line:focus-visible .fold-line-stroke,.fold-line-active .fold-line-stroke{stroke-width:3}
.fold-line-label{font-family:inherit;font-weight:800;pointer-events:none}
</style>
