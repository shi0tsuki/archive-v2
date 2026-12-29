import { toast } from "./api.js";
import { BatchesView } from "./batches.js";
import { ReviewView } from "./review.js";
import { ClustersView } from "./clusters.js";
import { RulesView } from "./rules.js";
import { ExportModal } from "./export.js";

class ArchiveApp {
  constructor() {
    this.currentBatchId = null;
    this.currentView = "batches";
    this.views = {};
    this.init();
  }

  init() {
    this.views.batches = new BatchesView(this);
    this.views.review = new ReviewView(this);
    this.views.clusters = new ClustersView(this);
    this.views.rules = new RulesView(this);
    this.exportModal = new ExportModal(this);

    document.querySelectorAll(".nav-tab").forEach((tab) => {
      tab.addEventListener("click", () => this.switchView(tab.dataset.view));
    });

    document.getElementById("global-batch-select").addEventListener("change", (e) => {
      this.selectBatch(e.target.value || null);
    });

    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const el = document.getElementById(btn.dataset.close);
        if (el) el.classList.add("hidden");
      });
    });

    document.addEventListener("click", () => {
      const ctx = document.getElementById("context-menu");
      if (ctx) ctx.classList.add("hidden");
    });

    document.addEventListener("keydown", (e) => this.handleShortcut(e));

    this.views.batches.loadBatches();
    this.views.rules.loadRules();
  }

  switchView(viewName) {
    this.currentView = viewName;
    document.querySelectorAll(".nav-tab").forEach((t) => {
      const act = t.dataset.view === viewName;
      t.classList.toggle("active", act);
      t.setAttribute("aria-selected", String(act));
    });
    document.querySelectorAll(".view").forEach((v) => {
      v.classList.toggle("active", v.id === `view-${viewName}`);
    });
    if (viewName === "review") {
      this.views.review.ensureRulesSubcatsLoaded();
      this.views.review.loadPersons();
    }
    if (viewName === "clusters") this.views.clusters.loadClusters();
    if (viewName === "rules") this.views.rules.loadRules();
  }

  syncBatchSelector(batches, preferId = null) {
    const sel = document.getElementById("global-batch-select");
    if (!batches.length) {
      sel.innerHTML = `<option value="">暂无批次</option>`;
      this.selectBatch(null);
      return;
    }
    sel.innerHTML = batches
      .map((b) => `<option value="${b.batch_id}">${b.name || b.batch_id}</option>`)
      .join("");
    const target = preferId && batches.some((b) => b.batch_id === preferId)
      ? preferId
      : (this.currentBatchId && batches.some((b) => b.batch_id === this.currentBatchId)
          ? this.currentBatchId
          : batches[0].batch_id);
    sel.value = target;
    this.selectBatch(target);
  }

  selectBatch(batchId) {
    this.currentBatchId = batchId;
    const sel = document.getElementById("global-batch-select");
    if (sel && sel.value !== (batchId || "")) sel.value = batchId || "";
    this.views.batches.onBatchSelected(batchId);
    if (this.currentView === "review") this.views.review.loadPersons();
    if (this.currentView === "clusters") this.views.clusters.loadClusters();
  }

  handleShortcut(e) {
    if (["INPUT", "TEXTAREA", "SELECT"].includes((e.target && e.target.tagName) || "")) {
      return;
    }
    if (e.key === "Escape") {
      document.querySelectorAll(".modal-backdrop").forEach((m) => m.classList.add("hidden"));
      document.getElementById("context-menu").classList.add("hidden");
      if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
      return;
    }
    if (this.currentView === "review") {
      if (e.key === "ArrowLeft") this.views.review.stepPage(-1);
      else if (e.key === "ArrowRight") this.views.review.stepPage(1);
      else if (e.key === "0") this.views.review.fitViewer();
      else if (e.key.toLowerCase() === "f") this.views.review.toggleFullscreen();
      else if (e.key.toLowerCase() === "r") this.views.review.rotateCurrent(90);
    }
  }
}

window.addEventListener("DOMContentLoaded", () => {
  try {
    window.archiveApp = new ArchiveApp();
  } catch (err) {
    toast(`界面初始化异常：${err.message}`, "error", 6000);
  }
});
