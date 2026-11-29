// Геометрия линий сгиба в редакторе (контракт fold_layout, docs/plan-2026-11-29-fold-layout.md).
// Координаты сторон — мм от левого/верхнего края картинки превью (с вылетом); тело запроса
// PUT/POST …/fold — мм от края обрезного формата лица.

export const FOLD_STEP_MM = 0.5;
export const FOLD_MIN_PANEL_MM = 5;
export const FOLD_MAX_COUNT = 10;

export const FOLD_TYPES = [
  { value: "half-fold", label: "пополам" },
  { value: "c-fold", label: "намотка" },
  { value: "z-fold", label: "гармошка" },
  { value: "gate-fold", label: "окно" },
  { value: "crease", label: "биговка" },
];
export const FOLD_TYPE_LABELS = Object.fromEntries(FOLD_TYPES.map((item) => [item.value, item.label]));
export const FOLD_TYPE_VALUES = FOLD_TYPES.map((item) => item.value);
export const AXIS_LABELS = { width: "вертикально", height: "горизонтально" };
export const SOURCE_LABELS = { auto: "авто", operator: "оператор" };

// Типы с постоянным числом сгибов: пополам — 1, окно — 2.
export function fixedFoldCount(type) {
  if (type === "half-fold") return 1;
  if (type === "gate-fold") return 2;
  return null;
}

const EPSILON = 1e-6;
export const roundMm = (value, digits = 2) => {
  const factor = 10 ** digits;
  return Math.round(Number(value) * factor) / factor;
};
export const formatMm = (value) => String(roundMm(value, 1)).replace(".", ",");

export function sideAxis(side, axis) {
  return (axis || side?.axis) === "height" ? "height" : "width";
}

// Обрез вдоль оси (по которой линии делят формат): [начало, конец] в мм листа.
export function trimRange(side, axis) {
  const box = side?.trim_box_mm || [0, 0, ...(side?.sheet_mm || [0, 0])];
  return sideAxis(side, axis) === "height" ? [Number(box[1]), Number(box[3])] : [Number(box[0]), Number(box[2])];
}

// Обрез поперёк оси (длина линии сгиба).
export function crossRange(side, axis) {
  const box = side?.trim_box_mm || [0, 0, ...(side?.sheet_mm || [0, 0])];
  return sideAxis(side, axis) === "height" ? [Number(box[0]), Number(box[2])] : [Number(box[1]), Number(box[3])];
}

export function panelsFromLines(lines, range) {
  const [start, end] = range;
  const points = [start, ...[...(lines || [])].map(Number).sort((a, b) => a - b), end];
  return points.slice(1).map((point, index) => [points[index], point]);
}

// Зоны безопасности панелей: внутри каждой панели отступ safe от её краёв, в пределах обреза.
export function safeZones(side, panels, axis) {
  const safe = Math.max(0, Number(side?.safe_zone_mm) || 0);
  if (!safe) return [];
  const [c0, c1] = crossRange(side, axis);
  const horizontal = sideAxis(side, axis) === "height";
  return panels.map(([a, b]) => {
    const along = [a + safe, b - safe];
    const cross = [c0 + safe, c1 - safe];
    if (along[1] - along[0] <= EPSILON || cross[1] - cross[0] <= EPSILON) return null;
    return horizontal
      ? { x: cross[0], y: along[0], width: cross[1] - cross[0], height: along[1] - along[0] }
      : { x: along[0], y: cross[0], width: along[1] - along[0], height: cross[1] - cross[0] };
  }).filter(Boolean);
}

// Новая позиция линии index: шаг step от края обреза, панели по обе стороны ≥ minPanel
// (ограничение соседними линиями и краями обреза). Если места нет — линия остаётся на месте.
export function clampLine(lines, index, value, range, { step = FOLD_STEP_MM, minPanel = FOLD_MIN_PANEL_MM } = {}) {
  const [start, end] = range;
  const lowRaw = (index === 0 ? start : Number(lines[index - 1])) + minPanel;
  const highRaw = (index === lines.length - 1 ? end : Number(lines[index + 1])) - minPanel;
  const low = start + Math.ceil((lowRaw - start) / step - EPSILON) * step;
  const high = start + Math.floor((highRaw - start) / step + EPSILON) * step;
  if (low > high + EPSILON) return Number(lines[index]);
  const snapped = start + Math.round((Number(value) - start) / step) * step;
  return roundMm(Math.min(high, Math.max(low, snapped)));
}

export function moveLine(lines, index, value, range, options) {
  const next = [...lines].map(Number);
  next[index] = clampLine(next, index, value, range, options);
  return next;
}

// Линии листа → мм от края обреза (тело запроса).
export function toTrimLines(lines, side, axis) {
  const [start] = trimRange(side, axis);
  return [...lines].map((line) => roundMm(Number(line) - start)).sort((a, b) => a - b);
}

// Линии оборота по линиям лица: в координатах обреза оборота span − x при зеркале, иначе x
// (span — длина обреза оборота по его оси; при разной длине — пропорционально), затем + сдвиг обреза.
export function backLinesFromFace(faceLines, face, back, mirrored) {
  const [f0, f1] = trimRange(face);
  const [b0, b1] = trimRange(back);
  const faceSpan = f1 - f0;
  const backSpan = b1 - b0;
  if (!(faceSpan > 0) || !(backSpan > 0)) return [];
  const scale = backSpan / faceSpan;
  return faceLines
    .map((line) => {
      const position = (Number(line) - f0) * scale;
      return roundMm(b0 + (mirrored ? backSpan - position : position));
    })
    .sort((a, b) => a - b);
}

// Точка экрана → мм листа для SVG с preserveAspectRatio="xMidYMid meet".
export function clientToSheet(rect, sheet, clientX, clientY) {
  const [width, height] = sheet;
  const scale = Math.min(rect.width / width, rect.height / height);
  if (!(scale > 0)) return null;
  const offsetX = (rect.width - width * scale) / 2;
  const offsetY = (rect.height - height * scale) / 2;
  return {
    x: (clientX - rect.left - offsetX) / scale,
    y: (clientY - rect.top - offsetY) / scale,
  };
}
