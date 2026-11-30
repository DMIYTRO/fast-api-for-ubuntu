<script setup>
import { computed, onMounted, ref } from "vue";
import { useKitsStore } from "../stores/kits.js";
import { buildReturnComment, CONFIDENCE_LABELS, peekReturnDraft } from "../stores/returnDrafts.js";

// Комментарий возврата для всего комплекта: назначить всем активным заказам или снять со всех.
// «Предложено проверкой» — подсказки всех активных заказов комплекта (сводка комплекта);
// уверенные из них уже идут по умолчанию в комментарий заказа, через который возврат уйдёт в Sborka.
const props = defineProps({ mainId: { type: String, required: true }, reasons: { type: Array, default: () => [] }, total: { type: Number, default: 0 } });
const kits = useKitsStore();
const summary = computed(() => kits.summaryOf(props.mainId));
const suggestions = computed(() => {
  const seen = new Set();
  return (summary.value?.return_suggestions || [])
    .filter((item) => item && typeof item.text === "string" && item.text.trim() && !seen.has(item.text) && seen.add(item.text));
});
const suggestedTexts = computed(() => new Set(suggestions.value.map((item) => item.text)));
const headId = computed(() => String(summary.value?.return_head_id || ""));
const headNumber = computed(() => headId.value.split(":").pop() || props.mainId);
// Начальный выбор: назначенный ранее комментарий комплекта, затем правка оператора в карточке
// головного заказа, иначе — уверенные предложения проверки (то, что уйдёт по умолчанию).
const saved = kits.commentOf(props.mainId);
const headDraft = headId.value ? peekReturnDraft(`aggregate:${headId.value}`) : undefined;
const initial = saved.comment
  ? { reasons: saved.reasons, custom: saved.custom }
  : headDraft?.touched
    ? { reasons: headDraft.selected, custom: headDraft.custom }
    : { reasons: suggestions.value.filter((item) => item.preselect === true).map((item) => item.text), custom: "" };
const selected = ref([...initial.reasons]);
const custom = ref(initial.custom || "");
const search = ref("");
const busy = ref(false);
const message = ref("");

const filteredReasons = computed(() => {
  const query = search.value.trim().toLowerCase();
  return (props.reasons || [])
    .filter((item) => (query ? `${item.category} ${item.text}`.toLowerCase().includes(query) : !suggestedTexts.value.has(item.text)))
    .slice(0, 80);
});
const ordersText = (item) => {
  const ids = (item.order_ids || []).map(String);
  if (!ids.length) return "";
  const shown = ids.slice(0, 5).join(", ");
  return ids.length > 5 ? `${shown} и ещё ${ids.length - 5}` : shown;
};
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
    <p class="kit-comment-note">Sborka получит один комментарий — через главный заказ {{ mainId }}<template v-if="headNumber !== String(mainId)"> (главного нет в проверке: текст возьмётся из заказа {{ headNumber }})</template>. Предложения проверки по всем заказам комплекта отмечены и уйдут по умолчанию; «Назначить всем» даст выбранный текст каждому заказу комплекта.</p>
    <div class="kit-comment-body">
      <div class="kit-comment-pick">
        <div v-if="suggestions.length" class="kit-comment-suggestions">
          <p class="kit-comment-label">Предложено проверкой</p>
          <label v-for="item in suggestions" :key="item.text" class="check kit-comment-suggestion">
            <input type="checkbox" :checked="selected.includes(item.text)" @change="toggle(item.text)">
            <span>
              <small>{{ item.category }}<b v-if="CONFIDENCE_LABELS[item.confidence]" class="kit-comment-confidence">{{ CONFIDENCE_LABELS[item.confidence] }}</b><template v-if="ordersText(item)"> · заказы {{ ordersText(item) }}</template></small>
              {{ item.text }}
              <em v-if="item.evidence" class="kit-comment-evidence">{{ item.evidence }}</em>
            </span>
          </label>
        </div>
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
.kit-comment-suggestions{display:grid;gap:4px;padding:8px 10px;border:1px solid var(--line);border-radius:9px;background:var(--surface)}
.kit-comment-suggestion{display:flex;gap:7px;align-items:flex-start;font-size:12px;cursor:pointer}
.kit-comment-suggestion small{display:block;color:var(--muted);font-size:10px}
.kit-comment-confidence{margin-left:6px;font-weight:700}
.kit-comment-evidence{display:block;color:var(--muted);font-size:11px;font-style:normal;overflow-wrap:anywhere}
.kit-comment-result{display:grid;gap:6px;align-content:start}
.kit-comment-custom{display:grid;gap:4px;font-size:11px;color:var(--muted)}
.kit-comment-label{margin:0;font-size:10px;font-weight:800;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}
.kit-comment-preview{margin:0;padding:8px 10px;border-left:3px solid var(--brand);border-radius:0 8px 8px 0;background:var(--surface);font:inherit;font-size:12px;white-space:pre-wrap}
.kit-comment-actions{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.kit-comment-count{color:var(--muted);font-size:12px}
.kit-comment-message{margin:0;font-size:12px;color:var(--ink-2)}
@media (max-width:820px){.kit-comment-body{grid-template-columns:1fr}}
</style>
