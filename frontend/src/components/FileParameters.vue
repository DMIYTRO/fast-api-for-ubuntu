<script setup>
defineProps({ file: Object });
const value = (input, unit = "") => input != null && input !== "" ? `${input}${unit}` : "—";
const number = (input) => {
  const parsed = Number(input);
  return Number.isFinite(parsed) ? parsed.toFixed(1) : "—";
};
// В файле нет разрешения (JPEG/PNG без плотности): мм и DPI неизвестны, показываем пиксели.
const noResolution = (file) => file?.resolution_specified === false;
// Размер такого файла — пересчёт пикселей при assumed_dpi (как в программах оператора).
const size = (file) => {
  if (file?.broken) return "битый файл";
  if (!noResolution(file)) return `${number(file.width_mm ?? file.actual_width_mm)} × ${number(file.height_mm ?? file.actual_height_mm)} мм`;
  const pixels = `${value(file.width_px)} × ${value(file.height_px)} px`;
  const [w, h] = file.assumed_size_mm || [];
  return w && h ? `≈${number(w)} × ${number(h)} мм (${pixels} при ${Math.round(file.assumed_dpi)} DPI)` : pixels;
};
const dpi = (file) => {
  if (file?.broken) return "битый файл";
  if (noResolution(file)) return "не указано в файле";
  if (file?.pdf_content_type === "vector") return "Вектор";
  return `${number(file?.dpi_x ?? file?.pdf_min_dpi)} × ${number(file?.dpi_y ?? file?.pdf_min_dpi)}`;
};
</script>
<template>
  <div class="file-params">
    <strong :title="file.filename">{{ file.filename }}<span v-if="file.source_folder" class="source-folder-chip" :title="`Файл найден в подпапке ${file.source_folder}`">{{ file.source_folder }}</span></strong>
    <dl>
      <div><dt>Размер</dt><dd>{{ size(file) }}</dd></div>
      <div v-if="file.size_fix?.detail"><dt>Коррекция</dt><dd>{{ file.size_fix.detail }}</dd></div>
      <div><dt>DPI</dt><dd>{{ dpi(file) }}</dd></div>
      <div v-if="file.downsampled_from_dpi"><dt>Уменьшено с</dt><dd>{{ number(file.downsampled_from_dpi) }} DPI</dd></div>
      <div><dt>Цвет</dt><dd>{{ value(file.colorspace || file.color_space) }}</dd></div>
      <div><dt>Формат</dt><dd>{{ value(file.format) }}</dd></div>
    </dl>
    <a v-if="file.source_url || file.id" :href="file.source_url || `/api/files/${file.id}/source`" target="_blank">Открыть исходник ↗</a>
  </div>
</template>
