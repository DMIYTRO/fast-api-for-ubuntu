import { defineStore } from "pinia";
import { computed, ref } from "vue";
import { vizlist } from "../services/vizlist.js";

export const selectable = (item) => ["ready", "size"].includes(item.status);
export const needsReview = (item) => item.status === "size" || item.api_warning || item.rotated;

export const useVizList = defineStore("vizlist", () => {
  const state = ref({ items: [], sources: [], history: [], errors: [] });
  const selected = ref(new Set());
  const busy = ref(false);
  const loaded = ref(false);
  const connectionError = ref("");
  const notice = ref("");
  const failures = ref([]);
  const conflicts = ref([]);
  let generation = 0;
  let loading = false;

  async function load() {
    if (busy.value || loading) return;
    const current = ++generation;
    loading = true;
    try {
      const data = await vizlist.state();
      if (generation !== current) return;
      state.value = data;
      const available = new Set(data.items.filter(selectable).map(item => item.id));
      for (const id of selected.value) if (!available.has(id)) selected.value.delete(id);
      connectionError.value = "";
      loaded.value = true;
    } catch (error) {
      if (generation === current) connectionError.value = error.message;
    } finally {
      if (generation === current) loading = false;
    }
  }

  async function run(action) {
    if (busy.value) return false;
    generation++;
    loading = false;
    busy.value = true;
    notice.value = "";
    failures.value = [];
    try {
      await action();
      return true;
    } catch (error) {
      failures.value = [error.message];
      return false;
    } finally {
      busy.value = false;
      await load();
    }
  }

  function refresh() { return run(() => vizlist.refresh()); }
  function save(settings) {
    return run(async () => {
      await vizlist.save(settings);
      selected.value.clear();
      notice.value = "Настройки сохранены";
    });
  }

  // A conflict retry uses only the individually confirmed files from the first response.
  function publish(items, replace = false) {
    if (!items.length) return;
    const batch = new Map(items.map(item => [item.id, item]));
    const ids = [...batch.keys()];
    const force = items.filter(item => item.status === "size").map(item => item.id);
    return run(async () => {
      conflicts.value = [];
      const { results } = await vizlist.print({ ids, force, replace: replace ? ids : [] });
      let sent = 0;
      for (const result of results) {
        const item = batch.get(result.id);
        if (!item) continue;
        if (result.status === "sent") {
          selected.value.delete(result.id);
          sent++;
        } else if (result.status === "conflict" && !replace) {
          conflicts.value.push({ ...item, conflict: result.message });
        } else {
          failures.value.push(`${item.filename} — ${result.message}`);
        }
      }
      notice.value = `Передано в Визлист — ${sent} из ${ids.length}`;
    });
  }
  const canPrint = computed(() => loaded.value && !busy.value && !connectionError.value);
  return { state, loaded, busy, connectionError, notice, failures, conflicts, selected, canPrint, load, refresh, save, publish };
});
