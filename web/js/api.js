// 统一封装本地 FastAPI REST & SSE 接口调用（零外部依赖）

export const CAT_COLORS = {
  1: "#5ea4ff",
  2: "#3ecea2",
  3: "#ff9f43",
  4: "#c57aff",
  5: "#ff6384",
  6: "#ff4545",
  7: "#56e0d6",
  8: "#a8b0c4",
  9: "#7ce060",
  10: "#d6aaff",
};

export const CAT_NAMES = {
  1: "履历类材料",
  2: "自传类材料",
  3: "考核鉴定类材料",
  4: "学历学位职称培训类",
  5: "政审审计审核类",
  6: "党团类材料",
  7: "表彰奖励类材料",
  8: "违规违纪处分类",
  9: "工资任免聘用类",
  10: "其他类材料",
};

export const CAT_SHORT = {
  1: "履历", 2: "自传", 3: "考核鉴定", 4: "学历职称", 5: "政审审计",
  6: "党团", 7: "奖励", 8: "处分", 9: "工资任免", 10: "其他",
};

export async function apiFetch(url, options = {}) {
  const headers = Object.assign({}, options.headers || {});
  if (options.body && typeof options.body === "object" && !(options.body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(options.body);
  }
  const resp = await fetch(url, { ...options, headers, cache: "no-store" });
  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { raw: text };
  }
  if (!resp.ok) {
    const detail = (data && (data.detail || data.message || data.error)) || `HTTP ${resp.status}`;
    const err = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

export function toast(msg, type = "info", ms = 3400) {
  const box = document.getElementById("toast-container");
  if (!box) return;
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), ms);
}

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function pageImageUrl(batchId, pageId, kind = "full", rotation = null) {
  const params = new URLSearchParams({ kind, batch_id: batchId || "" });
  if (rotation !== null && rotation !== undefined) {
    params.set("rotation", String(rotation));
  }
  return `/api/pages/${encodeURIComponent(pageId)}/image?${params.toString()}`;
}
