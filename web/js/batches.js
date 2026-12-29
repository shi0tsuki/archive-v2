import { apiFetch, toast, escapeHtml } from "./api.js";

const STAGES_ORDER = ["import", "ocr", "embed", "rerank", "llm", "numbering", "review"];
const STAGE_LABELS = {
  import: "导入质检",
  ocr: "GPU OCR 识字",
  embed: "向量聚份",
  rerank: "重排精聚",
  llm: "LLM 精判",
  numbering: "规则编号",
  review: "人工复核",
  pending: "待启动",
  idle: "待启动",
};
const STATUS_LABELS = {
  pending: "待启动",
  queued: "排队中",
  running: "运行中",
  paused: "已暂停",
  failed: "失败",
  review: "待复核",
  ready_for_review: "待复核",
  exported: "已导出",
  completed: "已完成",
};
const MAX_POINTS = 60;
const MAX_LOG_LINES = 500;

export class BatchesView {
  constructor(app) {
    this.app = app;
    this.batches = [];
    this.eventSource = null;
    this.sseBatchId = null;
    this.sseReconnectTimer = null;
    this.memHistory = [];
    this.tempHistory = [];

    this.lastLogSeq = 0;
    this.lastStageKey = null;
    this.lastStatus = null;
    this.lastPlainLog = "";
    this.completedBannerShownFor = new Set();

    this.bindEvents();
  }

  bindEvents() {
    document.getElementById("form-create-batch").addEventListener("submit", (e) => {
      e.preventDefault();
      this.createBatch();
    });
    document.getElementById("btn-refresh-batches").addEventListener("click", () => this.loadBatches());
    document.getElementById("btn-batch-start").addEventListener("click", () => this.controlBatch("start"));
    document.getElementById("btn-batch-pause").addEventListener("click", () => this.controlBatch("pause"));
    document.getElementById("btn-batch-resume").addEventListener("click", () => this.controlBatch("resume"));
    document.getElementById("btn-clear-logs").addEventListener("click", () => {
      document.getElementById("batch-log-console").innerHTML = "";
    });
    const goReviewBtn = document.getElementById("btn-go-review");
    if (goReviewBtn) {
      goReviewBtn.addEventListener("click", () => this.app.switchView("review"));
    }
  }

  async loadBatches(selectId = null, opts = {}) {
    try {
      const data = await apiFetch("/api/batches");
      this.batches = Array.isArray(data) ? data : (data.batches || []);
      this.renderBatchList();
      if (opts.skipReselect) {
        this.refreshBatchSelectorLabels();
      } else {
        this.app.syncBatchSelector(this.batches, selectId);
      }
    } catch (err) {
      toast(`加载批次列表失败：${err.message}`, "error");
    }
  }

  refreshBatchSelectorLabels() {
    const sel = document.getElementById("global-batch-select");
    if (!sel || !this.batches.length) return;
    const cur = this.app.currentBatchId || sel.value;
    sel.innerHTML = this.batches
      .map((b) => `<option value="${escapeHtml(b.batch_id)}">${escapeHtml(b.name || b.batch_id)}</option>`)
      .join("");
    if (cur && this.batches.some((b) => b.batch_id === cur)) {
      sel.value = cur;
    }
  }

  normalizePathForCompare(p) {
    return String(p || "")
      .trim()
      .replace(/\\/g, "/")
      .replace(/\/+$/, "")
      .toLowerCase();
  }

  async createBatch() {
    const name = document.getElementById("batch-name").value.trim();
    const inputRoot = document.getElementById("batch-input-root").value.trim();
    const mode = document.getElementById("batch-mode").value;
    const chunkSize = parseInt(document.getElementById("batch-chunk-size").value, 10) || 200;
    if (!name || !inputRoot) {
      toast("请填写批次名称和原始档案根目录", "warn");
      return;
    }

    const normInput = this.normalizePathForCompare(inputRoot);
    const duplicate = this.batches.find(
      (b) => String(b.name || "").trim() === name && this.normalizePathForCompare(b.input_root) === normInput
    );
    let reuseIfExists = false;
    if (duplicate) {
      reuseIfExists = window.confirm(
        `已存在同名同目录批次「${name}」（ID: ${duplicate.batch_id}）。\n\n点击「确定」直接打开复用，点击「取消」仍另建新批次。`
      );
      if (reuseIfExists) {
        document.getElementById("batch-name").value = "";
        this.app.selectBatch(duplicate.batch_id);
        toast(`已直接打开复用批次「${name}」`, "info");
        return;
      }
    }

    try {
      const created = await apiFetch("/api/batches", {
        method: "POST",
        body: { name, input_root: inputRoot, mode, chunk_size: chunkSize, reuse_if_exists: reuseIfExists },
      });
      toast(`批次「${created.name || name}」${created.reused ? "已复用" : "创建成功"}`, "info");
      document.getElementById("batch-name").value = "";
      await this.loadBatches(created.batch_id);
      this.appendLogLine({
        stage: "import",
        level: "info",
        volume: "",
        file_name: "",
        message: `批次${created.reused ? "已复用" : "创建成功"}：${created.batch_id} -> ${inputRoot}（${mode === "incremental" ? "小批增量" : "大批量挂机"}）`,
      });
    } catch (err) {
      toast(`创建批次失败：${err.message}`, "error");
    }
  }

  async deleteBatch(batchId, batchName) {
    const label = batchName || batchId;
    const confirmed = window.confirm(
      `确定删除批次「${label}」吗？\n\n仅删除本批次工作区记录，绝不会改动您的原始档案文件夹！`
    );
    if (!confirmed) return;

    try {
      await apiFetch(`/api/batches/${encodeURIComponent(batchId)}`, { method: "DELETE" });
      toast(`已删除批次「${label}」工作区记录`, "info");
      this.completedBannerShownFor.delete(batchId);
      if (this.app.currentBatchId === batchId) {
        this.disconnectSSE();
        this.app.currentBatchId = null;
      }
      await this.loadBatches(null);
    } catch (err) {
      if (err.status === 409) {
        toast(`无法删除：批次正在运行中，请先点击「暂停」后再删除`, "warn", 4500);
      } else {
        toast(`删除批次失败：${err.message}`, "error");
      }
    }
  }

  async controlBatch(action) {
    const batchId = this.app.currentBatchId;
    if (!batchId) {
      toast("请先选择或创建一个批次", "warn");
      return;
    }
    try {
      const res = await apiFetch(`/api/batches/${encodeURIComponent(batchId)}/${action}`, { method: "POST" });
      toast(res.message || `已发送指令：${action}`, "info");
      this.appendLogLine({
        stage: action,
        level: "info",
        message: `已发送指令：${action} -> ${res.status || "ok"}`,
      });
      if (action === "start" || action === "resume") {
        this.completedBannerShownFor.delete(batchId);
        this.hideCompleteBanner();
      }
      await this.loadBatches(batchId, { skipReselect: true });
      if (action === "start" || action === "resume") {
        this.connectSSE(batchId);
      }
    } catch (err) {
      toast(`操作失败（${action}）：${err.message}`, "error");
    }
  }

  renderBatchList() {
    const listEl = document.getElementById("batch-list");
    const countHint = document.getElementById("batches-count-hint");
    countHint.textContent = `${this.batches.length} 个批次`;
    if (!this.batches.length) {
      listEl.innerHTML = `<div class="empty-state">暂无批次，请先在上方导入原始档案目录。</div>`;
      return;
    }
    listEl.innerHTML = this.batches.map((b) => {
      const active = b.batch_id === this.app.currentBatchId ? "active" : "";
      const st = b.status || "pending";
      const stLabel = STATUS_LABELS[st] || st;
      const stats = b.stats || {};
      const stageRaw = b.stage_key || b.current_stage || "-";
      const stageLabel = b.stage_label_cn || STAGE_LABELS[stageRaw] || stageRaw;
      return `
        <div class="batch-item ${active}" data-batch-id="${escapeHtml(b.batch_id)}">
          <div class="batch-item-top">
            <span class="batch-item-name" title="${escapeHtml(b.name || b.batch_id)}">${escapeHtml(b.name || b.batch_id)}</span>
            <div class="batch-item-top-right">
              <span class="status-chip ${escapeHtml(st)}">${escapeHtml(stLabel)}</span>
              <button type="button" class="btn-delete-batch" data-delete-batch-id="${escapeHtml(b.batch_id)}" data-delete-batch-name="${escapeHtml(b.name || b.batch_id)}" title="删除本批次工作区记录（绝不改动原始档案文件夹）">删除</button>
            </div>
          </div>
          <div class="batch-item-meta">
            <span>模式: ${b.mode === "incremental" ? "小批增量" : "大批量挂机"}</span>
            <span>人数: ${stats.person_count ?? b.person_count ?? 0}</span>
            <span>页数: ${stats.page_count ?? b.page_count ?? 0}</span>
            <span>阶段: ${escapeHtml(stageLabel)}</span>
          </div>
          <div class="batch-item-meta" style="margin-top:3px;color:var(--ink-muted)">
            <span class="ellipsis">${escapeHtml(b.input_root || "")}</span>
          </div>
        </div>
      `;
    }).join("");

    listEl.querySelectorAll(".batch-item").forEach((el) => {
      el.addEventListener("click", () => {
        this.app.selectBatch(el.dataset.batchId);
      });
    });

    listEl.querySelectorAll(".btn-delete-batch").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        this.deleteBatch(btn.dataset.deleteBatchId, btn.dataset.deleteBatchName);
      });
    });
  }

  onBatchSelected(batchId) {
    const switching = batchId !== this.sseBatchId;
    this.renderBatchList();
    if (switching) {
      this.memHistory = [];
      this.tempHistory = [];
      this.lastLogSeq = 0;
      this.lastStageKey = null;
      this.lastStatus = null;
      this.lastPlainLog = "";
      this.drawGpuChart("svg-gpu-mem", this.memHistory, "#4ce092", 8192);
      this.drawGpuChart("svg-gpu-temp", this.tempHistory, "#ffad52", 90);
      const logBox = document.getElementById("batch-log-console");
      if (logBox) logBox.innerHTML = "";
      this.hideCompleteBanner();
      this.updateCurrentItem(null, false);
    }
    if (!batchId) {
      this.disconnectSSE();
      return;
    }
    const batch = this.batches.find((b) => b.batch_id === batchId);
    if (batch) {
      this.updateSnapshot({
        status: batch.status,
        current_stage: batch.current_stage,
        stage_key: batch.stage_key,
        stage_label_cn: batch.stage_label_cn,
        stage_detail: batch.stage_detail,
        progress_pct: batch.progress_pct,
        completed: batch.completed,
        stats: batch.stats || batch,
      });
    }
    this.connectSSE(batchId);
  }

  disconnectSSE() {
    if (this.sseReconnectTimer) {
      clearTimeout(this.sseReconnectTimer);
      this.sseReconnectTimer = null;
    }
    if (this.eventSource) {
      this.eventSource.close();
      this.eventSource = null;
    }
    this.sseBatchId = null;
    const dot = document.getElementById("sse-dot");
    if (dot) dot.className = "dot offline";
  }

  connectSSE(batchId) {
    if (this.sseReconnectTimer) {
      clearTimeout(this.sseReconnectTimer);
      this.sseReconnectTimer = null;
    }
    if (this.eventSource) {
      this.eventSource.close();
      this.eventSource = null;
    }
    this.sseBatchId = batchId;
    const dot = document.getElementById("sse-dot");
    try {
      const url = `/api/batches/${encodeURIComponent(batchId)}/events?since_seq=${encodeURIComponent(this.lastLogSeq)}`;
      const es = new EventSource(url);
      this.eventSource = es;
      es.onopen = () => {
        if (dot) dot.className = "dot online";
      };
      es.onmessage = (evt) => {
        if (!evt.data) return;
        try {
          const payload = JSON.parse(evt.data);
          this.handleEvent(payload, batchId);
        } catch {
          // 忽略非 JSON 心跳
        }
      };
      es.onerror = () => {
        if (dot) dot.className = "dot offline";
        // 关闭并携带最新 lastLogSeq 重连，彻底避免原生重连复用旧 since_seq
        if (this.eventSource === es && this.sseBatchId === batchId) {
          es.close();
          this.eventSource = null;
          this.sseReconnectTimer = setTimeout(() => {
            if (this.app.currentBatchId === batchId) {
              this.connectSSE(batchId);
            }
          }, 2500);
        }
      };
    } catch {
      if (dot) dot.className = "dot offline";
    }
  }

  handleEvent(payload, batchId = null) {
    const activeId = batchId || this.app.currentBatchId;
    const dot = document.getElementById("sse-dot");
    const status = payload.status || "";
    if (status === "running" && dot) dot.className = "dot running";
    else if (dot) dot.className = "dot online";

    const stageKey = this.resolveStageKey(payload.stage_key, payload.current_stage, status);
    const stageLabel = payload.stage_label_cn || STAGE_LABELS[stageKey] || stageKey;
    const isCompleted = Boolean(
      payload.completed || status === "review" || status === "ready_for_review" || status === "exported"
    );

    // 阶段切换 Toast（仅在运行推进或从运行转为完成时弹出）
    if (this.lastStageKey && stageKey && stageKey !== this.lastStageKey) {
      const prevLabel = STAGE_LABELS[this.lastStageKey] || this.lastStageKey;
      if (status === "running" || (this.lastStatus === "running" && isCompleted)) {
        toast(`阶段切换：${prevLabel} → ${stageLabel}`, "info", 3800);
      }
    }

    // 状态快照与进度条
    this.updateSnapshot({ ...payload, stage_key: stageKey, stage_label_cn: stageLabel, completed: isCompleted });

    // 当前正在处理行
    this.updateCurrentItem(payload.current_item, isCompleted, status);

    // GPU 遥测
    if (payload.gpu) {
      this.pushGpuSample(payload.gpu);
    }

    // 增量去重渲染日志（优先 new_logs + seq 游标）
    if (Array.isArray(payload.new_logs)) {
      for (const entry of payload.new_logs) {
        const seq = Number(entry.seq ?? 0);
        if (seq > 0 && seq <= this.lastLogSeq) continue;
        if (seq > this.lastLogSeq) this.lastLogSeq = seq;
        this.appendLogLine(entry);
      }
    } else if (payload.log && payload.log !== this.lastPlainLog) {
      this.lastPlainLog = payload.log;
      this.appendLogLine({
        stage: stageKey,
        level: payload.log_level || "info",
        message: payload.log,
      });
    }
    if (payload.last_seq != null && Number(payload.last_seq) > this.lastLogSeq) {
      this.lastLogSeq = Number(payload.last_seq);
    }

    // 完成态横幅 + 自动刷新左侧批次队列卡片 + 完成 Toast
    const justFinished = this.lastStatus === "running" && isCompleted;
    if (isCompleted) {
      this.showCompleteBanner(payload.stats || payload);
      if (justFinished && activeId) {
        toast("全部整理完成！请前往「主复核工作台」核对结果。", "info", 6000);
        this.completedBannerShownFor.add(activeId);
        this.loadBatches(activeId, { skipReselect: true });
      } else if (!this.completedBannerShownFor.has(activeId) && activeId) {
        this.completedBannerShownFor.add(activeId);
        // 同步刷新左侧队列统计（解决旧卡片显示 running / 人数 0 / idle）
        const cached = this.batches.find((b) => b.batch_id === activeId);
        if (cached && cached.status !== status) {
          this.loadBatches(activeId, { skipReselect: true });
        }
      }
    } else {
      this.hideCompleteBanner();
    }

    this.lastStageKey = stageKey;
    this.lastStatus = status;
  }

  resolveStageKey(stageKey, currentStage, status) {
    if (stageKey && STAGES_ORDER.includes(stageKey)) return stageKey;
    const raw = String(currentStage || status || "").toLowerCase();
    if (raw === "ready_for_review" || raw === "review" || raw === "exported" || raw === "done" || raw === "completed") return "review";
    if (raw.includes("number") || raw.includes("cluster")) return "numbering";
    if (raw.includes("llm") || raw.includes("classify") || raw.includes("vlm") || raw.includes("stage3") || raw.includes("l4")) return "llm";
    if (raw.includes("rerank") || raw.includes("l3")) return "rerank";
    if (raw.includes("embed") || raw.includes("reorder") || raw.includes("l2")) return "embed";
    if (raw.includes("ocr") || raw.includes("stage1")) return "ocr";
    if (raw.includes("import") || raw.includes("preprocess") || raw.includes("scan")) return "import";
    if (status === "review" || status === "ready_for_review" || status === "exported") return "review";
    return "import";
  }

  updateSnapshot(data) {
    const s = data.stats || data;
    const setText = (id, v) => {
      const el = document.getElementById(id);
      if (el) el.textContent = v;
    };
    const persons = s.person_count ?? "-";
    const pages = s.page_count ?? "-";
    const blanks = s.blank_count ?? 0;
    const fastpath = s.fastpath_ratio != null ? `${(Number(s.fastpath_ratio) * 100).toFixed(1)}%` : "-";
    const pending = s.pending_material_count ?? s.review_pending_count ?? 0;
    const foreign = s.foreign_count ?? 0;

    setText("kpi-persons", persons);
    setText("kpi-pages", pages);
    setText("kpi-blanks", blanks);
    setText("kpi-fastpath", fastpath);
    setText("kpi-pending", pending);
    setText("kpi-foreign", foreign);

    const navForeign = document.getElementById("nav-badge-foreign");
    if (navForeign) {
      navForeign.textContent = String(foreign);
      navForeign.classList.toggle("hidden", !foreign);
    }

    const status = data.status || s.status || "-";
    const statusCn = STATUS_LABELS[status] || status;
    const stageKey = this.resolveStageKey(data.stage_key, data.current_stage || s.current_stage, status);
    const stageLabel = data.stage_label_cn || STAGE_LABELS[stageKey] || stageKey;
    const detail = data.stage_detail ? ` · ${data.stage_detail}` : "";
    const isCompleted = Boolean(
      data.completed || status === "review" || status === "ready_for_review" || status === "exported"
    );
    const rawPct = data.progress_pct ?? s.progress_pct ?? (isCompleted ? 100 : 0);
    const pct = Math.max(0, Math.min(100, Number(rawPct) || 0));

    setText("stage-label", `当前阶段：${stageLabel}${detail}（${statusCn}） ${pct.toFixed(1)}%`);
    setText("stage-eta", isCompleted ? "状态：已完成" : `预计剩余：${data.eta_text || s.eta_text || "--"}`);
    const fill = document.getElementById("stage-progress-fill");
    if (fill) fill.style.width = `${pct}%`;

    const idx = STAGES_ORDER.indexOf(stageKey);
    document.querySelectorAll("#stage-steps span").forEach((el) => {
      const st = el.dataset.stage;
      const i = STAGES_ORDER.indexOf(st);
      if (isCompleted) {
        el.classList.remove("active");
        el.classList.add("done");
      } else {
        el.classList.toggle("active", st === stageKey);
        el.classList.toggle("done", idx >= 0 && i < idx);
      }
    });
  }

  updateCurrentItem(currentItem, isCompleted = false, status = "") {
    const el = document.getElementById("stage-current-item-text");
    if (!el) return;
    if (isCompleted) {
      el.textContent = "全部处理完成，无待处理任务";
      return;
    }
    if (currentItem && (currentItem.volume || currentItem.file_name)) {
      const parts = [];
      if (currentItem.volume) parts.push(`卷「${currentItem.volume}」`);
      if (currentItem.file_name) parts.push(currentItem.file_name);
      el.textContent = parts.join(" / ");
      return;
    }
    el.textContent = status === "running" ? "正在调度下一项任务..." : "待机中（暂无活动任务）";
  }

  showCompleteBanner(stats) {
    const banner = document.getElementById("batch-complete-banner");
    if (!banner) return;
    const persons = stats.person_count ?? 0;
    const pages = stats.page_count ?? 0;
    const mats = stats.material_count ?? stats.formal_material_count ?? "";
    const foreign = stats.foreign_count ?? 0;
    const pending = stats.pending_material_count ?? stats.review_pending_count ?? 0;
    const summaryEl = document.getElementById("complete-banner-summary");
    if (summaryEl) {
      const parts = [`共 ${persons} 人`, `${pages} 页`];
      if (mats !== "" && mats != null) parts.push(`${mats} 份材料`);
      if (foreign > 0) parts.push(`异人预警 ${foreign} 处（已置顶）`);
      if (pending > 0) parts.push(`待复核 ${pending} 份`);
      summaryEl.textContent = parts.join(" · ") + "，请前往主复核工作台核对。";
    }
    banner.classList.remove("hidden");
  }

  hideCompleteBanner() {
    const banner = document.getElementById("batch-complete-banner");
    if (banner) banner.classList.add("hidden");
  }

  pushGpuSample(gpu) {
    const memUsed = Number(gpu.mem_used_mb ?? gpu.memory_used_mb ?? 0);
    const memTotal = Number(gpu.mem_total_mb ?? gpu.memory_total_mb ?? 8192);
    const temp = Number(gpu.temp_c ?? gpu.temperature_c ?? 0);
    const power = gpu.power_w != null ? `${Number(gpu.power_w).toFixed(0)}W` : "--";
    const util = gpu.util_pct != null ? `${gpu.util_pct}%` : "--";

    const sumEl = document.getElementById("gpu-summary");
    if (sumEl) {
      sumEl.textContent = gpu.available === false
        ? "未检测到 nvidia-smi 遥测"
        : `${gpu.name || "GPU"} · 显存 ${memUsed}/${memTotal} MB · 温度 ${temp}℃ · 功耗 ${power} · 利用率 ${util}`;
    }

    this.memHistory.push(memUsed);
    if (this.memHistory.length > MAX_POINTS) this.memHistory.shift();
    this.tempHistory.push(temp);
    if (this.tempHistory.length > MAX_POINTS) this.tempHistory.shift();

    this.drawGpuChart("svg-gpu-mem", this.memHistory, "#4ce092", Math.max(memTotal, 1024));
    this.drawGpuChart("svg-gpu-temp", this.tempHistory, "#ffad52", 95);
  }

  drawGpuChart(svgId, values, color, maxVal) {
    const svg = document.getElementById(svgId);
    if (!svg) return;
    const w = 420;
    const h = 110;
    const gridLines = [0.25, 0.5, 0.75]
      .map((r) => `<line x1="0" y1="${(h * r).toFixed(1)}" x2="${w}" y2="${(h * r).toFixed(1)}" stroke="rgba(255,255,255,0.08)" stroke-dasharray="4 4"/>`)
      .join("");
    if (!values.length) {
      svg.innerHTML = `${gridLines}<text x="12" y="20" fill="#769a89" font-size="11">等待采样...</text>`;
      return;
    }
    const step = values.length > 1 ? w / (MAX_POINTS - 1) : w;
    const pts = values.map((v, i) => {
      const x = (i * step).toFixed(1);
      const y = (h - 6 - Math.min(1, Math.max(0, v / maxVal)) * (h - 14)).toFixed(1);
      return `${x},${y}`;
    });
    const lastX = ((values.length - 1) * step).toFixed(1);
    const areaPts = `0,${h} ${pts.join(" ")} ${lastX},${h}`;
    const latest = values[values.length - 1];
    svg.innerHTML = `
      ${gridLines}
      <polygon points="${areaPts}" fill="${color}" fill-opacity="0.16" />
      <polyline points="${pts.join(" ")}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round" />
      <text x="8" y="16" fill="${color}" font-size="11" font-family="Consolas,monospace">${latest.toFixed(0)}</text>
    `;
  }

  appendLogLine(entry) {
    const box = document.getElementById("batch-log-console");
    if (!box) return;
    const level = entry.level || "info";
    const div = document.createElement("div");
    div.className = `log-line ${escapeHtml(level)}`;

    let tsText = "";
    if (entry.ts !== undefined && entry.ts !== null && entry.ts !== "") {
      const tsNum = Number(entry.ts);
      if (!Number.isNaN(tsNum) && Number.isFinite(tsNum)) {
        const ms = tsNum < 1e12 ? tsNum * 1000 : tsNum;
        tsText = new Date(ms).toLocaleTimeString("zh-CN", { hour12: false });
      } else {
        // 兼容 ISO / 文本时间戳，优先截取 HH:MM:SS
        const m = String(entry.ts).match(/(\d{2}:\d{2}:\d{2})/);
        tsText = m ? m[1] : String(entry.ts);
      }
    } else {
      tsText = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    }

    const stageTag = entry.stage ? `<span class="log-stage">[${escapeHtml(STAGE_LABELS[entry.stage] || entry.stage)}]</span>` : "";
    const volPart = entry.volume ? `<span class="log-vol">${escapeHtml(entry.volume)}</span>` : "";
    const filePart = entry.file_name ? `<span class="log-file">${escapeHtml(entry.file_name)}</span>` : "";
    let locPart = "";
    if (volPart && filePart) locPart = `${volPart} / ${filePart} — `;
    else if (volPart) locPart = `${volPart} — `;
    else if (filePart) locPart = `${filePart} — `;

    div.innerHTML = `<span class="log-ts">[${escapeHtml(tsText)}]</span>${stageTag}${locPart}${escapeHtml(entry.message || "")}`;
    box.appendChild(div);
    while (box.children.length > MAX_LOG_LINES) {
      box.removeChild(box.firstChild);
    }
    box.scrollTop = box.scrollHeight;
  }
}
