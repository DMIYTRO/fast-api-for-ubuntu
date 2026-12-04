<script setup>
import { computed } from "vue";

// Битый (обрезанный, не открывающийся) исходник: превью и PDF не построены,
// файлы перенесены в Troubles/<заказ>/, причина возврата «Битий файл…» уже отмечена.
const props = defineProps({ order: { type: Object, default: null } });

const broken = computed(() => {
  const value = props.order?.broken_files;
  return value && typeof value === "object" ? value : null;
});
const names = computed(() => (Array.isArray(broken.value?.files) ? broken.value.files : [])
  .map((file) => (typeof file === "string" ? file : file?.name))
  .filter(Boolean));
</script>

<template>
  <div v-if="broken" class="broken-file-notice" role="alert" data-testid="broken-file-notice">
    <b class="broken-file-title">Битый файл — заказ не открывается</b>
    <ul v-if="names.length" class="broken-file-names">
      <li v-for="name in names" :key="name"><code>{{ name }}</code></li>
    </ul>
    <span v-if="broken.moved === false" class="broken-file-move-error" data-testid="broken-file-move-error">Файлы не удалось перенести: {{ broken.move_error || "причина неизвестна" }}</span>
    <span v-else-if="broken.moved_to" data-testid="broken-file-moved">Файлы перенесены в <code>{{ broken.moved_to }}</code></span>
    <span class="broken-file-hint">Превью и PDF не построены. Верните заказ клиенту — причина «Битий файл…» уже отмечена.</span>
  </div>
</template>

<style>
.broken-file-notice{display:grid;gap:5px;margin:0 0 12px;padding:10px 12px;border:1px solid var(--red-line);border-left:4px solid var(--red);border-radius:9px;background:var(--red-bg);color:var(--red-ink);font-size:12px;line-height:1.45}
.broken-file-title{font-size:13px;font-weight:850}
.broken-file-names{margin:0;padding:0 0 0 16px}
.broken-file-notice code{font-size:11px;color:var(--ink);overflow-wrap:anywhere;word-break:break-word}
.broken-file-move-error{font-weight:800}
.broken-file-hint{color:var(--ink-2)}
</style>
