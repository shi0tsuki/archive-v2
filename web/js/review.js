import { apiFetch, toast, escapeHtml, CAT_COLORS, CAT_NAMES, CAT_SHORT, pageImageUrl } from "./api.js";

const PAGE_SIZE = 50;
const ALL_CATS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10];

export class ReviewView {
  constructor(app) {
    this.app = app;
    this.filter = "pending";
    this.search = "";
    this.personPage = 1;
    this.personTotal = 0;
    this.persons = [];

    this.currentPersonId = null;
    this.workspace = null;
    this.materials = [];
    this.excludedMaterials = [];
    this.flatPages = [];

    this.currentPageId = null;
    this.selectedPageIds = new Set();
    this.selectedMaterialIds = new Set();
    this.lastClickedPageId = null;
    this.multiSelectMode = false;

    // 三级折叠树状态：默认自动展开当前查看页所在大类与材料份
    this.expandedCats = new Set();
    this.expandedMats = new Set();
    this.lastAutoExpandedKey = null;

    // 全 1–10 类动态二级子目缓存（来自 /api/rules/current）
    this.rulesSubcats = {};
    this.rulesSubcatsLoaded = false;

    // 划转弹窗上下文
    this._transferCtx = null;

    // 预览器变换状态（以鼠标光标为锚点缩放/拖拽平移/无损旋转）
    this.scale = 1;
    this.tx = 0;
    this.ty = 0;
    this.rotation = 0;
    this.imgNaturalW = 0;
    this.imgNaturalH = 0;
    this.draggingPan = false;
    this.panStartX = 0;
    this.panStartY = 0;
    this.dragPayload = null;

    window.addEventListener("resize", () => {
      if (this.currentPageId && this.app.currentView === "review") this.fitViewer();
    });

    this.initLegend();
    this.initEditModalSelects();
    this.bindEvents();
  }

  initLegend() {
    const el = document.getElementById("cat-legend");
    el.innerHTML = Object.entries(CAT_SHORT)
      .map(([no, short]) => `<span class="legend-chip" style="background:${CAT_COLORS[no]}" title="${no}. ${CAT_NAMES[no]}" data-cat="${no}">${no} ${short}</span>`)
      .join("");
    el.querySelectorAll(".legend-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        if (this.selectedMaterialIds.size || this.selectedPageIds.size) {
          this.quickSetCategory(parseInt(chip.dataset.cat, 10));
        }
      });
    });
  }

  initEditModalSelects() {
    const catSel = document.getElementById("edit-cat-no");
    catSel.innerHTML = Object.entries(CAT_NAMES)
      .map(([no, name]) => `<option value="${no}">第${no}类 ${name}</option>`)
      .join("");
    catSel.addEventListener("change", () => this.refreshSubcatOptions(parseInt(catSel.value, 10)));
    this.refreshSubcatOptions(1);
  }

  setRulesSubcats(subcats) {
    this.rulesSubcats = subcats && typeof subcats === "object" ? subcats : {};
    this.rulesSubcatsLoaded = true;
    const catSel = document.getElementById("edit-cat-no");
    const subSel = document.getElementById("edit-sub-cat");
    if (catSel && subSel) {
      this.refreshSubcatOptions(parseInt(catSel.value || "1", 10), subSel.value || "");
    }
  }

  async ensureRulesSubcatsLoaded() {
    try {
      const data = await apiFetch("/api/rules/current");
      this.setRulesSubcats((data && data.rules && data.rules.subcategories) || {});
    } catch {
      // 保留已有缓存
    }
  }

  getSubcatMap(catNo) {
    const raw = this.rulesSubcats[catNo] || this.rulesSubcats[String(catNo)] || {};
    return raw && typeof raw === "object" ? raw : {};
  }

  getSubcatName(catNo, code) {
    if (!code) return "";
    const map = this.getSubcatMap(catNo);
    const obj = map[code];
    if (obj && typeof obj === "object") return obj.name || "";
    return typeof obj === "string" ? obj : "";
  }

  refreshSubcatOptions(catNo, selected = "") {
    const subSel = document.getElementById("edit-sub-cat");
    const map = this.getSubcatMap(catNo);
    const opts = Object.entries(map).map(([code, obj]) => [
      code,
      (obj && typeof obj === "object" ? obj.name : String(obj || "")) || code,
    ]);
    let html = `<option value="">（无二级子目）</option>` +
      opts.map(([c, n]) => `<option value="${escapeHtml(c)}">${escapeHtml(c)} ${escapeHtml(n)}</option>`).join("");
    if (selected && !opts.some(([c]) => c === selected)) {
      html += `<option value="${escapeHtml(selected)}">${escapeHtml(selected)}（当前值）</option>`;
    }
    subSel.innerHTML = html;
    subSel.value = selected || "";
  }

  bindEvents() {
    // 左栏过滤与搜索
    document.querySelectorAll("#person-filter-tabs .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#person-filter-tabs .seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        this.filter = btn.dataset.filter;
        this.personPage = 1;
        this.loadPersons();
      });
    });
    let searchTimer = null;
    document.getElementById("person-search").addEventListener("input", (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        this.search = e.target.value.trim();
        this.personPage = 1;
        this.loadPersons();
      }, 220);
    });
    document.getElementById("btn-person-prev").addEventListener("click", () => {
      if (this.personPage > 1) {
        this.personPage -= 1;
        this.loadPersons();
      }
    });
    document.getElementById("btn-person-next").addEventListener("click", () => {
      const maxPage = Math.max(1, Math.ceil(this.personTotal / PAGE_SIZE));
      if (this.personPage < maxPage) {
        this.personPage += 1;
        this.loadPersons();
      }
    });

    // 中栏预览器工具与鼠标交互
    document.getElementById("btn-prev-page").addEventListener("click", () => this.stepPage(-1));
    document.getElementById("btn-next-page").addEventListener("click", () => this.stepPage(1));
    document.getElementById("btn-zoom-in").addEventListener("click", () => this.zoomAtCenter(1.25));
    document.getElementById("btn-zoom-out").addEventListener("click", () => this.zoomAtCenter(0.8));
    document.getElementById("btn-zoom-reset").addEventListener("click", () => this.fitViewer());
    document.getElementById("btn-rotate-left").addEventListener("click", () => this.rotateCurrent(-90));
    document.getElementById("btn-rotate-right").addEventListener("click", () => this.rotateCurrent(90));
    document.getElementById("btn-fullscreen").addEventListener("click", () => this.toggleFullscreen());

    const stage = document.getElementById("viewer-stage");
    stage.addEventListener("wheel", (e) => this.onWheel(e), { passive: false });
    stage.addEventListener("mousedown", (e) => this.onPanStart(e));
    window.addEventListener("mousemove", (e) => this.onPanMove(e));
    window.addEventListener("mouseup", () => this.onPanEnd());
    stage.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      // 右键画布缩小（对齐 V1.0 体验）
      this.zoomAtPoint(0.8, e.clientX, e.clientY);
    });

    // 右栏工具按钮
    const expandAllBtn = document.getElementById("btn-expand-all");
    if (expandAllBtn) {
      expandAllBtn.addEventListener("click", () => this.expandAllTree());
    }
    const collapseAllBtn = document.getElementById("btn-collapse-all");
    if (collapseAllBtn) {
      collapseAllBtn.addEventListener("click", () => this.collapseAllTree());
    }
    document.getElementById("btn-toggle-multiselect").addEventListener("click", (e) => {
      this.multiSelectMode = !this.multiSelectMode;
      e.target.textContent = `多选开关: ${this.multiSelectMode ? "开" : "关"}`;
      e.target.classList.toggle("active-toggle", this.multiSelectMode);
    });
    document.getElementById("btn-batch-cat").addEventListener("click", () => this.openEditModalForSelected());
    document.getElementById("btn-split-material").addEventListener("click", () => this.splitSelected());
    document.getElementById("btn-merge-materials").addEventListener("click", () => this.mergeSelected());
    document.getElementById("btn-lock-toggle").addEventListener("click", () => this.toggleLockSelected());
    document.getElementById("btn-exclude-selected").addEventListener("click", () => this.excludeSelected());
    document.getElementById("btn-toggle-exclude-pool").addEventListener("click", () => {
      document.getElementById("exclude-list").classList.toggle("hidden");
    });

    document.getElementById("form-edit-material").addEventListener("submit", (e) => {
      e.preventDefault();
      this.submitEditModal();
    });

    const transferForm = document.getElementById("form-transfer-person");
    if (transferForm) {
      transferForm.addEventListener("submit", (e) => {
        e.preventDefault();
        this.submitTransferModal();
      });
    }
  }

  expandAllTree() {
    for (const m of this.materials) {
      this.expandedCats.add(this.normalizeCatNo(m.category_no));
      this.expandedMats.add(m.material_id);
    }
    this.renderWorkspace();
  }

  collapseAllTree() {
    this.expandedCats.clear();
    this.expandedMats.clear();
    this.renderWorkspace();
  }

  normalizeCatNo(catNo) {
    const n = parseInt(catNo, 10);
    return n >= 1 && n <= 10 ? n : 10;
  }

  ensureExpandedForPage(pageId, force = false) {
    if (!pageId) return;
    const key = `${this.currentPersonId || ""}:${pageId}`;
    if (!force && this.lastAutoExpandedKey === key) return;
    const item = this.flatPages.find((p) => p.page_id === pageId);
    if (!item || !item.material) return;
    this.expandedCats.add(this.normalizeCatNo(item.material.category_no));
    this.expandedMats.add(item.material.material_id);
    this.lastAutoExpandedKey = key;
  }

  async loadPersons(opts = {}) {
    const batchId = this.app.currentBatchId;
    const listEl = document.getElementById("person-list");
    if (!batchId) {
      listEl.innerHTML = `<div class="empty-state">请先在顶部选择批次</div>`;
      return;
    }
    if (!this.rulesSubcatsLoaded) {
      this.ensureRulesSubcatsLoaded();
    }
    try {
      const qs = new URLSearchParams({
        filter: this.filter,
        search: this.search,
        page: String(this.personPage),
        page_size: String(PAGE_SIZE),
      });
      const data = await apiFetch(`/api/batches/${encodeURIComponent(batchId)}/persons?${qs}`);
      this.persons = data.items || data.persons || [];
      this.personTotal = data.total ?? this.persons.length;
      const maxPage = Math.max(1, Math.ceil(this.personTotal / PAGE_SIZE));
      document.getElementById("person-summary").textContent =
        `共 ${this.personTotal} 人 · 异人置顶优先`;
      document.getElementById("person-page-info").textContent = `${this.personPage} / ${maxPage}`;
      this.renderPersons();

      if (!opts.keepCurrent) {
        if (this.persons.length && (!this.currentPersonId || !this.persons.some((p) => p.person_id === this.currentPersonId))) {
          this.selectPerson(this.persons[0].person_id);
        }
      }
    } catch (err) {
      toast(`加载人员列表失败：${err.message}`, "error");
    }
  }

  renderPersons() {
    const listEl = document.getElementById("person-list");
    if (!this.persons.length) {
      listEl.innerHTML = `<div class="empty-state">当前筛选下无人员</div>`;
      return;
    }
    listEl.innerHTML = this.persons.map((p) => {
      const hasForeign = Number(p.foreign_count || 0) > 0 || Boolean(p.whole_folder_mismatch);
      const act = p.person_id === this.currentPersonId ? "active" : "";
      const badges = [];
      if (p.whole_folder_mismatch) badges.push(`<span class="pill pill-red">整卷错名</span>`);
      else if (p.foreign_count > 0) badges.push(`<span class="pill pill-red">异人 ${p.foreign_count}</span>`);
      if (p.review_pending_count > 0) badges.push(`<span class="pill pill-yellow">待复核 ${p.review_pending_count}</span>`);
      if (p.missing_date_count > 0) badges.push(`<span class="pill pill-blue">无日期 ${p.missing_date_count}</span>`);
      if (!badges.length) badges.push(`<span class="pill pill-green">已就绪</span>`);

      return `
        <div class="person-card ${hasForeign ? "has-foreign" : ""} ${act}" data-pid="${escapeHtml(p.person_id)}">
          <div class="person-name-row">
            <span class="ellipsis">${escapeHtml(p.folder_name || p.expected_name || p.person_id)}</span>
            <span class="hint">${p.page_count ?? 0}页</span>
          </div>
          <div class="person-meta-row">${badges.join("")}</div>
        </div>
      `;
    }).join("");
    listEl.querySelectorAll(".person-card").forEach((el) => {
      el.addEventListener("click", () => this.selectPerson(el.dataset.pid));
    });
  }

  async selectPerson(personId) {
    this.currentPersonId = personId;
    this.selectedPageIds.clear();
    this.selectedMaterialIds.clear();
    this.expandedCats.clear();
    this.expandedMats.clear();
    this.lastAutoExpandedKey = null;
    this.renderPersons();
    await this.reloadCurrentPerson();
  }

  async reloadCurrentPerson(keepPageId = null) {
    if (!this.currentPersonId) return;
    try {
      const data = await apiFetch(`/api/persons/${encodeURIComponent(this.currentPersonId)}/workspace`);
      this.workspace = data;
      this.materials = data.materials || [];
      this.excludedMaterials = data.excluded_materials || data.excluded || [];
      this.rebuildFlatPages();

      const targetPage = keepPageId && this.flatPages.some((p) => p.page_id === keepPageId)
        ? keepPageId
        : (this.currentPageId && this.flatPages.some((p) => p.page_id === this.currentPageId)
            ? this.currentPageId
            : (this.flatPages[0] ? this.flatPages[0].page_id : null));

      if (targetPage) {
        this.currentPageId = targetPage;
        this.ensureExpandedForPage(targetPage, true);
      }
      this.renderWorkspace();

      if (targetPage) this.showPage(targetPage);
      else this.clearViewer();
    } catch (err) {
      toast(`加载复核工作区失败：${err.message}`, "error");
    }
  }

  rebuildFlatPages() {
    this.flatPages = [];
    for (const m of this.materials) {
      for (const p of (m.pages || [])) {
        this.flatPages.push({ ...p, material: m });
      }
    }
  }

  renderWorkspace() {
    const person = (this.workspace && this.workspace.person) || {};
    document.getElementById("viewer-person-title").textContent =
      `${person.folder_name || person.expected_name || ""}` +
      (person.dominant_name && person.whole_folder_mismatch ? `（检出主体：${person.dominant_name}）` : "");
    document.getElementById("strip-stats").textContent =
      `${this.materials.length} 份 · ${this.flatPages.length} 页`;

    const container = document.getElementById("strip-container");
    if (!this.materials.length) {
      container.innerHTML = `<div class="empty-state">暂无正式归档材料</div>`;
    } else {
      // 按十大类聚合（三级树：大类 → 份 → 页条）
      const groups = new Map();
      for (const catNo of ALL_CATS) groups.set(catNo, []);
      for (const m of this.materials) {
        const catNo = this.normalizeCatNo(m.category_no);
        groups.get(catNo).push(m);
      }

      const accHtml = [];
      for (const catNo of ALL_CATS) {
        const mats = groups.get(catNo);
        if (!mats || !mats.length) continue;
        accHtml.push(this.renderCategoryAccordion(catNo, mats));
      }
      container.innerHTML = accHtml.join("");
      this.bindStripInteractions(container);
    }

    // 底部剔除隔离池
    const exCount = this.excludedMaterials.reduce((acc, m) => acc + ((m.pages && m.pages.length) || 1), 0);
    document.getElementById("exclude-count").textContent = String(exCount);
    const exList = document.getElementById("exclude-list");
    if (!this.excludedMaterials.length) {
      exList.innerHTML = `<div class="hint" style="padding:6px">隔离池为空</div>`;
    } else {
      exList.innerHTML = this.excludedMaterials.map((m) => `
        <div class="exclude-item" data-mid="${escapeHtml(m.material_id)}">
          <div class="exclude-item-info">
            <div class="ellipsis"><strong>${escapeHtml(m.standard_title || "未命名剔除件")}</strong>（${(m.pages || []).length}页）</div>
            <div class="exclude-reason">${escapeHtml(m.exclude_reason || "业务剔除/空白页")}</div>
          </div>
          <div class="strip-actions">
            ${m.pages && m.pages[0] ? `<button class="btn btn-xs btn-ghost btn-ex-view" data-pid="${escapeHtml(m.pages[0].page_id)}">看图</button>` : ""}
            <button class="btn btn-xs btn-primary btn-ex-restore" data-mid="${escapeHtml(m.material_id)}">恢复</button>
          </div>
        </div>
      `).join("");
      exList.querySelectorAll(".btn-ex-view").forEach((b) => {
        b.addEventListener("click", () => this.previewRawPage(b.dataset.pid));
      });
      exList.querySelectorAll(".btn-ex-restore").forEach((b) => {
        b.addEventListener("click", () => this.restoreMaterial(b.dataset.mid));
      });
    }
  }

  renderCategoryAccordion(catNo, mats) {
    const color = CAT_COLORS[catNo] || "#3aa76d";
    const isExpanded = this.expandedCats.has(catNo);
    const totalPages = mats.reduce((acc, m) => acc + ((m.pages && m.pages.length) || 0), 0);
    const foreignCnt = mats.filter((m) => Boolean(m.name_conflict) || (m.pages || []).some((p) => p.is_foreign)).length;
    const reviewCnt = mats.filter((m) => Boolean(m.needs_review) || m.follow_status === "suspected").length;

    const badges = [];
    if (foreignCnt > 0) badges.push(`<span class="pill pill-red">异人 ${foreignCnt}</span>`);
    if (reviewCnt > 0) badges.push(`<span class="pill pill-yellow">待核 ${reviewCnt}</span>`);

    const bodyHtml = isExpanded
      ? `<div class="cat-acc-body">${mats.map((m) => this.renderMaterialGroup(m)).join("")}</div>`
      : "";

    return `
      <div class="cat-accordion ${foreignCnt > 0 ? "has-foreign" : ""}" style="--cat-color:${color}" data-cat="${catNo}">
        <div class="cat-acc-head" data-cat="${catNo}">
          <div class="cat-acc-left">
            <span class="cat-acc-arrow">${isExpanded ? "▾" : "▸"}</span>
            <span class="cat-acc-dot"></span>
            <span class="cat-acc-name">第 ${catNo} 类 · ${escapeHtml(CAT_NAMES[catNo] || "")}</span>
          </div>
          <div class="cat-acc-right">
            <span class="cat-acc-count">${mats.length}份/${totalPages}页</span>
            ${badges.join("")}
          </div>
        </div>
        ${bodyHtml}
      </div>
    `;
  }

  renderMaterialGroup(m) {
    const catNo = this.normalizeCatNo(m.category_no);
    const color = CAT_COLORS[catNo] || "#e9b93b";
    const isSel = this.selectedMaterialIds.has(m.material_id);
    const isMatOpen = this.expandedMats.has(m.material_id);
    const pages = m.pages || [];
    const hasForeign = Boolean(m.name_conflict) || pages.some((p) => p.is_foreign);
    const lockLevel = Number(m.manual_lock || 0);
    const lockBadge = lockLevel >= 2
      ? `<span class="lock-badge lock-red" title="红锁：完全锁定不可覆盖">红锁</span>`
      : lockLevel === 1
        ? `<span class="lock-badge lock-yellow" title="黄锁：锁定类别与题名">黄锁</span>`
        : "";
    const foreignBadge = hasForeign
      ? `<span class="pill pill-red" title="检测到异人姓名：${escapeHtml(m.person_name_detected || "")}">异人</span>`
      : "";
    const reviewBadge = !hasForeign && m.needs_review
      ? `<span class="pill pill-yellow" title="待人工复核">待核</span>`
      : "";
    const followBadge = m.follow_status === "suspected"
      ? `<button class="btn btn-xs btn-warn btn-confirm-follow" data-mid="${escapeHtml(m.material_id)}" title="确认跟随上页">确认跟随</button>`
      : m.follow_status === "confirmed"
        ? `<span class="pill pill-green">已跟随</span>`
        : "";
    const codeText = m.archive_code || (m.sub_category ? `${m.sub_category}-?` : (m.category_no ? `${m.category_no}-?` : "未编"));
    const subcatName = this.getSubcatName(catNo, m.sub_category);
    const subcatBadge = m.sub_category
      ? `<span class="mat-subcat-badge" title="${escapeHtml(subcatName || m.sub_category)}">${escapeHtml(m.sub_category)}</span>`
      : "";

    const pagesHtml = isMatOpen
      ? `<div class="mat-pages" data-mid="${escapeHtml(m.material_id)}">${pages.map((p, idx) => {
          const pSel = this.selectedPageIds.has(p.page_id);
          const pCur = p.page_id === this.currentPageId;
          const pSus = m.follow_status === "suspected" && idx > 0;
          const pFor = Boolean(p.is_foreign || m.name_conflict);
          const thumbUrl = pageImageUrl(this.app.currentBatchId, p.page_id, "thumb", p.rotation_deg || 0);
          return `
            <div class="page-strip ${pSel ? "selected" : ""} ${pCur ? "current" : ""} ${pSus ? "suspected" : ""} ${pFor ? "foreign" : ""}"
                 draggable="true"
                 data-pid="${escapeHtml(p.page_id)}"
                 data-mid="${escapeHtml(m.material_id)}">
              <img class="strip-thumb" src="${thumbUrl}" loading="lazy" alt="缩略图" />
              <div class="strip-info">
                <div class="strip-name">${escapeHtml(p.file_name || p.rel_path || p.page_id)}</div>
                <div class="strip-meta">
                  <span>#${idx + 1}</span>
                  ${p.rotation_deg ? `<span>${p.rotation_deg}°</span>` : ""}
                  ${p.has_red_seal ? `<span class="pill pill-red">红章</span>` : ""}
                  ${p.stage_status === "vlm_queued" ? `<span class="pill pill-blue">待VLM</span>` : ""}
                </div>
              </div>
            </div>
          `;
        }).join("")}</div>`
      : "";

    return `
      <div class="material-group ${isSel ? "selected" : ""} ${hasForeign ? "foreign" : ""}"
           style="--mat-color:${color}"
           data-mid="${escapeHtml(m.material_id)}">
        <div class="mat-header" data-mid="${escapeHtml(m.material_id)}">
          <div class="mat-head-left">
            <span class="mat-chevron" data-mid="${escapeHtml(m.material_id)}" title="${isMatOpen ? "折叠页条" : "展开页条"}">${isMatOpen ? "▾" : "▸"}</span>
            <span class="mat-code">${escapeHtml(codeText)}</span>
            ${subcatBadge}
            <span class="mat-title" title="${escapeHtml(m.standard_title || "")}">${escapeHtml(m.standard_title || "未命名材料")}</span>
          </div>
          <div class="mat-badges">
            ${foreignBadge}${reviewBadge}${followBadge}${lockBadge}
          </div>
        </div>
        <div class="mat-meta-line">
          <span>${escapeHtml(m.document_date || "无日期")}</span>
          <span>· ${pages.length} 页</span>
          ${subcatName ? `<span class="ellipsis">· ${escapeHtml(subcatName)}</span>` : ""}
        </div>
        ${pagesHtml}
      </div>
    `;
  }

  bindStripInteractions(container) {
    // 一级大类展开/折叠
    container.querySelectorAll(".cat-acc-head").forEach((head) => {
      head.addEventListener("click", () => {
        const catNo = Number(head.dataset.cat);
        if (this.expandedCats.has(catNo)) this.expandedCats.delete(catNo);
        else this.expandedCats.add(catNo);
        this.renderWorkspace();
      });
    });

    // 二级材料份折叠小箭头
    container.querySelectorAll(".mat-chevron").forEach((ch) => {
      ch.addEventListener("click", (e) => {
        e.stopPropagation();
        const mid = ch.dataset.mid;
        if (this.expandedMats.has(mid)) this.expandedMats.delete(mid);
        else this.expandedMats.add(mid);
        this.renderWorkspace();
      });
    });

    container.querySelectorAll(".btn-confirm-follow").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        this.patchMaterial(btn.dataset.mid, { follow_status: "confirmed" });
      });
    });

    container.querySelectorAll(".mat-header").forEach((hdr) => {
      hdr.addEventListener("click", (e) => {
        const mid = hdr.dataset.mid;
        if (e.ctrlKey || e.metaKey || this.multiSelectMode) {
          if (this.selectedMaterialIds.has(mid)) this.selectedMaterialIds.delete(mid);
          else this.selectedMaterialIds.add(mid);
        } else {
          this.selectedMaterialIds.clear();
          this.selectedMaterialIds.add(mid);
        }
        this.expandedMats.add(mid);
        const mat = this.materials.find((x) => x.material_id === mid);
        if (mat && mat.pages && mat.pages[0]) {
          this.showPage(mat.pages[0].page_id);
        }
        this.renderWorkspace();
      });
      hdr.addEventListener("dblclick", () => {
        this.selectedMaterialIds.clear();
        this.selectedMaterialIds.add(hdr.dataset.mid);
        this.openEditModalForSelected();
      });
      hdr.addEventListener("contextmenu", (e) => {
        e.preventDefault();
        e.stopPropagation();
        const mid = hdr.dataset.mid;
        if (!this.selectedMaterialIds.has(mid)) {
          this.selectedMaterialIds.clear();
          this.selectedMaterialIds.add(mid);
        }
        this.showContextMenu(e.clientX, e.clientY, mid, null);
      });
    });

    container.querySelectorAll(".page-strip").forEach((el) => {
      const pid = el.dataset.pid;
      const mid = el.dataset.mid;

      el.addEventListener("click", (e) => {
        e.stopPropagation();
        if (e.shiftKey && this.lastClickedPageId) {
          const idxs = this.flatPages.map((p) => p.page_id);
          const a = idxs.indexOf(this.lastClickedPageId);
          const b = idxs.indexOf(pid);
          if (a >= 0 && b >= 0) {
            const [s, t] = a < b ? [a, b] : [b, a];
            for (let i = s; i <= t; i++) this.selectedPageIds.add(idxs[i]);
          }
        } else if (e.ctrlKey || e.metaKey || this.multiSelectMode) {
          if (this.selectedPageIds.has(pid)) this.selectedPageIds.delete(pid);
          else this.selectedPageIds.add(pid);
        } else {
          this.selectedPageIds.clear();
          this.selectedPageIds.add(pid);
          this.selectedMaterialIds.clear();
          this.selectedMaterialIds.add(mid);
        }
        this.lastClickedPageId = pid;
        this.showPage(pid);
        this.renderWorkspace();
      });

      el.addEventListener("contextmenu", (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (!this.selectedPageIds.has(pid)) {
          this.selectedPageIds.clear();
          this.selectedPageIds.add(pid);
        }
        this.selectedMaterialIds.clear();
        this.selectedMaterialIds.add(mid);
        this.showContextMenu(e.clientX, e.clientY, mid, pid);
      });

      // 整组拖拽排页与跨份移动
      el.addEventListener("dragstart", (e) => {
        const dragIds = this.selectedPageIds.has(pid) && this.selectedPageIds.size > 0
          ? Array.from(this.selectedPageIds)
          : [pid];
        this.dragPayload = { page_ids: dragIds, from_material_id: mid };
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", JSON.stringify(this.dragPayload));
      });

      el.addEventListener("dragover", (e) => {
        e.preventDefault();
        const rect = el.getBoundingClientRect();
        const topHalf = e.clientY < rect.top + rect.height / 2;
        el.classList.toggle("drag-over-top", topHalf);
        el.classList.toggle("drag-over-bottom", !topHalf);
      });

      el.addEventListener("dragleave", () => {
        el.classList.remove("drag-over-top", "drag-over-bottom");
      });

      el.addEventListener("drop", (e) => {
        e.preventDefault();
        e.stopPropagation();
        el.classList.remove("drag-over-top", "drag-over-bottom");
        const rect = el.getBoundingClientRect();
        const pos = e.clientY < rect.top + rect.height / 2 ? "before" : "after";
        if (this.dragPayload) {
          this.reorderPages(this.dragPayload.page_ids, mid, pid, pos);
          this.dragPayload = null;
        }
      });
    });

    container.querySelectorAll(".material-group").forEach((grp) => {
      grp.addEventListener("dragover", (e) => {
        e.preventDefault();
        grp.classList.add("drag-over");
      });
      grp.addEventListener("dragleave", () => grp.classList.remove("drag-over"));
      grp.addEventListener("drop", (e) => {
        e.preventDefault();
        grp.classList.remove("drag-over");
        if (this.dragPayload) {
          this.reorderPages(this.dragPayload.page_ids, grp.dataset.mid, null, "end");
          this.dragPayload = null;
        }
      });
    });
  }

  showContextMenu(x, y, mid, pid) {
    const menu = document.getElementById("context-menu");
    const catBtns = Object.entries(CAT_SHORT)
      .map(([no, short]) => `<button class="ctx-cat-btn" style="background:${CAT_COLORS[no]}" data-cat="${no}">${no} ${short}</button>`)
      .join("");
    menu.innerHTML = `
      <div class="ctx-cat-grid">${catBtns}</div>
      <div class="ctx-sep"></div>
      <div class="ctx-item" data-act="edit">修改题名/子目/编号/日期…</div>
      <div class="ctx-item" data-act="split">拆为独立新份</div>
      <div class="ctx-item" data-act="merge">合并选中的份</div>
      <div class="ctx-item" data-act="follow">标记已确认跟随</div>
      <div class="ctx-item" data-act="lock-red">红锁（完全锁定）</div>
      <div class="ctx-item" data-act="lock-yellow">黄锁（锁定分类题名）</div>
      <div class="ctx-item" data-act="unlock">解除锁定</div>
      <div class="ctx-sep"></div>
      <div class="ctx-item" data-act="confirm-foreign">是本人，保留归档</div>
      <div class="ctx-item" data-act="transfer-foreign">转给另一人…</div>
      <div class="ctx-item danger" data-act="exclude">移入剔除隔离池</div>
    `;
    menu.style.left = `${Math.min(x, window.innerWidth - 210)}px`;
    menu.style.top = `${Math.min(y, window.innerHeight - 390)}px`;
    menu.classList.remove("hidden");

    menu.querySelectorAll(".ctx-cat-btn").forEach((b) => {
      b.addEventListener("click", () => {
        menu.classList.add("hidden");
        this.quickSetCategory(parseInt(b.dataset.cat, 10));
      });
    });
    menu.querySelectorAll(".ctx-item").forEach((item) => {
      item.addEventListener("click", () => {
        menu.classList.add("hidden");
        const act = item.dataset.act;
        if (act === "edit") this.openEditModalForSelected();
        else if (act === "split") this.splitSelected();
        else if (act === "merge") this.mergeSelected();
        else if (act === "follow") this.patchMaterial(mid, { follow_status: "confirmed" });
        else if (act === "lock-red") this.setLock(mid, 2);
        else if (act === "lock-yellow") this.setLock(mid, 1);
        else if (act === "unlock") this.setLock(mid, 0);
        else if (act === "confirm-foreign") this.confirmForeignKeep(mid);
        else if (act === "transfer-foreign") {
          const mat = this.materials.find((m) => m.material_id === mid);
          const pg = pid ? this.flatPages.find((p) => p.page_id === pid) : null;
          if (mat) this.openTransferModal(mat, pg);
        } else if (act === "exclude") this.excludeSelected();
      });
    });
  }

  // ==================== 预览器：缩放/拖拽/旋转/全屏 ====================
  showPage(pageId) {
    const item = this.flatPages.find((p) => p.page_id === pageId);
    if (!item) return;
    this.currentPageId = pageId;
    this.rotation = Number(item.rotation_deg || 0);
    this.loadImage(pageId, this.rotation, item);
  }

  previewRawPage(pageId) {
    this.currentPageId = pageId;
    this.rotation = 0;
    this.loadImage(pageId, 0, { file_name: `隔离池预览 ${pageId}`, material: {} });
  }

  loadImage(pageId, rotation, item) {
    const img = document.getElementById("viewer-img");
    const empty = document.getElementById("viewer-empty");
    const banner = document.getElementById("viewer-foreign-banner");
    empty.classList.add("hidden");
    img.classList.remove("hidden");

    img.onload = () => {
      this.imgNaturalW = img.naturalWidth || 1000;
      this.imgNaturalH = img.naturalHeight || 1400;
      this.fitViewer();
    };
    img.src = pageImageUrl(this.app.currentBatchId, pageId, "full", rotation);

    const m = item.material || {};
    document.getElementById("viewer-page-meta").textContent =
      `${item.file_name || item.rel_path || pageId} · 档号 ${m.archive_code || "-"}`;
    document.getElementById("meta-title").textContent = m.standard_title || "-";
    document.getElementById("meta-person").textContent = m.person_name_detected || "-";
    document.getElementById("meta-date").textContent = m.document_date || "未识别";
    document.getElementById("meta-date-cands").textContent =
      Array.isArray(m.date_candidates) && m.date_candidates.length
        ? m.date_candidates.map((d) => (typeof d === "string" ? d : d.date)).slice(0, 4).join(" / ")
        : "-";
    document.getElementById("meta-source").textContent =
      `${m.source_stage || "-"} · 置信度 ${m.confidence != null ? (Number(m.confidence) * 100).toFixed(0) + "%" : "-"}`;
    document.getElementById("meta-preview").textContent = item.preview_200 || "-";

    if (m.name_conflict || item.is_foreign) {
      const person = (this.workspace && this.workspace.person) || {};
      const folder = person.folder_name || person.expected_name || "未知卷";
      const expected = person.expected_name || folder;
      const detected = m.person_name_detected || person.dominant_name || "其他姓名";
      const isWholeMismatch = Boolean(person.whole_folder_mismatch);
      const totalPages = this.flatPages.length || person.page_count || 0;

      const msg = isWholeMismatch
        ? `⚠ 整卷姓名不符：文件夹名为「${folder}」，全卷 ${totalPages} 页均检出「${detected}」`
        : `⚠ 疑似混入他人材料：当前卷属于「${expected}」，本页检出「${detected}」`;

      banner.innerHTML = `
        <div class="alert-msg">${escapeHtml(msg)}</div>
        <div class="alert-actions">
          <button type="button" class="btn btn-xs btn-foreign-keep" id="btn-banner-keep">是本人，保留归档</button>
          <button type="button" class="btn btn-xs btn-foreign-exclude" id="btn-banner-exclude">非本人，移入剔除池</button>
          <button type="button" class="btn btn-xs btn-foreign-transfer" id="btn-banner-transfer">转给另一人</button>
        </div>
      `;
      banner.classList.remove("hidden");

      const btnKeep = document.getElementById("btn-banner-keep");
      if (btnKeep) btnKeep.addEventListener("click", () => this.confirmForeignKeep(m.material_id));
      const btnEx = document.getElementById("btn-banner-exclude");
      if (btnEx) btnEx.addEventListener("click", () => this.excludeForeignItem(m, item.page_id));
      const btnTr = document.getElementById("btn-banner-transfer");
      if (btnTr) btnTr.addEventListener("click", () => this.openTransferModal(m, item));
    } else {
      banner.classList.add("hidden");
    }
  }

  clearViewer() {
    document.getElementById("viewer-img").classList.add("hidden");
    document.getElementById("viewer-empty").classList.remove("hidden");
    document.getElementById("viewer-foreign-banner").classList.add("hidden");
  }

  fitViewer() {
    const stage = document.getElementById("viewer-stage");
    if (!this.imgNaturalW || !this.imgNaturalH) return;
    const sw = stage.clientWidth - 24;
    const sh = stage.clientHeight - 24;
    this.scale = Math.max(0.05, Math.min(sw / this.imgNaturalW, sh / this.imgNaturalH, 1.5));
    this.tx = (stage.clientWidth - this.imgNaturalW * this.scale) / 2;
    this.ty = (stage.clientHeight - this.imgNaturalH * this.scale) / 2;
    this.applyTransform();
  }

  applyTransform() {
    const img = document.getElementById("viewer-img");
    img.style.transform = `translate(${this.tx}px, ${this.ty}px) scale(${this.scale})`;
    document.getElementById("viewer-zoom-label").textContent = `${Math.round(this.scale * 100)}%`;
  }

  zoomAtPoint(factor, clientX, clientY) {
    const stage = document.getElementById("viewer-stage");
    const rect = stage.getBoundingClientRect();
    const cx = clientX - rect.left;
    const cy = clientY - rect.top;
    const next = Math.max(0.08, Math.min(6, this.scale * factor));
    const ratio = next / this.scale;
    this.tx = cx - (cx - this.tx) * ratio;
    this.ty = cy - (cy - this.ty) * ratio;
    this.scale = next;
    this.applyTransform();
  }

  zoomAtCenter(factor) {
    const stage = document.getElementById("viewer-stage");
    const rect = stage.getBoundingClientRect();
    this.zoomAtPoint(factor, rect.left + rect.width / 2, rect.top + rect.height / 2);
  }

  onWheel(e) {
    if (!this.currentPageId) return;
    e.preventDefault();
    this.zoomAtPoint(e.deltaY < 0 ? 1.15 : 0.87, e.clientX, e.clientY);
  }

  onPanStart(e) {
    if (e.button !== 0 || !this.currentPageId) return;
    // 点击警告横幅内部按钮时不触发拖拽平移
    if (e.target && e.target.closest && e.target.closest("#viewer-foreign-banner")) return;
    this.draggingPan = true;
    this.panStartX = e.clientX - this.tx;
    this.panStartY = e.clientY - this.ty;
    document.getElementById("viewer-stage").classList.add("grabbing");
  }

  onPanMove(e) {
    if (!this.draggingPan) return;
    this.tx = e.clientX - this.panStartX;
    this.ty = e.clientY - this.panStartY;
    this.applyTransform();
  }

  onPanEnd() {
    this.draggingPan = false;
    document.getElementById("viewer-stage").classList.remove("grabbing");
  }

  async rotateCurrent(delta) {
    if (!this.currentPageId) return;
    const nextRot = ((this.rotation + delta) % 360 + 360) % 360;
    try {
      await apiFetch(`/api/pages/${encodeURIComponent(this.currentPageId)}/rotate`, {
        method: "POST",
        body: { rotation_deg: nextRot },
      });
      this.rotation = nextRot;
      toast(`已无损记录旋转角度：${nextRot}°`, "info");
      await this.reloadCurrentPerson(this.currentPageId);
    } catch (err) {
      toast(`旋转保存失败：${err.message}`, "error");
    }
  }

  stepPage(dir) {
    if (!this.flatPages.length) return;
    const idx = this.flatPages.findIndex((p) => p.page_id === this.currentPageId);
    const next = Math.max(0, Math.min(this.flatPages.length - 1, idx + dir));
    const pid = this.flatPages[next].page_id;
    this.ensureExpandedForPage(pid, true);
    this.showPage(pid);
    this.renderWorkspace();
  }

  toggleFullscreen() {
    const stage = document.getElementById("viewer-stage");
    if (!document.fullscreenElement) stage.requestFullscreen().catch(() => {});
    else document.exitFullscreen().catch(() => {});
  }

  // ==================== 异人核实与逻辑划转 ====================
  async confirmForeignKeep(mid) {
    if (!mid) return;
    try {
      await apiFetch(`/api/materials/${encodeURIComponent(mid)}`, {
        method: "PATCH",
        body: { name_conflict: 0, needs_review: 0 },
      });
      toast("已确认为本人材料并保留归档", "info");
      await this.reloadCurrentPerson(this.currentPageId);
      await this.loadPersons({ keepCurrent: true });
    } catch (err) {
      toast(`确认保留失败：${err.message}`, "error");
    }
  }

  async openTransferModal(material, pageItem) {
    const batchId = this.app.currentBatchId;
    if (!batchId || !this.currentPersonId) {
      toast("未选中批次或人员", "warn");
      return;
    }
    const modal = document.getElementById("modal-transfer-person");
    const sel = document.getElementById("transfer-target-person");
    const summaryBox = document.getElementById("transfer-summary-box");
    const allRow = document.getElementById("transfer-all-foreign-row");
    const allChk = document.getElementById("transfer-all-foreign");
    const allLabel = document.getElementById("transfer-all-foreign-label");
    const confirmBtn = document.getElementById("btn-confirm-transfer");

    const person = (this.workspace && this.workspace.person) || {};
    const detected = (material && material.person_name_detected) || person.dominant_name || "";
    const isWholeMismatch = Boolean(person.whole_folder_mismatch);
    const foreignCount = Number(person.foreign_count || 0);

    summaryBox.innerHTML = `
      <div><strong>当前文件夹：</strong>${escapeHtml(person.folder_name || person.expected_name || this.currentPersonId)}</div>
      <div><strong>当前材料：</strong>${escapeHtml((material && material.standard_title) || "未命名")}（检出姓名：<strong>${escapeHtml(detected || "未识别")}</strong>）</div>
    `;

    this._transferCtx = {
      batch_id: batchId,
      source_person_id: this.currentPersonId,
      material_id: material ? material.material_id : null,
      page_id: pageItem && pageItem.page_id ? pageItem.page_id : null,
      is_whole_mismatch: isWholeMismatch,
    };

    if (isWholeMismatch || foreignCount > 1) {
      allRow.classList.remove("hidden");
      allChk.checked = isWholeMismatch;
      allLabel.textContent = isWholeMismatch
        ? `将该卷全部异人页（共 ${this.flatPages.length} 页）一并划转给目标人员`
        : `将该卷全部 ${foreignCount} 处异人标记页一并划转给目标人员`;
    } else {
      allRow.classList.add("hidden");
      allChk.checked = false;
    }

    sel.innerHTML = `<option value="">正在加载本批次人员列表...</option>`;
    confirmBtn.disabled = true;
    modal.classList.remove("hidden");

    try {
      const qs = new URLSearchParams({ filter: "all", page: "1", page_size: "500" });
      const data = await apiFetch(`/api/batches/${encodeURIComponent(batchId)}/persons?${qs}`);
      const allPersons = (data.items || data.persons || []).filter((p) => p.person_id !== this.currentPersonId);
      if (!allPersons.length) {
        sel.innerHTML = `<option value="">（当前批次无其他可转入人员）</option>`;
        confirmBtn.disabled = true;
        return;
      }

      // 智能匹配：优先 expected_name === detected，其次文件夹名包含 detected
      let matchedId = "";
      if (detected) {
        const exact = allPersons.find((p) => p.expected_name === detected || p.folder_name === detected);
        const fuzzy = exact || allPersons.find((p) => (p.folder_name || "").includes(detected) || (p.expected_name || "").includes(detected));
        if (fuzzy) matchedId = fuzzy.person_id;
      }

      sel.innerHTML = allPersons.map((p) => {
        const label = p.folder_name || p.expected_name || p.person_id;
        const isMatch = p.person_id === matchedId;
        return `<option value="${escapeHtml(p.person_id)}"${isMatch ? " selected" : ""}>${escapeHtml(label)}（${p.page_count ?? 0}页）${isMatch ? " ★ 姓名匹配" : ""}</option>`;
      }).join("");
      confirmBtn.disabled = false;
    } catch (err) {
      sel.innerHTML = `<option value="">加载失败：${escapeHtml(err.message)}</option>`;
      toast(`加载目标人员失败：${err.message}`, "error");
    }
  }

  async submitTransferModal() {
    if (!this._transferCtx) return;
    const targetPersonId = document.getElementById("transfer-target-person").value;
    if (!targetPersonId) {
      toast("请选择目标人员", "warn");
      return;
    }
    const transferAll = document.getElementById("transfer-all-foreign").checked;
    const body = {
      batch_id: this._transferCtx.batch_id,
      source_person_id: this._transferCtx.source_person_id,
      target_person_id: targetPersonId,
      transfer_all_foreign: transferAll,
    };
    if (!transferAll) {
      if (this._transferCtx.material_id) body.material_id = this._transferCtx.material_id;
      if (this._transferCtx.page_id) body.page_id = this._transferCtx.page_id;
    }

    const btn = document.getElementById("btn-confirm-transfer");
    btn.disabled = true;
    try {
      const res = await apiFetch("/api/materials/transfer", { method: "POST", body });
      document.getElementById("modal-transfer-person").classList.add("hidden");
      toast(
        res.message || `划转成功：已转移 ${res.transferred_materials ?? 0} 份 / ${res.transferred_pages ?? 0} 页（原图未改动）`,
        "info",
        5000
      );
      await this.loadPersons({ keepCurrent: true });
      await this.reloadCurrentPerson();
    } catch (err) {
      toast(`划转失败：${err.message}`, "error");
    } finally {
      btn.disabled = false;
    }
  }

  // ==================== 人工微调 API 操作 ====================
  async reorderPages(pageIds, targetMaterialId, anchorPageId, position) {
    try {
      await apiFetch("/api/materials/reorder", {
        method: "POST",
        body: {
          person_id: this.currentPersonId,
          page_ids: pageIds,
          target_material_id: targetMaterialId,
          anchor_page_id: anchorPageId,
          position,
        },
      });
      toast(`已移动 ${pageIds.length} 页`, "info");
      await this.reloadCurrentPerson(pageIds[0]);
    } catch (err) {
      toast(`排页失败：${err.message}`, "error");
    }
  }

  async splitSelected() {
    const pids = Array.from(this.selectedPageIds);
    if (!pids.length) {
      toast("请先选中要拆出新份的页面", "warn");
      return;
    }
    try {
      await apiFetch("/api/materials/split", {
        method: "POST",
        body: { person_id: this.currentPersonId, page_ids: pids },
      });
      toast(`已将 ${pids.length} 页拆分为新份`, "info");
      await this.reloadCurrentPerson(pids[0]);
    } catch (err) {
      toast(`拆份失败：${err.message}`, "error");
    }
  }

  async mergeSelected() {
    const mids = Array.from(this.selectedMaterialIds);
    if (mids.length < 2) {
      toast("请按 Ctrl 或开启「多选开关」至少选中 2 份再合份", "warn");
      return;
    }
    try {
      await apiFetch("/api/materials/merge", {
        method: "POST",
        body: { person_id: this.currentPersonId, material_ids: mids },
      });
      toast(`已合并 ${mids.length} 份`, "info");
      this.selectedMaterialIds.clear();
      await this.reloadCurrentPerson();
    } catch (err) {
      toast(`合份失败：${err.message}`, "error");
    }
  }

  async quickSetCategory(catNo) {
    const mids = this.selectedMaterialIds.size
      ? Array.from(this.selectedMaterialIds)
      : this.findMaterialIdsOfSelectedPages();
    if (!mids.length) return;
    try {
      for (const mid of mids) {
        await apiFetch(`/api/materials/${encodeURIComponent(mid)}`, {
          method: "PATCH",
          body: { category_no: catNo, needs_review: 0 },
        });
      }
      this.expandedCats.add(this.normalizeCatNo(catNo));
      toast(`已改归第 ${catNo} 类（${mids.length} 份）`, "info");
      await this.reloadCurrentPerson(this.currentPageId);
    } catch (err) {
      toast(`改类失败：${err.message}`, "error");
    }
  }

  async patchMaterial(mid, body) {
    try {
      await apiFetch(`/api/materials/${encodeURIComponent(mid)}`, { method: "PATCH", body });
      toast("已更新材料属性", "info");
      await this.reloadCurrentPerson(this.currentPageId);
    } catch (err) {
      toast(`更新失败：${err.message}`, "error");
    }
  }

  async setLock(mid, level) {
    try {
      await apiFetch(`/api/materials/${encodeURIComponent(mid)}/lock`, {
        method: "POST",
        body: { manual_lock: level },
      });
      toast(level >= 2 ? "已设为红锁（完全锁定）" : level === 1 ? "已设为黄锁" : "已解锁", "info");
      await this.reloadCurrentPerson(this.currentPageId);
    } catch (err) {
      toast(`锁定操作失败：${err.message}`, "error");
    }
  }

  async toggleLockSelected() {
    const mids = this.selectedMaterialIds.size
      ? Array.from(this.selectedMaterialIds)
      : this.findMaterialIdsOfSelectedPages();
    if (!mids.length) return;
    const mat = this.materials.find((m) => m.material_id === mids[0]);
    const next = mat && Number(mat.manual_lock || 0) >= 2 ? 0 : 2;
    await this.setLock(mids[0], next);
  }

  async excludeSelected() {
    const mids = this.selectedMaterialIds.size
      ? Array.from(this.selectedMaterialIds)
      : this.findMaterialIdsOfSelectedPages();
    if (!mids.length) {
      toast("请先选中要移入剔除隔离池的份或页", "warn");
      return;
    }
    try {
      for (const mid of mids) {
        await apiFetch(`/api/materials/${encodeURIComponent(mid)}/exclude`, {
          method: "POST",
          body: { reason: "人工复核剔除" },
        });
      }
      toast(`已移入剔除隔离池（${mids.length} 份）`, "info");
      this.selectedMaterialIds.clear();
      this.selectedPageIds.clear();
      await this.reloadCurrentPerson();
      await this.loadPersons({ keepCurrent: true });
    } catch (err) {
      toast(`剔除失败：${err.message}`, "error");
    }
  }

  async excludeForeignItem(material, pageId) {
    if (!material || !material.material_id) return;
    try {
      const pages = material.pages || [];
      let targetMid = material.material_id;
      // 若多页份中仅夹串了后续页，先拆出再单独移入隔离池
      if (pages.length > 1 && pages[0].page_id !== pageId) {
        const splitRes = await apiFetch("/api/materials/split", {
          method: "POST",
          body: { person_id: this.currentPersonId, page_ids: [String(pageId)] },
        });
        if (splitRes && splitRes.right && splitRes.right.material_id) {
          targetMid = splitRes.right.material_id;
        }
      }
      await apiFetch(`/api/materials/${encodeURIComponent(targetMid)}/exclude`, {
        method: "POST",
        body: { reason: "异人串页移出隔离池" },
      });
      await apiFetch(`/api/pages/${encodeURIComponent(pageId)}/confirm-foreign`, {
        method: "POST",
        body: { confirmed: true, batch_id: this.app.currentBatchId },
      });
      toast("已将异人串页移入剔除隔离池", "info");
      await this.reloadCurrentPerson();
      await this.loadPersons({ keepCurrent: true });
    } catch (err) {
      toast(`移出失败：${err.message}`, "error");
    }
  }

  async restoreMaterial(mid) {
    try {
      await apiFetch(`/api/materials/${encodeURIComponent(mid)}/restore`, { method: "POST" });
      toast("已从剔除隔离池恢复至正式归档区", "info");
      await this.reloadCurrentPerson();
    } catch (err) {
      toast(`恢复失败：${err.message}`, "error");
    }
  }

  findMaterialIdsOfSelectedPages() {
    const set = new Set();
    for (const p of this.flatPages) {
      if (this.selectedPageIds.has(p.page_id) && p.material) set.add(p.material.material_id);
    }
    return Array.from(set);
  }

  openEditModalForSelected() {
    const mids = this.selectedMaterialIds.size
      ? Array.from(this.selectedMaterialIds)
      : this.findMaterialIdsOfSelectedPages();
    if (!mids.length) {
      toast("请先选中一份材料", "warn");
      return;
    }
    const mat = this.materials.find((m) => m.material_id === mids[0]);
    if (!mat) return;
    this._editingMid = mat.material_id;
    document.getElementById("edit-cat-no").value = String(mat.category_no || 10);
    this.refreshSubcatOptions(Number(mat.category_no || 10), mat.sub_category || "");
    document.getElementById("edit-archive-code").value = mat.archive_code || "";
    document.getElementById("edit-doc-date").value = mat.document_date || "";
    document.getElementById("edit-title").value = mat.standard_title || "";
    document.getElementById("edit-follow-status").value = mat.follow_status || "none";
    document.getElementById("edit-lock-level").value = String(mat.manual_lock || 0);
    document.getElementById("modal-edit-material").classList.remove("hidden");
  }

  async submitEditModal() {
    if (!this._editingMid) return;
    const body = {
      category_no: parseInt(document.getElementById("edit-cat-no").value, 10),
      sub_category: document.getElementById("edit-sub-cat").value || null,
      archive_code: document.getElementById("edit-archive-code").value.trim() || null,
      document_date: document.getElementById("edit-doc-date").value.trim() || null,
      standard_title: document.getElementById("edit-title").value.trim(),
      follow_status: document.getElementById("edit-follow-status").value,
      manual_lock: parseInt(document.getElementById("edit-lock-level").value, 10) || 0,
      needs_review: 0,
    };
    document.getElementById("modal-edit-material").classList.add("hidden");
    await this.patchMaterial(this._editingMid, body);
  }
}
