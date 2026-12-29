import { apiFetch, toast, escapeHtml } from "./api.js";

const STORAGE_KEY_OUTPUT_ROOT = "archive_v2_export_output_root";

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let idx = 0;
  let val = n;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return idx === 0 ? `${Math.round(val)} ${units[idx]}` : `${val.toFixed(val >= 100 ? 0 : val >= 10 ? 1 : 2)} ${units[idx]}`;
}

export class ExportModal {
  constructor(app) {
    this.app = app;
    this.bindEvents();
  }

  bindEvents() {
    document.getElementById("btn-open-export").addEventListener("click", () => this.open());
    document.getElementById("btn-run-export").addEventListener("click", () => this.runExport());

    const pickBtn = document.getElementById("btn-pick-export-dir");
    if (pickBtn) {
      pickBtn.addEventListener("click", () => this.pickOutputDir());
    }
    const dirInput = document.getElementById("export-output-dir");
    if (dirInput) {
      dirInput.addEventListener("change", () => this.saveOutputDir(dirInput.value));
      dirInput.addEventListener("blur", () => this.saveOutputDir(dirInput.value));
    }
  }

  loadSavedOutputDir() {
    try {
      return window.localStorage.getItem(STORAGE_KEY_OUTPUT_ROOT) || "";
    } catch {
      return "";
    }
  }

  saveOutputDir(value) {
    const cleaned = String(value || "").trim();
    try {
      if (cleaned) {
        window.localStorage.setItem(STORAGE_KEY_OUTPUT_ROOT, cleaned);
      } else {
        window.localStorage.removeItem(STORAGE_KEY_OUTPUT_ROOT);
      }
    } catch {
      // 忽略本地存储异常
    }
  }

  async pickOutputDir() {
    const btn = document.getElementById("btn-pick-export-dir");
    const input = document.getElementById("export-output-dir");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "等待选择...";
    }
    try {
      const res = await apiFetch("/api/export/pick-dir", { method: "POST" });
      if (res.unsupported) {
        toast("当前环境不支持系统弹窗选目录，请直接粘贴目标文件夹路径", "warn", 4500);
        return;
      }
      if (res.cancelled || !res.path) {
        return;
      }
      if (input) {
        input.value = res.path;
        this.saveOutputDir(res.path);
      }
      toast("已选定导出目标文件夹", "info", 2400);
    } catch (err) {
      toast(`打开目录选择器失败：${err.message}`, "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "浏览选择…";
      }
    }
  }

  async copyPath(path) {
    if (!path) return;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(path);
      } else {
        const ta = document.createElement("textarea");
        ta.value = path;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      }
      toast("导出路径已复制到剪贴板", "info", 2200);
    } catch (err) {
      toast(`复制失败：${err.message}`, "warn");
    }
  }

  async openExportDir(path) {
    if (!path) return;
    try {
      await apiFetch("/api/export/open-dir", {
        method: "POST",
        body: { path },
      });
      toast("已在资源管理器中打开导出文件夹", "info", 2200);
    } catch (err) {
      toast(`打开文件夹失败：${err.message}`, "error");
    }
  }

  renderHistoryCard(check) {
    const resEl = document.getElementById("export-result");
    if (!resEl) return;
    const files = Array.isArray(check.exports) ? check.exports.slice(0, 5) : [];
    const defaultDir = check.exports_dir || "";
    if (!files.length) {
      resEl.classList.add("hidden");
      resEl.innerHTML = "";
      return;
    }
    const itemsHtml = files
      .map((e) => `<li>${escapeHtml(e.name)} <span style="color:var(--ink-muted)">(${escapeHtml(formatBytes(e.size_bytes ?? 0))})</span></li>`)
      .join("");
    resEl.innerHTML = `
      <div class="export-summary-card">
        <div class="export-summary-title" style="color:var(--ink-dim)">
          <span>历史导出记录（最近 ${files.length} 个文件）</span>
        </div>
        ${defaultDir ? `
          <div class="export-path-bar">
            <div class="export-path-text">${escapeHtml(defaultDir)}</div>
            <div class="export-path-actions">
              <button type="button" class="btn btn-xs btn-ghost" data-export-action="copy" data-path="${escapeHtml(defaultDir)}">复制路径</button>
              <button type="button" class="btn btn-xs btn-primary" data-export-action="open" data-path="${escapeHtml(defaultDir)}">打开导出文件夹</button>
            </div>
          </div>
        ` : ""}
        <ul class="export-history-list">${itemsHtml}</ul>
      </div>
    `;
    this.bindResultActions(resEl);
    resEl.classList.remove("hidden");
  }

  summarizeLinkMode(res) {
    if (res.link_mode_summary) return String(res.link_mode_summary);
    const paper = res.paper;
    if (!paper) return "";
    let hardlink = 0;
    let copy = 0;
    let rotated = 0;
    let missing = 0;
    const addStats = (ls) => {
      if (!ls) return;
      hardlink += Number(ls.hardlink || 0);
      copy += Number(ls.copy || 0);
      rotated += Number(ls.rotated || 0);
      missing += Number(ls.missing || 0);
    };
    if (paper.link_stats) {
      addStats(paper.link_stats);
    } else if (Array.isArray(paper.persons)) {
      paper.persons.forEach((p) => addStats(p.link_stats));
    }
    const parts = [];
    if (hardlink > 0 && copy === 0) parts.push(`全部同盘硬链接 ${hardlink} 张（零额外占盘）`);
    else if (hardlink > 0) parts.push(`硬链接 ${hardlink} 张`);
    if (copy > 0) parts.push(`含跨盘复制 ${copy} 张`);
    if (rotated > 0) parts.push(`转正重写 ${rotated} 张`);
    if (missing > 0) parts.push(`原图缺失 ${missing} 张`);
    return parts.length ? parts.join(" · ") : "未导出图片文件";
  }

  buildPersonRows(res) {
    const map = new Map();
    const ensure = (key, name) => {
      if (!map.has(key)) {
        map.set(key, {
          name: name || key,
          paperMats: null,
          paperPages: null,
          paperExcluded: null,
          linkInfo: "-",
          pdfCount: null,
          pdfPages: null,
          pdfBytes: null,
        });
      }
      return map.get(key);
    };

    const applyPaper = (p) => {
      const row = ensure(p.person_id || p.folder_name || "unknown", p.folder_name || p.person_id);
      row.paperMats = Number(p.formal_material_count ?? 0);
      row.paperPages = Number(p.formal_page_count ?? 0);
      row.paperExcluded = Number(p.excluded_page_count ?? 0);
      const ls = p.link_stats || {};
      const parts = [];
      if (ls.hardlink) parts.push(`硬链${ls.hardlink}`);
      if (ls.copy) parts.push(`复制${ls.copy}`);
      if (ls.rotated) parts.push(`转正${ls.rotated}`);
      if (ls.missing) parts.push(`缺${ls.missing}`);
      row.linkInfo = parts.length ? parts.join("/") : "-";
    };

    const applyPdf = (p) => {
      const row = ensure(p.person_id || p.folder_name || "unknown", p.folder_name || p.person_id);
      row.pdfCount = Number(p.pdf_count ?? 0);
      row.pdfPages = Number(p.page_count ?? 0);
      row.pdfBytes = Number(p.total_bytes ?? 0);
    };

    if (res.paper) {
      if (Array.isArray(res.paper.persons)) res.paper.persons.forEach(applyPaper);
      else if (res.paper.person_id || res.paper.folder_name) applyPaper(res.paper);
    }
    if (res.pdf) {
      if (Array.isArray(res.pdf.persons)) res.pdf.persons.forEach(applyPdf);
      else if (res.pdf.person_id || res.pdf.folder_name) applyPdf(res.pdf);
    }
    return Array.from(map.values());
  }

  renderExportSuccess(res) {
    const resEl = document.getElementById("export-result");
    if (!resEl) return;

    const finalDir = res.export_root_dir || res.exports_dir || (res.paper && (res.paper.output_root || res.paper.output_dir)) || (res.pdf && (res.pdf.output_root || res.pdf.output_dir)) || "";
    const batchLabel = res.batch_name || res.batch_id || "";
    const forced = Boolean(res.forced);

    const paper = res.paper;
    const pdf = res.pdf;
    const paperPersonCount = paper ? Number(paper.person_count ?? 1) : 0;
    const paperMatCount = paper ? Number(paper.formal_material_count ?? 0) : 0;
    const paperPageCount = paper ? Number(paper.formal_page_count ?? 0) : 0;
    const paperExclCount = paper ? Number(paper.excluded_page_count ?? 0) : 0;
    const linkSummary = this.summarizeLinkMode(res);

    const pdfCount = pdf ? Number(pdf.pdf_count ?? 0) : 0;
    const pdfPages = pdf ? Number(pdf.page_count ?? 0) : 0;
    const pdfBytes = pdf ? Number(pdf.total_bytes ?? 0) : 0;

    const paperBox = paper
      ? `
        <div class="export-track-box">
          <div class="export-track-head">
            <span>轨道 A · 纸质整档包</span>
            <span class="export-track-tag paper">四表 + 分层图</span>
          </div>
          <div class="export-metrics">
            <div class="export-metric">
              <div class="export-metric-val">${paperPersonCount}</div>
              <div class="export-metric-label">人员数</div>
            </div>
            <div class="export-metric">
              <div class="export-metric-val">${paperMatCount}</div>
              <div class="export-metric-label">正式份数</div>
            </div>
            <div class="export-metric">
              <div class="export-metric-val">${paperPageCount}</div>
              <div class="export-metric-label">归档页数</div>
            </div>
          </div>
          <div class="export-link-note">
            ${escapeHtml(linkSummary)}${paperExclCount > 0 ? ` · 剔除清单 ${paperExclCount} 页` : ""}
          </div>
        </div>
      `
      : `
        <div class="export-track-box" style="opacity:0.65">
          <div class="export-track-head">
            <span>轨道 A · 纸质整档包</span>
            <span class="export-track-tag">未勾选</span>
          </div>
          <div class="export-link-note">本次未执行纸质包导出</div>
        </div>
      `;

    const pdfBox = pdf
      ? `
        <div class="export-track-box">
          <div class="export-track-head">
            <span>轨道 B · 电子 PDF</span>
            <span class="export-track-tag">img2pdf 无损</span>
          </div>
          <div class="export-metrics">
            <div class="export-metric">
              <div class="export-metric-val">${pdfCount}</div>
              <div class="export-metric-label">PDF 份数</div>
            </div>
            <div class="export-metric">
              <div class="export-metric-val">${pdfPages}</div>
              <div class="export-metric-label">总页数</div>
            </div>
            <div class="export-metric">
              <div class="export-metric-val" style="font-size:13px">${escapeHtml(formatBytes(pdfBytes))}</div>
              <div class="export-metric-label">总体积</div>
            </div>
          </div>
          <div class="export-link-note">
            ${pdf.manifest_csv ? "已生成总台账 archive_manifest.csv" : "已封装为无损多页 PDF"}
          </div>
        </div>
      `
      : `
        <div class="export-track-box" style="opacity:0.65">
          <div class="export-track-head">
            <span>轨道 B · 电子 PDF</span>
            <span class="export-track-tag">未勾选</span>
          </div>
          <div class="export-link-note">本次未执行电子 PDF 导出</div>
        </div>
      `;

    const rows = this.buildPersonRows(res);
    const detailsHtml = rows.length
      ? `
        <details class="export-person-details">
          <summary>
            <span>查看各人员导出明细（共 ${rows.length} 人）</span>
            <span style="font-size:11px;color:var(--ink-muted)">展开/收起 ▾</span>
          </summary>
          <div class="export-person-list">
            <table class="export-person-table">
              <thead>
                <tr>
                  <th>人员目录</th>
                  ${paper ? `<th class="num">正式份</th><th class="num">页数</th><th class="num">剔除页</th><th>图片方式</th>` : ""}
                  ${pdf ? `<th class="num">PDF份</th><th class="num">PDF页</th><th class="num">体积</th>` : ""}
                </tr>
              </thead>
              <tbody>
                ${rows.map((r) => `
                  <tr>
                    <td>${escapeHtml(r.name)}</td>
                    ${paper ? `
                      <td class="num">${r.paperMats ?? "-"}</td>
                      <td class="num">${r.paperPages ?? "-"}</td>
                      <td class="num">${r.paperExcluded ?? "-"}</td>
                      <td>${escapeHtml(r.linkInfo)}</td>
                    ` : ""}
                    ${pdf ? `
                      <td class="num">${r.pdfCount ?? "-"}</td>
                      <td class="num">${r.pdfPages ?? "-"}</td>
                      <td class="num">${r.pdfBytes !== null ? escapeHtml(formatBytes(r.pdfBytes)) : "-"}</td>
                    ` : ""}
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </div>
        </details>
      `
      : "";

    resEl.innerHTML = `
      <div class="export-summary-card">
        <div class="export-summary-title">
          <span>导出已完成 ✓${batchLabel ? ` · ${escapeHtml(batchLabel)}` : ""}</span>
          <span class="export-summary-badge ${forced ? "warn" : ""}">${forced ? "已强制放行（含未确认异人）" : "校验通过"}</span>
        </div>
        ${finalDir ? `
          <div class="export-path-bar">
            <div class="export-path-text">${escapeHtml(finalDir)}</div>
            <div class="export-path-actions">
              <button type="button" class="btn btn-xs btn-ghost" data-export-action="copy" data-path="${escapeHtml(finalDir)}">复制路径</button>
              <button type="button" class="btn btn-xs btn-primary" data-export-action="open" data-path="${escapeHtml(finalDir)}">打开导出文件夹</button>
            </div>
          </div>
        ` : ""}
        <div class="export-kpi-row">
          ${paperBox}
          ${pdfBox}
        </div>
        ${detailsHtml}
      </div>
    `;
    this.bindResultActions(resEl);
    resEl.classList.remove("hidden");
  }

  bindResultActions(container) {
    container.querySelectorAll("[data-export-action]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const action = btn.dataset.exportAction;
        const path = btn.dataset.path || "";
        if (action === "copy") this.copyPath(path);
        else if (action === "open") this.openExportDir(path);
      });
    });
  }

  async open() {
    if (!this.app.currentBatchId) {
      toast("请先选择一个批次再执行导出", "warn");
      return;
    }
    const warnEl = document.getElementById("export-foreign-warning");
    const resEl = document.getElementById("export-result");
    const dirInput = document.getElementById("export-output-dir");
    warnEl.classList.add("hidden");
    resEl.classList.add("hidden");
    resEl.innerHTML = "";
    document.getElementById("export-allow-unconfirmed").checked = false;
    if (dirInput) {
      dirInput.value = this.loadSavedOutputDir();
    }

    try {
      const check = await apiFetch(`/api/batches/${encodeURIComponent(this.app.currentBatchId)}/exports`);
      if (check.unconfirmed_foreign_count > 0) {
        warnEl.textContent = `⚠ 安全门禁提示：当前批次存在 ${check.unconfirmed_foreign_count} 处未人工确认的异人串页/整卷错名警告！默认阻断导出，请先在「主复核工作台」置顶核实，或显式勾选下方“强制放行”。`;
        warnEl.classList.remove("hidden");
      }
      if (check.exports && check.exports.length) {
        this.renderHistoryCard(check);
      }
    } catch {
      // 忽略预检异常
    }
    document.getElementById("modal-export").classList.remove("hidden");
  }

  async runExport() {
    const batchId = this.app.currentBatchId;
    const trackPaper = document.getElementById("export-track-paper").checked;
    const trackPdf = document.getElementById("export-track-pdf").checked;
    const scope = document.getElementById("export-scope").value;
    const allowUnconfirmed = document.getElementById("export-allow-unconfirmed").checked;
    const dirInput = document.getElementById("export-output-dir");
    const outputRoot = dirInput ? dirInput.value.trim() : "";

    if (!trackPaper && !trackPdf) {
      toast("请至少勾选一条导出轨道（纸质包或电子 PDF）", "warn");
      return;
    }
    const personId = scope === "person" ? this.app.views.review.currentPersonId : null;
    if (scope === "person" && !personId) {
      toast("请先在「主复核工作台」选中一名人员", "warn");
      return;
    }

    this.saveOutputDir(outputRoot);

    const payload = {
      paper: trackPaper,
      pdf: trackPdf,
      person_id: personId,
      allow_unconfirmed_foreign: allowUnconfirmed,
    };
    if (outputRoot) {
      payload.output_root = outputRoot;
    }

    const btn = document.getElementById("btn-run-export");
    btn.disabled = true;
    btn.textContent = "正在导出...";
    try {
      const res = await apiFetch(`/api/batches/${encodeURIComponent(batchId)}/export`, {
        method: "POST",
        body: payload,
      });
      this.renderExportSuccess(res);
      toast("双轨导出已完成 ✓", "info", 5000);
    } catch (err) {
      if (err.status === 409) {
        const warnEl = document.getElementById("export-foreign-warning");
        warnEl.textContent = `⛔ 导出已被安全门禁阻断：${err.message}`;
        warnEl.classList.remove("hidden");
        toast("存在未确认异人串页，导出已阻断", "error", 5000);
      } else {
        toast(`导出失败：${err.message}`, "error");
      }
    } finally {
      btn.disabled = false;
      btn.textContent = "开始导出";
    }
  }
}
