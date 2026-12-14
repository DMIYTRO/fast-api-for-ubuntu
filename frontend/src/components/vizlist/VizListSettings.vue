<script setup>
import { reactive } from "vue";
const props = defineProps({ state: Object, busy: Boolean });
defineEmits(["save", "cancel"]);
const form = reactive({
  sources: props.state.sources.map(source => ({ ...source })),
  archive: props.state.archive, interval: props.state.interval,
});
function addSource() {
  form.sources.push({
    name: "", path: "", type: "ready", enabled: true, group: "",
    destination: form.sources[0]?.destination || "",
  });
}
</script>

<template>
  <form class="surface" @submit.prevent="$emit('save', form)">
    <h2>Папки Визлиста</h2>
    <p class="muted">Укажите пути на сервере внутри /mnt/work20/WORK. Чтобы искать лицо и оборот в нескольких папках, укажите одинаковую группу и папку назначения.</p>
    <fieldset v-for="(source, index) in form.sources" :key="index" :disabled="busy">
      <legend>Источник {{ index + 1 }}</legend>
      <label>Название<input v-model.trim="source.name" required></label>
      <label>Обработка<select v-model="source.type" @change="source.group = ''">
        <option value="ready">Готовый PDF</option><option value="pair">Face + Back</option>
      </select></label>
      <label v-if="source.type === 'pair'">Группа поиска<input v-model.trim="source.group" placeholder="Только эта папка"></label>
      <label class="wide">Откуда<input v-model.trim="source.path" required></label>
      <label class="wide">Куда<input v-model.trim="source.destination" required></label>
      <label><input v-model="source.enabled" type="checkbox"> Включён</label>
      <button type="button" class="button danger small" @click="form.sources.splice(index, 1)">Убрать из списка</button>
    </fieldset>
    <button type="button" class="button secondary" :disabled="busy" @click="addSource">＋ Добавить источник</button>
    <fieldset :disabled="busy">
      <label class="wide">Архив исходников на 14 дней<input v-model.trim="form.archive" required></label>
      <label>Сканирование, сек.<input v-model.number="form.interval" type="number" min="5" max="3600" required></label>
    </fieldset>
    <button class="button primary" :disabled="busy || !form.sources.length">Сохранить</button>
    <button type="button" class="button ghost" :disabled="busy" @click="$emit('cancel')">Отмена</button>
  </form>
</template>

<style scoped>
form {padding:22px}
fieldset {margin:16px 0;min-width:0;display:flex;align-items:center;gap:14px;flex-wrap:wrap;border:1px solid var(--line);border-radius:10px;padding:14px}
legend {font-weight:700}
label {min-width:0}
label.wide {flex:1 1 365px}
input,select {margin-top:5px}
input[type=checkbox] {width:auto}
</style>
