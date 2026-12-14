import { request } from "./api.js";

const root = "/api/vizlist";
export const vizlist = {
  state: () => request(`${root}/state`, { cache: "no-store" }),
  refresh: () => request(`${root}/refresh`, { method: "POST" }),
  save: (settings) => request(`${root}/settings`, { method: "PUT", body: JSON.stringify(settings) }),
  print: (batch) => request(`${root}/print`, { method: "POST", body: JSON.stringify(batch) }),
};

export function previewFiles(item, frame) {
  return (item.pages || []).map((page, index) => {
    const url = `${root}/preview/${encodeURIComponent(item.id)}/${index + 1}?plain=${!frame}`;
    return {
      ...page, id: `${item.id}-${index}`, side: index ? "back" : "face",
      filename: `${page.width_mm} × ${page.height_mm} мм`,
      thumbnail_url: frame ? `${url}&thumb=true` : url, full_preview_url: url,
    };
  });
}
