<script setup>
import { useChecksStore } from "../stores/checks.js";
import { orderIdentity } from "../stores/orderIdentity.js";
import OrderCard from "./OrderCard.vue";

// Карточка заказа текущей проверки с привязкой к стору: одна и та же для списка заказов
// дашборда и для раскрытой строки карточки комплекта.
// toggleSelection — свой выбор (карточка комплекта: главный заказ выбирает весь комплект).
defineProps({ openKitPreview: Function, toggleSelection: Function, order: { type: Object, required: true }, runId: { type: String, default: "" }, reasons: { type: Array, default: () => [] } });
const checks = useChecksStore();
</script>

<template>
  <OrderCard
    :order="order"
    :open-kit-preview="openKitPreview"
    :run-id="runId"
    :reasons="reasons"
    :selected="checks.selected.includes(orderIdentity(order))"
    :paid-design="checks.returnDesignEnabled(order)"
    :design-cost="checks.returnDesignCost(order)"
    @toggle="toggleSelection ? toggleSelection(order) : checks.toggle(order)"
    @decide="checks.decide(order, $event)"
    @return-comment="checks.setReturnComment(order, $event)"
    @return-design="checks.setReturnDesign(order, $event)"
    @return-cost="checks.setReturnDesignCost(order, $event)"
    @fix-applied="checks.refreshAfterFix()"
    @order-updated="checks.applyOrderUpdate($event)"
  />
</template>
