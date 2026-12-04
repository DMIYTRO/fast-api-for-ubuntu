const sheetAspect = (file) => {
  const width = Number(file?.width_mm ?? file?.actual_width_mm);
  const height = Number(file?.height_mm ?? file?.actual_height_mm);
  const [w, h] = width > 0 && height > 0 ? [width, height] : [210, 297];
  // Альбомный лист ограничен шириной ячейки, книжный — высотой.
  return w > h
    ? { aspectRatio: `${w} / ${h}`, width: "100%", height: "auto" }
    : { aspectRatio: `${w} / ${h}`, height: "100%", width: "auto" };
};

const withQuery = (url, key, value) => {
  const [path, query = ""] = url.split("?");
  const params = new URLSearchParams(query);
  params.set(key, value);
  return `${path}?${params.toString()}`;
};
const versioned = (url, version) => (url && version != null && version !== "" ? withQuery(url, "v", String(version)) : url);
// Битый исходник (broken: true) превью не имеет: не запрашиваем /api/files/{id}/preview (404 через много секунд).
export const thumbnailUrl = (file, version) => file?.broken ? "" : versioned(file?.thumbnail_url || file?.preview_url || (file?.id ? `/api/files/${encodeURIComponent(file.id)}/preview?size=thumbnail` : ""), version);
export const fullPreviewUrl = (file, version) => {
  if (file?.broken) return "";
  const thumbnail = thumbnailUrl(file, version);
  return versioned(file?.full_preview_url || (thumbnail && withQuery(thumbnail, "size", "full")), version);
};

export function previewSides(files = [], version) {
  const sideOf = (file) => String(file.side || file.parsed?.side || "").toLowerCase();
  const duplexPdf = files.find((file) =>
    Number(file.page_count) === 2 && Array.isArray(file.preview_paths) && file.preview_paths.length >= 2
  );
  if (duplexPdf) {
    const page = (number, side) => {
      const thumbnail = withQuery(thumbnailUrl(duplexPdf, version), "page", number);
      return {
        ...duplexPdf,
        id: `${duplexPdf.id}:${side}`,
        side,
        filename: `${duplexPdf.filename || duplexPdf.name} - ${side}`,
        thumbnail_url: thumbnail,
        full_preview_url: withQuery(withQuery(duplexPdf.full_preview_url || thumbnailUrl(duplexPdf, version), "size", "full"), "page", number),
      };
    };
    return [
      { side: "face", file: page(1, "face") },
      { side: "back", file: page(2, "back") },
    ];
  }
  const face = files.find((file) => sideOf(file) === "face") || null;
  const back = files.find((file) => sideOf(file) === "back") || null;
  const duplex = files.some((file) => Number(file.parsed?.back_colors) > 0);
  if (!face && !back) {
    // Файл без стороны в имени (одностраничный PDF односторонней печати).
    return [{ side: "face", file: files[0] || null }];
  }
  // Двусторонний заказ без одной из сторон: на её месте пустой лист, а не другая сторона
  // (заказ 26262655 — один back, он показывался как Face).
  const present = face || back;
  const missing = (side) => ({ side, file: null, missing: true, aspect: sheetAspect(present) });
  return [
    face ? { side: "face", file: face } : missing("face"),
    ...(back ? [{ side: "back", file: back }] : duplex ? [missing("back")] : []),
  ];
}
