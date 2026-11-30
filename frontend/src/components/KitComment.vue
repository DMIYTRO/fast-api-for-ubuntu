<script setup>
import { computed, onMounted, ref } from "vue";
import { useKitsStore } from "../stores/kits.js";
import { buildReturnComment } from "../stores/returnDrafts.js";

// Комментарий возврата для всего комплекта: назначить всем активным заказам или снять со всех.
const props = defineProps({ mainId: { type: String, required: true }, reasons: { type: Array, default: () => [] }, total: { type: Number, default: 0 } });
const kits = useKitsStore();
const saved = kits.commentOf(props.mainId);
const selected = ref([...saved.reasons]);
const custom = ref(saved.custom);
const search = ref("");
const busy = ref(false);
const message = ref("");

const filteredReasons = computed(() => {
  const query = search.value.trim().toLowerCase();
  return (props.reasons || []).filter((item) => !query || `${item.category} ${item.text}`.toLowerCase().includes(query)).slice(0, 80);
});
const preview = computed(() => buildReturnComment(selected.value, custom.value));
const members = computed(() => kits.members[props.mainId] || []);
const memberTotal = computed(() => members.value.length || props.total);
const assigned = computed(() => kits.assignedCount(props.mainId));
const assignedComment = computed(() => kits.commentOf(props.mainId).comment);

onMounted(() => { kits.ensureMembers(props.mainId).catch(() => {}); });

function toggle(text) {
  selected.value = selected.value.includes(text) ? selected.value.filter((item) => item !== text) : [...selected.value, text];
}
async function assign() {
  if (!preview.value) return;
  busy.value = true; message.value = "";
  try {
    const count = await kits.assignKitComment(props.mainId, { reasons: selected.value, custom: custom.value });
    message.value = `Комментарий назначен ${count} заказам комплекта.`;
  } catch (error) { message.value = error.message; }
  finally { busy.value = false; }
}
async function clearAll() {
  busy.value = true; message.value = "";
  try {
    const count = await kits.clearKitComment(props.mainId);
    selected.value = []; custom.value = "";
    message.value = `Комментарий снят с ${count} ${count % 10 === 1 && count % 100 !== 11 ? "заказа" : "заказов"} комплекта.`;
  } catch (error) { message.value = error.message; }
  finally { busy.value = false; }
}
</script>

<template>
  <section class="kit-comment" aria-label="Комментарий для комплекта">
    <p class="kit-comment-note">Sborka получит один комментарий — через главный заказ {{ mainId }}. Остальные заказы комплекта вернутся локально с тем же текстом.</p>
    <div class="kit-comment-body">
      <div class="kit-comment-pick">
        <input v-model="search" type="search" placeholder="Поиск причины" aria-label="Поиск причины для комплекта">
        <div class="kit-comment-reasons">
          <label v-for="item in filteredReasons" :key="`${item.category}:${item.text}`" class="check">
            <input type="checkbox" :checked="selected.includes(item.text)" @change="toggle(item.text)"><span><small>{{ item.category }}</small>{{ item.text }}</span>
          </label>
          <p v-if="!filteredReasons.length" class="muted">Причины не найдены.</p>
        </div>
      </div>
      <div class="kit-comment-result">
        <label class="kit-comment-custom"><span>Свой комментарий</span><textarea v-model="custom" rows="3" placeholder="Добавится последней строкой"></textarea></label>
        <p class="kit-comment-label">Будет отправлено клиенту</p>
        <pre v-if="preview" class="kit-comment-preview">{{ preview }}</pre>
        <p v-else class="muted">Выберите причины или напишите комментарий.</p>
        <div class="kit-comment-actions">
          <button type="button" class="button primary small" :disabled="busy || !preview" @click="assign">Назначить всем</button>
          <button type="button" class="button secondary small" :disabled="busy" @click="clearAll">Снять со всех</button>
          <span class="kit-comment-count" :title="assignedComment ? `Назначено:\n${assignedComment}` : ''">назначено {{ assigned }} из {{ memberTotal }}</span>
        </div>
        <p v-if="message" class="kit-comment-message" role="status">{{ message }}</p>
      </div>
    </div>
  </section>
</template>

<style scoped>
.kit-comment{display:grid;gap:10px;padding:12px 18px;border-top:1px solid var(--line);background:var(--surface-2)}
.kit-comment-note{margin:0;padding:8px 10px;border:1px solid var(--violet-line);border-radius:9px;background:var(--violet-bg);color:var(--violet-ink);font-size:12px}
.kit-comment-body{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:14px}
.kit-comment-pick{display:grid;gap:6px;align-content:start}
.kit-comment-pick input[type=search],.kit-comment-custom textarea{width:100%;box-sizing:border-box;border:1px solid var(--line);border-radius:8px;padding:7px 9px;background:var(--surface);color:var(--ink);font:inherit;font-size:12px}
.kit-comment-reasons{display:grid;gap:4px;max-height:220px;overflow:auto;padding-right:4px}
.kit-comment-reasons .check{display:flex;gap:7px;align-items:flex-start;font-size:12px;cursor:pointer}
.kit-comment-reasons small{display:block;color:var(--muted);font-size:10px}
.kit-comment-result{display:grid;gap:6px;align-content:start}
.kit-comment-custom{display:grid;gap:4px;font-size:11px;color:var(--muted)}
.kit-comment-label{margin:0;font-size:10px;font-weight:800;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}
.kit-comment-preview{margin:0;padding:8px 10px;border-left:3px solid var(--brand);border-radius:0 8px 8px 0;background:var(--surface);font:inherit;font-size:12px;white-space:pre-wrap}
.kit-comment-actions{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.kit-comment-count{color:var(--muted);font-size:12px}
.kit-comment-message{margin:0;font-size:12px;color:var(--ink-2)}
@media (max-width:820px){.kit-comment-body{grid-template-columns:1fr}}
</style>
