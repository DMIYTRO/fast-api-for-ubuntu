<script setup>
import { computed, ref } from "vue";
import { groupPitStopIssues, issueObjectLabel } from "./issueGroups.js";
import { visiblePitStopIssues } from "./pitstopBaseline.js";

const props = defineProps({
  pitstop: { type: Object, required: true },
  sectionTitle: { type: String, default: "Проверка PDF" },
});
// null — оператор ещё не нажимал кнопку: список открыт при жёлтом и красном статусе.
const toggled = ref(null);
const counts = computed(() => props.pitstop.counts || {});
// Без находок, добавленных исправлением Callas; counts/verdict бэкенд уже скорректировал.
const issues = computed(() => visiblePitStopIssues(props.pitstop.issues));
// Одна строка на тип проблемы (severity + actionID/сообщение): "N объектов, страницы: …".
const groupedIssues = computed(() => groupPitStopIssues(issues.value).map((group, index) => ({ ...group, key: `${group.source}-${group.severity}-${group.code}-${index}` })));
const groupDetails = (group) => {
  const parts = [];
  if (group.objects != null) parts.push(`${group.objects} ${issueObjectLabel(group.objects)}`);
  else if (group.count > 1) parts.push(`Повторений: ${group.count}`);
  if (group.pages?.length) parts.push(`страницы: ${group.pages.join(", ")}`);
  return parts.join(", ");
};
// Облегчённая проверка: часть замечаний записана как информация и не влияет на вердикт.
const policyNote = computed(() => {
  if (props.pitstop.check_policy !== "basic") return "";
  const demoted = groupedIssues.value.filter((group) => group.policy_demoted).length;
  const before = props.pitstop.verdict_before_policy;
  if (!demoted && !before) return "Облегчённая проверка (Input)";
  const parts = ["Облегчённая проверка (Input)"];
  if (demoted) parts.push(`замечаний как информация: ${demoted}`);
  if (before && before !== props.pitstop.verdict) parts.push(`вердикт по полной проверке: ${before}`);
  return parts.join(" · ");
});
const executionStatus = computed(() => String(props.pitstop.execution_status || "").toLowerCase());
const verdict = computed(() => String(props.pitstop.verdict || "").toLowerCase());
const pending = computed(() => ["", "not_started", "queued", "pending", "running", "checking", "processing"].includes(executionStatus.value));
const technicalFailure = computed(() => ["failed", "error", "technical_error"].includes(executionStatus.value));
const pdfError = computed(() => !technicalFailure.value && ["error", "failed", "rejected"].includes(verdict.value));
const tone = computed(() => technicalFailure.value || pdfError.value ? "error" : pending.value ? "pending" : verdict.value === "warning" ? "warning" : "passed");
const title = computed(() => {
  if (technicalFailure.value) return "Технический сбой PitStop";
  if (pending.value) return "PitStop проверяет PDF";
  if (pdfError.value) return "PDF не прошёл PitStop";
  if (verdict.value === "warning") return "PitStop: есть предупреждения";
  return "PDF прошёл PitStop";
});
const expanded = computed(() => toggled.value ?? ["warning", "error"].includes(tone.value));
const reportUrls = computed(() => {
  const reports = props.pitstop.reports || {};
  return {
    json: reports.json_url || reports.json || props.pitstop.report_json_url || props.pitstop.json_url,
    xml: reports.xml_url || reports.xml || props.pitstop.report_xml_url || props.pitstop.xml_url,
  };
});
const checkedAt = computed(() => {
  if (!props.pitstop.checked_at) return "";
  const value = new Date(props.pitstop.checked_at);
  return Number.isNaN(value.getTime()) ? props.pitstop.checked_at : value.toLocaleString("ru-RU");
});
const profileLabel = computed(() => {
  const profile = props.pitstop.profile;
  if (!profile) return "—";
  if (typeof profile === "string") return profile;
  const name = profile.name || profile.key || "—";
  return profile.version ? `${name} · ${profile.version}` : name;
});
</script>

<template>
  <section class="pitstop-report" :class="`pitstop-${tone}`" :aria-label="title">
    <header class="pitstop-head">
      <div>
        <p class="section-title">{{ sectionTitle }}</p>
        <strong>{{ title }}</strong>
      </div>
      <span class="pitstop-mark" aria-hidden="true">{{ pending ? "…" : (technicalFailure || pdfError ? "!" : "✓") }}</span>
    </header>

    <p v-if="technicalFailure" class="pitstop-technical-note">PDF не признан бракованным: сервис проверки не завершил работу. Печать заблокирована до повторной проверки.<span v-if="pitstop.technical_error"> Причина: {{ pitstop.technical_error }}</span></p>
    <dl class="pitstop-meta">
      <div><dt>Профиль</dt><dd>{{ profileLabel }}</dd></div>
      <div><dt>Страниц</dt><dd>{{ pitstop.pages ?? "—" }}</dd></div>
      <div><dt>Ошибок</dt><dd>{{ counts.errors ?? 0 }}</dd></div>
      <div><dt>Предупреждений</dt><dd>{{ counts.warnings ?? 0 }}</dd></div>
      <div v-if="counts.critical_failures"><dt>Критических сбоев</dt><dd>{{ counts.critical_failures }}</dd></div>
      <div v-if="counts.noncritical_failures"><dt>Некритических сбоев</dt><dd>{{ counts.noncritical_failures }}</dd></div>
      <div v-if="counts.fixes"><dt>Исправлений</dt><dd>{{ counts.fixes }}</dd></div>
      <div v-if="checkedAt"><dt>Проверено</dt><dd>{{ checkedAt }}</dd></div>
    </dl>

    <p v-if="policyNote" class="pitstop-policy-note">{{ policyNote }}</p>
    <button v-if="issues.length" type="button" class="pitstop-toggle" @click="toggled = !expanded">
      {{ expanded ? "Скрыть проблемы" : `Показать проблемы (${groupedIssues.length})` }}
    </button>
    <ul v-if="expanded" class="pitstop-issues">
      <li v-for="issue in groupedIssues" :key="issue.key" :class="`issue-${issue.severity}`">
        <span>
          {{ issue.samples?.[0] || issue.message }}
          <em v-if="issue.category_label" class="policy-category">{{ issue.category_label }}</em>
          <small v-if="issue.policy_demoted && issue.resolution_relief" class="policy-note policy-demoted">не влияет на статус ({{ issue.resolution_relief === "gradient_ramp" ? "градиент, не изображение" : issue.resolution_relief === "small_visible_area" ? "видимая площадь в пределах допуска" : "разрешение не ниже нормы" }})</small>
          <small v-else-if="issue.policy_demoted" class="policy-note policy-demoted">не влияет на статус (облегчённая проверка)</small>
          <small v-if="issue.policy_unclassified" class="policy-note policy-unclassified">новая проверка: не классифицирована</small>
        </span>
        <small v-if="groupDetails(issue)" class="pitstop-issue-count">{{ groupDetails(issue) }}</small>
      </li>
    </ul>

    <footer v-if="reportUrls.json || reportUrls.xml" class="pitstop-links">
      <a v-if="reportUrls.json" :href="reportUrls.json" target="_blank" rel="noopener">Отчёт JSON ↗</a>
      <a v-if="reportUrls.xml" :href="reportUrls.xml" target="_blank" rel="noopener">Отчёт XML ↗</a>
    </footer>
  </section>
</template>
