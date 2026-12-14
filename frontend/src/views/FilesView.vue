<script setup>
import { computed, onMounted, ref } from "vue";
import { useRouter } from "vue-router";
import { useAuthStore } from "../stores/auth.js";
import { api } from "../services/api.js";
import AppHeader from "../components/AppHeader.vue";

// Проводник по входной папке (server/file_explorer_routes.py).
const auth = useAuthStore();
const router = useRouter();
const listing = ref(null);
const loading = ref(false);
const deleting = ref(false);
const error = ref("");
const notice = ref("");
const search = ref("");
const selected = ref(new Set());

const path = computed(() => listing.value?.path || "");
const crumbs = computed(() => path.value.split("/").filter(Boolean).map((name, index, all) => ({ name, path: all.slice(0, index + 1).join("/") })));
const matches = (item) => item.name.toLowerCase().includes(search.value.trim().toLowerCase());
const folders = computed(() => (listing.value?.folders || []).filter(matches));
const files = computed(() => (listing.value?.files || []).filter(matches));
const fullPath = (name) => (path.value ? `${path.value}/${name}` : name);
// Отмеченными считаются только видимые файлы: скрытое поиском не удаляется.
const chosen = computed(() => files.value.filter((file) => selected.value.has(file.name)));
const allChosen = computed(() => files.value.length > 0 && chosen.value.length === files.value.length);

const formatDate = (seconds) => new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short" }).format(new Date(seconds * 1000));
function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} Б`;
  if (bytes < 1024 ** 2) return `${Math.round(bytes / 1024)} КБ`;
  return `${(bytes / 1024 ** 2).toFixed(1)} МБ`;
}

async function load(target = path.value) {
  loading.value = true; error.value = "";
  if (target !== path.value) { search.value = ""; notice.value = ""; }
  try {
    listing.value = await api.explore(target);
    selected.value = new Set();
  } catch (value) { error.value = value.message; }
  finally { loading.value = false; }
}
function toggle(name) {
  const next = new Set(selected.value);
  if (!next.delete(name)) next.add(name);
  selected.value = next;
}
function toggleAll() { selected.value = new Set(allChosen.value ? [] : files.value.map((file) => file.name)); }

async function remove(names) {
  if (!names.length || deleting.value) return;
  const what = names.length === 1 ? `файл «${names[0]}»` : `выбранные файлы (${names.length})`;
  if (!window.confirm(`Удалить ${what}? Из корзины Deleted файлы удаляются автоматически по сроку хранения.`)) return;
  deleting.value = true; notice.value = ""; error.value = "";
  try {
    const result = await api.deleteFiles(names.map(fullPath));
    await load();
    notice.value = `Удалено: ${result.deleted.length}`;
    error.value = result.failed.map((item) => `${item.path}: ${item.message}`).join("; ");
  } catch (value) { error.value = value.message; }
  finally { deleting.value = false; }
}

async function logout() { await auth.logout(); router.replace("/login"); }
function newCheck() { router.push("/"); }
onMounted(() => load(""));
</script>

<template>
  <AppHeader :path="listing?.root" status="completed" @new-check="newCheck" @logout="logout" />
  <main class="files-page">
    <header class="files-title">
      <div>
        <p class="eyebrow">Проводник</p>
        <h1>Входящие файлы</h1>
      </div>
      <RouterLink class="button secondary small" to="/">← К проверке</RouterLink>
    </header>
    <nav class="files-crumbs" aria-label="Путь">
      <button type="button" @click="load('')">Входная папка</button>
      <template v-for="crumb in crumbs" :key="crumb.path"><span>/</span><button type="button" @click="load(crumb.path)">{{ crumb.name }}</button></template>
    </nav>
    <div class="files-toolbar">
      <input v-model="search" type="search" placeholder="Поиск по имени" aria-label="Поиск по имени">
      <button class="button secondary small" type="button" :disabled="loading" @click="load()">Обновить</button>
      <button v-if="listing?.can_delete" class="button danger small files-delete" type="button" :disabled="!chosen.length || deleting" @click="remove(chosen.map((file) => file.name))">Удалить выбранные ({{ chosen.length }})</button>
      <span v-if="notice" class="muted" role="status">{{ notice }}</span>
    </div>
    <p v-if="error" class="page-error" role="alert">{{ error }}</p>
    <p v-if="listing && !listing.can_delete" class="muted">Служебная папка: только просмотр.</p>
    <section v-if="listing" class="surface files-list">
      <table class="specs-table">
        <thead>
          <tr>
            <th class="files-check"><input v-if="listing.can_delete && files.length" type="checkbox" :checked="allChosen" aria-label="Выбрать все" @change="toggleAll"></th>
            <th>Имя</th><th>Размер</th><th>Изменён</th><th></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="folder in folders" :key="`d:${folder.name}`" class="files-folder">
            <td></td>
            <td class="files-name"><button type="button" @click="load(fullPath(folder.name))">📁 {{ folder.name }}</button></td>
            <td>—</td><td>{{ formatDate(folder.modified) }}</td><td></td>
          </tr>
          <tr v-for="file in files" :key="`f:${file.name}`" class="files-file">
            <td class="files-check"><input v-if="listing.can_delete" type="checkbox" :checked="selected.has(file.name)" :aria-label="`Выбрать ${file.name}`" @change="toggle(file.name)"></td>
            <td class="files-name">{{ file.name }}</td>
            <td>{{ formatSize(file.size) }}</td><td>{{ formatDate(file.modified) }}</td>
            <td><button v-if="listing.can_delete" class="button danger small files-remove" type="button" :disabled="deleting" @click="remove([file.name])">Удалить</button></td>
          </tr>
          <tr v-if="!folders.length && !files.length"><td colspan="5" class="muted">{{ search ? "Ничего не найдено" : "Папка пуста" }}</td></tr>
        </tbody>
      </table>
    </section>
    <p v-if="listing && listing.total_files > listing.files.length" class="muted">Показаны первые {{ listing.files.length }} файлов из {{ listing.total_files }}.</p>
  </main>
</template>

<style scoped>
.files-page{max-width:1200px;margin:0 auto;padding:28px 20px 70px}.files-title{display:flex;justify-content:space-between;align-items:center;gap:14px;margin-bottom:14px}.files-title h1{margin:0}.files-title a{text-decoration:none}.files-crumbs{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-bottom:10px;color:var(--muted)}.files-crumbs button,.files-name button{border:0;background:transparent;padding:0;cursor:pointer;color:var(--brand-ink);font-weight:750}.files-toolbar{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin-bottom:12px}.files-toolbar input{min-width:240px;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--surface);color:var(--ink)}.files-list{overflow-x:auto}.files-check{width:36px}.specs-table .files-name{white-space:normal;word-break:break-all;width:100%}
</style>
