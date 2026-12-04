// Тип исходного файла заказа для иконки в шапке карточки. Файл из подпапки CorelDRAW
// (папка полной проверки, туда кладут макеты из CorelDRAW) — «CorelDRAW», остальные — по расширению.
const TYPES = {
  cdr: { key: "cdr", label: "CDR", name: "CorelDRAW" },
  pdf: { key: "pdf", label: "PDF", name: "PDF" },
  tiff: { key: "tiff", label: "TIF", name: "TIFF" },
  jpeg: { key: "jpeg", label: "JPG", name: "JPEG" },
  png: { key: "png", label: "PNG", name: "PNG" },
};
const EXTENSIONS = { cdr: "cdr", pdf: "pdf", tif: "tiff", tiff: "tiff", jpg: "jpeg", jpeg: "jpeg", png: "png" };

export function sourceType(file) {
  const name = String(file?.filename || file?.name || "");
  const extension = name.includes(".") ? name.split(".").pop().toLowerCase() : "";
  if (String(file?.source_folder || "").toLowerCase() === "coreldraw" || extension === "cdr") return TYPES.cdr;
  const key = EXTENSIONS[extension];
  return key ? TYPES[key] : null;
}

// Уникальные типы файлов заказа в порядке файлов, с именами файлов для подсказки.
export function sourceTypes(files) {
  const byKey = new Map();
  for (const file of files || []) {
    const type = sourceType(file);
    if (!type) continue;
    const entry = byKey.get(type.key) || { ...type, files: [] };
    entry.files.push(String(file.filename || file.name || ""));
    byKey.set(type.key, entry);
  }
  return [...byKey.values()].map((entry) => ({
    ...entry,
    title: `Исходник ${entry.name}: ${entry.files.filter(Boolean).join(", ") || "файл"}`,
  }));
}
