<script setup>
import { computed, ref } from "vue";

const props = defineProps({ face: Object, back: Object, fonts: Object, fontsList: String, errors: Array });
const onlyDifferences = ref(false);
const sides = computed(() => props.back ? [props.face, props.back] : [props.face]);
const labels = ["Face", "Back"];
// Значения профиля по умолчанию из config/profiles.py.
const minDpi = 250;
const tolerance = 0.9;
const valid = n => Number.isFinite(n) && n > 0;
const number = n => valid(n) ? String(+n.toFixed(1)) : "—";
const pair = values => values.map(number).join(" × ");
const actual = f => [f?.width_mm ?? f?.actual_width_mm, f?.height_mm ?? f?.actual_height_mm];
const signed = n => (n > 0 ? "+" : "") + Number(n.toFixed(1));

function target(file, fallback) {
  let expected = file?.expected_mm ?? fallback;
  if (!expected) {
    // Старые проверки без expected_mm.
    const parsed = file?.parsed;
    expected = [Number(parsed?.width_mm), Number(parsed?.height_mm)];
    if (!expected.every(valid)) return null;
    expected = expected.map(n => n + 4);
  }
  if (expected.length !== 2 || !expected.every(valid)) return null;
  const [w, h] = actual(file);
  const [x, y] = expected;
  return valid(w) && valid(h) && (w - h) * (x - y) < 0 ? [y, x] : expected;
}

// null — сравнение невозможно, пустая строка — совпадение.
function cell(value, difference = null) {
  return { value, difference };
}
// Обрезка по рамке клиента без масштаба — норма, а не расхождение (26383176),
// если проверка не нашла противоречия между рамками PDF.
function croppedByClientBox(file) {
  return Boolean(file.size_fix?.auto)
    && file.processing_actions?.some(action => action.pages?.some(page => page.client_box))
    && !props.errors?.some(error => String(error).startsWith(`${file.name}: размер исходного PDF не совпадает`));
}
function size(file, expected) {
  if (file.resolution_specified === false) {
    return cell(file.assumed_size_mm
      ? `≈${pair(file.assumed_size_mm)} мм (при ${file.assumed_dpi} DPI)`
      : `${file.width_px ?? "—"} × ${file.height_px ?? "—"} px`);
  }
  const dimensions = actual(file);
  if (!dimensions.every(valid)) return cell("—");
  const value = pair(dimensions);
  if (!expected) return cell(value);
  if (croppedByClientBox(file)) {
    return cell(`${value}\nобрезка → ${pair(file.size_fix.to_mm)}`, "");
  }
  const delta = dimensions.map((n, i) => n - expected[i]);
  return cell(value, delta.some(n => Math.abs(n) > tolerance + 1e-6)
    ? delta.map(signed).join(" × ") + " мм" : "");
}
function resolution(file) {
  if (file.resolution_specified === false) return cell("Не указано в файле", "Нет DPI");
  if (file.pdf_content_type === "vector") return cell("Вектор");
  const fallback = file.pdf_min_dpi ?? file.dpi;
  const values = [file.dpi_x ?? fallback, file.dpi_y ?? fallback];
  if (!values.some(valid)) return cell("Не определяется");
  const deficit = minDpi - Math.min(...values.filter(valid));
  return cell(pair(values), deficit > 0.01
    ? "−" + Number(deficit.toFixed(2)) + " DPI" : values.every(valid) ? "" : null);
}
function color(file) {
  const value = file.colorspace || file.color_space;
  if (!value) return cell("—");
  const matches = value.toUpperCase().split(/,\s*/).every(c =>
    ["CMYK", "DEVICECMYK", "COLORSEPARATION"].includes(c));
  return cell(value, matches ? "" : "→ CMYK");
}
function format(file) {
  const value = file.format || file.actual_format;
  if (!value) return cell("—");
  return cell(value, /^(jpe?g|tiff?|png|pdf)$/i.test(value) ? "" : "Вне списка");
}
const rows = computed(() => {
  const fallback = props.face?.expected_mm ?? props.back?.expected_mm;
  const sizes = sides.value.map(f => target(f, fallback));
  const norms = sizes.map(s => s ? pair(s) : "—");
  const expected = norms.length === 2 && norms[0] !== norms[1]
    ? norms.map((n, i) => labels[i] + " " + n).join("\n") : norms[0];
  function row(name, norm, read) {
    const cells = sides.value.map((f, i) => !f ? cell("—") : f.broken ? cell("битый файл") : read(f, i));
    return { name, norm, cells };
  }
  return [
    row("Размер с вылетами, мм", expected, (f, i) => size(f, sizes[i])),
    row("Разрешение, DPI", "≥ " + minDpi, resolution),
    row("Цветовая модель", "CMYK", color),
    row("Формат файла", "JPG / JPEG\nPNG / TIFF / PDF", format),
    row("Автоповорот", "Минимальный", f => cell((f.rotation_degrees || 0) + "°")),
  ];
});
const count = computed(() => rows.value.flatMap(row => row.cells).filter(c => c.difference).length);
const visible = computed(() => onlyDifferences.value && count.value
  ? rows.value.filter(row => row.cells.some(c => c.difference)) : rows.value);
</script>

<template>
  <div class="inspection-heading">
    <p class="section-title">Параметры проверки</p>
    <label v-if="count"><input v-model="onlyDifferences" type="checkbox"> Только расхождения ({{ count }})</label>
  </div>
  <div class="specs-scroll">
    <table class="specs-table" aria-label="Параметры проверки">
      <thead><tr>
        <th>Параметр</th><th>Ожидается</th>
        <template v-for="(_, i) in sides" :key="i">
          <th class="side">{{ labels[i] }}</th><th>Расхождение</th>
        </template>
      </tr></thead>
      <tbody>
        <tr v-for="row in visible" :key="row.name">
          <th scope="row">{{ row.name }}</th><td>{{ row.norm }}</td>
          <template v-for="(item, i) in row.cells" :key="i">
            <td class="side" :class="{ mismatch: item.difference }">{{ item.value }}</td>
            <td class="delta" :class="{ mismatch: item.difference, match: item.difference === '' }">
              {{ item.difference === null ? "—" : item.difference || "✓" }}
            </td>
          </template>
        </tr>
        <tr v-if="fonts?.count > 0 && !(onlyDifferences && count)" class="fonts-row">
          <th>Шрифты</th><td>Кривые</td><td :colspan="sides.length * 2"><b>{{ fonts.count }}</b>: {{ fontsList }}</td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.inspection-heading { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:6px; margin:0 14px 9px; }
.inspection-heading p { margin:0; }
label { display:flex; white-space:nowrap; gap:5px; align-items:center; font-size:11px; color:var(--red-ink); cursor:pointer; }
input[type="checkbox"] { width:14px; height:14px; margin:0; accent-color:var(--brand); }
.specs-table { table-layout:fixed; min-width:380px; font-variant-numeric:tabular-nums; }
.specs-table:has(th:nth-child(6)) { min-width:510px; }
.specs-table th, .specs-table td { padding:9px 5px; white-space:pre-line; overflow-wrap:anywhere; line-height:1.4; }
.specs-table thead th { letter-spacing:0; }
.specs-table thead th:first-child { width:20%; }
.side { border-left:1px solid var(--line); }
.specs-table thead th.side { color:var(--ink); font-size:11px; }
.specs-table td.delta { font-size:10px; text-align:center; }
.match { color:var(--green-ink); }
.mismatch { background:var(--red-bg); color:var(--red-ink); font-weight:700; }
</style>
