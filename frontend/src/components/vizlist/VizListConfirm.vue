<script setup>
import { onMounted, ref } from "vue";
const props = defineProps({ items: Array, replace: Boolean, disabled: Boolean });
const emit = defineEmits(["cancel", "confirm"]);
const dialog = ref(null);
const checked = ref([]);
function confirm() {
  emit("confirm", props.replace ? props.items.filter(item => checked.value.includes(item.id)) : props.items);
}
onMounted(() => dialog.value.showModal());
</script>

<template>
  <dialog ref="dialog" class="surface" aria-labelledby="viz-confirm" @cancel.prevent="$emit('cancel')">
    <h2 id="viz-confirm">{{ replace ? "Заменить PDF в папке назначения?" : "Отправить с отклонением размера?" }}</h2>
    <p v-if="replace">Отметьте файлы для замены. Существующие PDF будут перезаписаны.</p>
    <p v-else>Размер отмеченных красным файлов выходит за пределы допуска. После подтверждения будут отправлены все выбранные заказы.</p>
    <div class="list">
      <label v-for="item in items" :key="item.id">
        <input v-if="replace" v-model="checked" type="checkbox" :value="item.id">
        <span>
          <strong>{{ item.filename }}</strong>
          <span v-if="item.destination">{{ item.destination }}</span>
          <span v-if="item.conflict">{{ item.conflict }}</span>
          <b v-if="item.status === 'size'" class="size">Принудительная передача без исправления размера · {{ item.message || "Размер не совпадает" }}</b>
          <b v-if="item.rotated">Сторона повёрнута автоматически</b>
          <b v-if="item.api_warning">Постработы не получены</b>
        </span>
      </label>
    </div>
    <footer>
      <button class="button secondary" autofocus @click="$emit('cancel')">Отмена</button>
      <button class="button" :class="replace ? 'danger' : 'primary'" :disabled="disabled || (replace && !checked.length)" @click="confirm">
        {{ replace ? 'Заменить' : 'Подтвердить' }} ({{ replace ? checked.length : items.length }})
      </button>
    </footer>
  </dialog>
</template>

<style scoped>
dialog {width:min(660px,95vw);color:var(--ink);padding:22px}
dialog::backdrop {background:rgba(8,16,32,.65)}
.list {max-height:52vh;overflow:auto}
label {display:flex;gap:10px;align-items:flex-start;border-top:1px solid var(--line);padding:12px 0;overflow-wrap:anywhere}
input {width:16px;height:16px;flex:none}
span {display:grid;gap:5px;min-width:0}
b {color:var(--amber-ink)}
.size {color:var(--red)}
footer {display:flex;gap:12px;justify-content:flex-end;margin-top:16px}
</style>
