import { apiFetch, toast, escapeHtml, CAT_NAMES, CAT_COLORS, pageImageUrl } from "./api.js";

export class ClustersView {
  constructor(app) {
    this.app = app;
    this.clusters = [];
    this.bindEvents();
  }

  bindEvents() {
    document.getElementById("btn-refresh-clusters").addEventListener("click", () => this.loadClusters());
  }

  async loadClusters() {
    const batchId = this.app.currentBatchId;
    const grid = document.getElementById("clusters-grid");
    if (!batchId) {
      grid.innerHTML = `<div class="empty-state">请先选择批次。</div>`;
      return;
    }
    const threshold = Number(document.getElementById("cluster-threshold").value) || 0.86;
    grid.innerHTML = `<div class="empty-state">正在按 Embedding 相似度聚合待复核材料...</div>`;
    try {
      const data = await apiFetch(`/api/batches/${encodeURIComponent(batchId)}/similar-clusters?threshold=${threshold}`);
      this.clusters = data.clusters || [];
      const badge = document.getElementById("nav-badge-clusters");
      if (badge) {
        badge.textContent = String(this.clusters.length);
        badge.classList.toggle("hidden", !this.clusters.length);
      }
      this.render();
    } catch (err) {
      grid.innerHTML = `<div class="empty-state">加载相似簇失败：${escapeHtml(err.message)}</div>`;
      toast(`加载相似簇失败：${err.message}`, "error");
    }
  }

  render() {
    const grid = document.getElementById("clusters-grid");
    if (!this.clusters.length) {
      grid.innerHTML = `<div class="empty-state">当前批次暂无待复核相似异常簇（可能已全部复核确认或尚未生成 Embedding）。</div>`;
      return;
    }
    const catOptions = Object.entries(CAT_NAMES)
      .map(([no, name]) => `<option value="${no}">第${no}类 ${escapeHtml(name)}</option>`)
      .join("");

    grid.innerHTML = this.clusters.map((c) => {
      const rep = c.representative || {};
      const imgUrl = rep.page_id
        ? pageImageUrl(this.app.currentBatchId, rep.page_id, "thumb")
        : "";
      const suggestedCat = c.suggested_category_no || rep.category_no || 10;
      const members = c.members || [];
      const memberHtml = members.slice(0, 12).map((m) =>
        `<div>• ${escapeHtml(m.person_name || "")} / ${escapeHtml(m.standard_title || "未命名")} ${m.manual_lock ? "<span class='pill pill-yellow'>已锁将跳过</span>" : ""}</div>`
      ).join("") + (members.length > 12 ? `<div>… 共 ${members.length} 份</div>` : "");
      const color = CAT_COLORS[suggestedCat] || "#e9b93b";

      return `
        <div class="cluster-card" data-cid="${escapeHtml(c.cluster_id)}">
          <div class="cluster-top">
            ${imgUrl
              ? `<img class="cluster-thumb" src="${imgUrl}" alt="代表样图" data-full-page="${escapeHtml(rep.page_id)}" />`
              : `<div class="cluster-thumb" style="display:flex;align-items:center;justify-content:center;color:var(--ink-muted)">无缩略图</div>`
            }
            <div class="cluster-meta">
              <div class="cluster-title">
                <span class="pill" style="background:${color};color:#0b1612">簇 #${escapeHtml(c.cluster_id)} · ${c.size || members.length} 份</span>
                ${escapeHtml(c.label || rep.standard_title || "相似待复核材料")}
              </div>
              <div class="hint">平均相似度：${((c.avg_similarity || 0) * 100).toFixed(1)}% · 可跳过人工锁定 ${c.locked_count || 0} 份</div>
              <div class="cluster-members">${memberHtml}</div>
            </div>
          </div>
          <div class="cluster-apply-bar">
            <select class="cluster-cat-select">
              ${catOptions}
            </select>
            <input type="text" class="cluster-sub-input" placeholder="二级子目如 4-1 / 9-2 / 3-1 (可选)" value="${escapeHtml(c.suggested_sub_category || "")}" />
            <button class="btn btn-sm btn-primary btn-cluster-apply">一键归类整簇</button>
            <button class="btn btn-sm btn-danger btn-cluster-exclude">整簇剔除</button>
          </div>
        </div>
      `;
    }).join("");

    grid.querySelectorAll(".cluster-card").forEach((card, idx) => {
      const c = this.clusters[idx];
      const sel = card.querySelector(".cluster-cat-select");
      sel.value = String(c.suggested_category_no || (c.representative && c.representative.category_no) || 10);

      card.querySelector(".btn-cluster-apply").addEventListener("click", () => {
        const sub = card.querySelector(".cluster-sub-input").value.trim() || null;
        this.applyCluster(c, {
          action: "classify",
          category_no: parseInt(sel.value, 10),
          sub_category: sub,
          material_ids: (c.members || []).map((m) => m.material_id),
        });
      });

      card.querySelector(".btn-cluster-exclude").addEventListener("click", () => {
        this.applyCluster(c, {
          action: "exclude",
          exclude_reason: `相似簇批确认剔除（簇 #${c.cluster_id}）`,
          material_ids: (c.members || []).map((m) => m.material_id),
        });
      });

      const thumb = card.querySelector(".cluster-thumb[data-full-page]");
      if (thumb) {
        thumb.addEventListener("click", () => {
          const pid = thumb.dataset.fullPage;
          window.open(pageImageUrl(this.app.currentBatchId, pid, "full"), "_blank");
        });
      }
    });
  }

  async applyCluster(cluster, payload) {
    const batchId = this.app.currentBatchId;
    try {
      const res = await apiFetch(
        `/api/batches/${encodeURIComponent(batchId)}/similar-clusters/${encodeURIComponent(cluster.cluster_id)}/apply`,
        { method: "POST", body: payload }
      );
      toast(`已批量应用：更新 ${res.updated_count ?? 0} 份，跳过锁定 ${res.skipped_locked ?? 0} 份`, "info");
      await this.loadClusters();
    } catch (err) {
      toast(`批量应用失败：${err.message}`, "error");
    }
  }
}
