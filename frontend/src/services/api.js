export class ApiError extends Error {
  constructor(message, status, details) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.details = details;
  }
}

export async function request(path, options = {}) {
  const headers = new Headers(options.headers);
  if (options.body && !(options.body instanceof FormData)) headers.set("Content-Type", "application/json");
  const response = await fetch(path, { credentials: "same-origin", ...options, headers });
  const type = response.headers.get("content-type") || "";
  const payload = type.includes("json") ? await response.json().catch(() => ({})) : await response.text();
  if (!response.ok) {
    if (response.status === 401 && !path.includes("/auth/")) window.dispatchEvent(new CustomEvent("auth:expired"));
    throw new ApiError(payload?.error?.message || payload?.detail || payload?.message || "Не удалось выполнить запрос", response.status, payload);
  }
  return payload;
}

// «Показать разрешение»: разметка ppi изображений PDF заказа (services/lowres_preview.py).
const lowResBase = (runId, orderId) =>
  `/api/checks/${encodeURIComponent(runId)}/orders/${encodeURIComponent(orderId)}/lowres-preview`;

// Без fileId — собранный PDF заказа; с fileId — исходный PDF-файл заказа (заказ без итогового PDF).
const callasFixBase = (runId, orderId, fileId = "") =>
  `/api/checks/${encodeURIComponent(runId)}/orders/${encodeURIComponent(orderId)}/callas/fix${fileId ? `/source/${encodeURIComponent(fileId)}` : ""}`;

// Раскладка сгиба заказа (server/fold_routes.py): расчёт без сохранения, сохранение, сброс на авто.
const foldBase = (runId, orderId) =>
  `/api/checks/${encodeURIComponent(runId)}/orders/${encodeURIComponent(orderId)}/fold`;

export const api = {
  login: (password) => request("/api/auth/login", { method: "POST", body: JSON.stringify({ password }) }),
  logout: () => request("/api/auth/logout", { method: "POST" }),
  session: () => request("/api/auth/session"),
  config: () => request("/api/config"),
  folders: (path = "") => request(`/api/folders?path=${encodeURIComponent(path)}`),
  explore: (path = "") => request(`/api/files-explorer?path=${encodeURIComponent(path)}`),
  deleteFiles: (paths) => request("/api/files-explorer/delete", { method: "POST", body: JSON.stringify({ paths }) }),
  runs: () => request("/api/checks"),
  run: (id, params = {}) => request(`/api/checks/${encodeURIComponent(id)}?${new URLSearchParams(params)}`),
  orders: (id, params = {}) => request(`/api/checks/${encodeURIComponent(id)}/orders?${new URLSearchParams(params)}`),
  order: (runId, orderId) => request(`/api/checks/${encodeURIComponent(runId)}/orders/${encodeURIComponent(orderId)}`),
  orderActions: (runId, orderId) => request(`/api/checks/${encodeURIComponent(runId)}/orders/${encodeURIComponent(orderId)}/actions`),
  start: (body) => request("/api/checks", { method: "POST", body: JSON.stringify(body) }),
  cancel: (id) => request(`/api/checks/${encodeURIComponent(id)}/cancel`, { method: "POST" }),
  correction: (runId, orderId, body) => request(`/api/checks/${encodeURIComponent(runId)}/orders/${encodeURIComponent(orderId)}/correction`, { method: "POST", body: JSON.stringify(body) }),
  uploadReturnPreview: (runId, orderId, file) => request(`/api/checks/${encodeURIComponent(runId)}/orders/${encodeURIComponent(orderId)}/return-preview`, { method: "POST", body: file, headers: { "Content-Type": file.type || "application/octet-stream" } }),
  layeredTiffPreview: (url, method = "GET") => request(url, { method }),
  preparePrint: (body) => request("/api/orders/prepare-print", { method: "POST", body: JSON.stringify(body) }),
  runKits: (id) => request(`/api/checks/${encodeURIComponent(id)}/kits`),
  // Головные карточки комплектов (server/kit_routes.py): сводки, страница заказов комплекта.
  kitGroups: (id, params = { active_only: true }) => request(`/api/checks/${encodeURIComponent(id)}/kit-groups?${new URLSearchParams(params)}`),
  kitOrders: (id, mainId, params = {}) => request(`/api/checks/${encodeURIComponent(id)}/kit-groups/${encodeURIComponent(mainId)}/orders?${new URLSearchParams(params)}`),
  prepareReject: (body) => request("/api/orders/prepare-reject", { method: "POST", body: JSON.stringify(body) }),
  callasPlans: () => request("/api/callas/plans"),
  startCallasFix: (runId, orderId, planKey, fileId = "") => request(`${callasFixBase(runId, orderId, fileId)}`, { method: "POST", body: JSON.stringify({ plan: planKey }) }),
  callasFixStatus: (runId, orderId, fileId = "") => request(`${callasFixBase(runId, orderId, fileId)}`),
  decideCallasFix: (runId, orderId, decision, fileId = "") => request(`${callasFixBase(runId, orderId, fileId)}/decision`, { method: "POST", body: JSON.stringify({ decision }) }),
  lowResPreview: (runId, orderId) => request(lowResBase(runId, orderId), { method: "POST" }),
  attachLowResPreview: (runId, orderId) => request(`${lowResBase(runId, orderId)}/attach`, { method: "POST" }),
  foldPreview: (runId, orderId, body, options = {}) => request(`${foldBase(runId, orderId)}/preview`, { method: "POST", body: JSON.stringify(body), signal: options.signal }),
  saveFold: (runId, orderId, body) => request(foldBase(runId, orderId), { method: "PUT", body: JSON.stringify(body) }),
  resetFold: (runId, orderId) => request(foldBase(runId, orderId), { method: "DELETE" }),
  history: (params = {}) => request(`/api/order-history?${new URLSearchParams(params)}`),
  // Журнал заказа записи истории: найденные проблемы, автоисправления, действия оператора, решение.
  orderJournal: (actionId) => request(`/api/order-history/${encodeURIComponent(actionId)}/journal`),
};
