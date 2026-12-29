import { apiFetch, toast, escapeHtml, CAT_COLORS, CAT_NAMES } from "./api.js";

const ALL_CATS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10];

export class RulesView {
  constructor(app) {
    this.app = app;
    this.rulesData = null;
    this.rawYaml = "";
    this.bindEvents();
  }

  bindEvents() {
    ["rule-num-default", "rule-num-sub", "rule-num-three", "rule-num-three-cats"].forEach((id) => {
      document.getElementById(id).addEventListener("input", () => this.updateNumberPreview());
    });
    document.getElementById("btn-rules-validate").addEventListener("click", () => this.validateRules());
    document.getElementById("btn-rules-save").addEventListener("click", () => this.saveRules(false));
    document.getElementById("btn-rules-save-recompute").addEventListener("click", () => this.saveRules(true));
    document.getElementById("btn-rules-rollback").addEventListener("click", () => this.rollbackRules());
    document.getElementById("btn-toggle-raw-yaml").addEventListener("click", () => {
      document.getElementById("rule-raw-yaml").classList.toggle("hidden");
    });
    const expBtn = document.getElementById("btn-subcat-expand-all");
    if (expBtn) {
      expBtn.addEventListener("click", () => {
        document.querySelectorAll("#subcat-editor .subcat-accordion").forEach((d) => { d.open = true; });
      });
    }
    const colBtn = document.getElementById("btn-subcat-collapse-all");
    if (colBtn) {
      colBtn.addEventListener("click", () => {
        document.querySelectorAll("#subcat-editor .subcat-accordion").forEach((d) => { d.open = false; });
      });
    }
  }

  async loadRules() {
    try {
      const data = await apiFetch("/api/rules/current");
      this.rulesData = data.rules || {};
      this.rawYaml = data.yaml_text || "";
      this.populateForm(this.rulesData, this.rawYaml);
      if (this.app.views.review && typeof this.app.views.review.setRulesSubcats === "function") {
        this.app.views.review.setRulesSubcats(this.rulesData.subcategories || {});
      }
      await this.loadHistory();
    } catch (err) {
      toast(`加载规则配置失败：${err.message}`, "error");
    }
  }

  async loadHistory() {
    try {
      const data = await apiFetch("/api/rules/history");
      const sel = document.getElementById("rules-history-select");
      const items = data.history || [];
      sel.innerHTML = `<option value="">历史快照回滚（${items.length}）...</option>` +
        items.map((h) => `<option value="${escapeHtml(h.filename)}">${escapeHtml(h.label || h.filename)}</option>`).join("");
    } catch {
      // 忽略
    }
  }

  populateForm(r, yamlText) {
    const num = r.numbering || {};
    document.getElementById("rule-num-default").value = num.default_format || "{cat}-{seq}";
    document.getElementById("rule-num-sub").value = num.sub_category_format || "{cat}-{sub_idx}-{seq}";
    document.getElementById("rule-num-three").value = num.three_level_format || "{cat}-{seq}-{page_seq}";
    document.getElementById("rule-num-three-cats").value = (num.three_level_categories || []).join(", ");
    document.getElementById("rule-respect-lock").checked = num.respect_manual_lock !== false;

    const dp = r.date_policy || {};
    document.getElementById("rule-multi-date").value = dp.multi_date_priority || "final_approval_then_latest";
    document.getElementById("rule-missing-date").value = dp.missing_date_position || "end_and_flag";
    const anchors = dp.category_10_anchors || {};
    document.getElementById("rule-cat10-first").value = (anchors.pin_first || []).join(", ");
    document.getElementById("rule-cat10-last").value = (anchors.pin_last || []).join(", ");

    const po = r.priority_overrides || {};
    document.getElementById("rule-two-char-whitelist").value = (po.two_char_whitelist || []).join(", ");

    const ex = r.exclude_rules || {};
    const dropLines = (ex.drop_by_title || []).map((it) => `${it.word} | ${it.reason || "业务口径剔除"}`);
    document.getElementById("rule-drop-titles").value = dropLines.join("\n");

    this.renderSubcats(r.subcategories || {});
    document.getElementById("rule-raw-yaml").value = yamlText || "";
    this.updateNumberPreview();
  }

  renderSubcats(subcats) {
    const wrap = document.getElementById("subcat-editor");
    // 保留当前已手动展开的大类状态，初次加载默认全部折叠
    const openSet = new Set();
    wrap.querySelectorAll(".subcat-accordion[open]").forEach((d) => openSet.add(Number(d.dataset.cat)));

    wrap.innerHTML = ALL_CATS.map((catNo) => {
      const map = subcats[catNo] || subcats[String(catNo)] || {};
      const entries = Object.entries(map);
      const count = entries.length;
      const color = CAT_COLORS[catNo] || "#3aa76d";
      const rows = entries.map(([code, obj]) => `
        <div class="subcat-row" data-cat="${catNo}">
          <input type="text" class="sub-code" value="${escapeHtml(code)}" placeholder="${catNo}-1" title="子目编码，如 ${catNo}-1" />
          <input type="text" class="sub-name" value="${escapeHtml(obj.name || "")}" placeholder="子目名称" />
          <input type="text" class="sub-kw" value="${escapeHtml((obj.keywords || []).join(", "))}" placeholder="匹配关键词，逗号分隔" />
          <button type="button" class="btn btn-xs btn-danger btn-del-sub">删</button>
        </div>
      `).join("");
      const badgeCls = count > 0 ? "has" : "empty";
      const badgeTxt = count > 0 ? `已配 ${count} 个子目` : "未配子目";
      const openAttr = openSet.has(catNo) ? " open" : "";

      return `
        <details class="subcat-accordion" data-cat="${catNo}" style="--cat-color:${color}"${openAttr}>
          <summary>
            <span class="subcat-sum-left">
              <span class="subcat-sum-dot"></span>
              <span>第 ${catNo} 类 · ${escapeHtml(CAT_NAMES[catNo] || "")}</span>
            </span>
            <span class="subcat-sum-badge ${badgeCls}" id="subcat-badge-${catNo}">${badgeTxt}</span>
          </summary>
          <div class="subcat-acc-body" id="subcat-col-${catNo}">
            <div class="subcat-rows">${rows}</div>
            <div class="subcat-empty-tip ${count > 0 ? "hidden" : ""}" id="subcat-empty-${catNo}">
              当前大类未配置二级子目，归档时直接按默认两级编号（如 ${catNo}-1）处理。
            </div>
            <div class="subcat-add-wrap">
              <button type="button" class="btn btn-sm btn-add-subcat-inner" data-cat="${catNo}">+ 新增第 ${catNo} 类子目</button>
            </div>
          </div>
        </details>
      `;
    }).join("");

    wrap.querySelectorAll(".btn-del-sub").forEach((btn) => {
      btn.addEventListener("click", () => {
        const row = btn.closest(".subcat-row");
        const catNo = Number(row.dataset.cat);
        row.remove();
        this.refreshCatBadge(catNo);
      });
    });

    wrap.querySelectorAll(".btn-add-subcat-inner").forEach((btn) => {
      btn.addEventListener("click", () => {
        const catNo = Number(btn.dataset.cat);
        this.addSubcatRow(catNo);
      });
    });
  }

  refreshCatBadge(catNo) {
    const box = document.querySelector(`#subcat-col-${catNo} .subcat-rows`);
    const badge = document.getElementById(`subcat-badge-${catNo}`);
    const emptyTip = document.getElementById(`subcat-empty-${catNo}`);
    const count = box ? box.querySelectorAll(".subcat-row").length : 0;
    if (badge) {
      badge.textContent = count > 0 ? `已配 ${count} 个子目` : "未配子目";
      badge.classList.toggle("has", count > 0);
      badge.classList.toggle("empty", count === 0);
    }
    if (emptyTip) {
      emptyTip.classList.toggle("hidden", count > 0);
    }
  }

  addSubcatRow(catNo) {
    const acc = document.querySelector(`#subcat-editor .subcat-accordion[data-cat="${catNo}"]`);
    if (acc) acc.open = true;
    const box = document.querySelector(`#subcat-col-${catNo} .subcat-rows`);
    if (!box) return;
    // 自动计算不冲突的下一个子目序号
    const existingNums = Array.from(box.querySelectorAll(".sub-code"))
      .map((el) => {
        const m = el.value.trim().match(new RegExp(`^${catNo}-(\\d+)$`));
        return m ? parseInt(m[1], 10) : 0;
      });
    const nextIdx = (existingNums.length ? Math.max(...existingNums) : 0) + 1;

    const div = document.createElement("div");
    div.className = "subcat-row";
    div.dataset.cat = String(catNo);
    div.innerHTML = `
      <input type="text" class="sub-code" value="${catNo}-${nextIdx}" placeholder="${catNo}-${nextIdx}" title="子目编码，如 ${catNo}-${nextIdx}" />
      <input type="text" class="sub-name" value="" placeholder="子目名称" />
      <input type="text" class="sub-kw" value="" placeholder="匹配关键词，逗号分隔" />
      <button type="button" class="btn btn-xs btn-danger btn-del-sub">删</button>
    `;
    div.querySelector(".btn-del-sub").addEventListener("click", () => {
      div.remove();
      this.refreshCatBadge(catNo);
    });
    box.appendChild(div);
    this.refreshCatBadge(catNo);
    const nameInput = div.querySelector(".sub-name");
    if (nameInput) nameInput.focus();
  }

  updateNumberPreview() {
    const fmtDef = document.getElementById("rule-num-default").value || "{cat}-{seq}";
    const fmtSub = document.getElementById("rule-num-sub").value || "{cat}-{sub_idx}-{seq}";
    const fmtThree = document.getElementById("rule-num-three").value || "{cat}-{seq}-{page_seq}";
    const ex1 = fmtDef.replace("{cat}", "6").replace("{seq}", "1");
    const ex2 = fmtSub.replace("{cat}", "4").replace("{sub_idx}", "1").replace("{seq}", "1");
    const ex3 = fmtThree.replace("{cat}", "6").replace("{seq}", "1").replace("{page_seq}", "1");
    document.getElementById("rule-num-preview").textContent = `${ex1}  |  ${ex2}  |  ${ex3}`;
  }

  collectRulesObject() {
    const r = JSON.parse(JSON.stringify(this.rulesData || {}));
    const splitList = (str) => str.split(/[，,]/).map((s) => s.trim()).filter(Boolean);

    r.numbering = Object.assign({}, r.numbering, {
      default_format: document.getElementById("rule-num-default").value.trim() || "{cat}-{seq}",
      sub_category_format: document.getElementById("rule-num-sub").value.trim() || "{cat}-{sub_idx}-{seq}",
      three_level_format: document.getElementById("rule-num-three").value.trim() || "{cat}-{seq}-{page_seq}",
      three_level_categories: splitList(document.getElementById("rule-num-three-cats").value)
        .map((n) => parseInt(n, 10)).filter((n) => !Number.isNaN(n)),
      respect_manual_lock: document.getElementById("rule-respect-lock").checked,
    });

    r.date_policy = Object.assign({}, r.date_policy, {
      multi_date_priority: document.getElementById("rule-multi-date").value,
      missing_date_position: document.getElementById("rule-missing-date").value,
      category_10_anchors: {
        pin_first: splitList(document.getElementById("rule-cat10-first").value),
        pin_last: splitList(document.getElementById("rule-cat10-last").value),
      },
    });

    r.priority_overrides = Object.assign({}, r.priority_overrides, {
      two_char_whitelist: splitList(document.getElementById("rule-two-char-whitelist").value),
    });

    const dropLines = document.getElementById("rule-drop-titles").value
      .split(/\r?\n/)
      .map((ln) => ln.trim())
      .filter(Boolean)
      .map((ln) => {
        const [word, ...rest] = ln.split("|");
        return { word: (word || "").trim(), reason: rest.join("|").trim() || "按本单位口径剔除" };
      })
      .filter((it) => it.word);

    r.exclude_rules = Object.assign({}, r.exclude_rules, { drop_by_title: dropLines });

    // 完整收集 1–10 类配置（仅保留非空大类，保持 YAML 整洁）
    const subcats = {};
    ALL_CATS.forEach((catNo) => {
      const m = {};
      document.querySelectorAll(`#subcat-col-${catNo} .subcat-row`).forEach((row) => {
        const code = row.querySelector(".sub-code").value.trim();
        const name = row.querySelector(".sub-name").value.trim();
        const kws = splitList(row.querySelector(".sub-kw").value);
        if (code && name) m[code] = { name, keywords: kws };
      });
      if (Object.keys(m).length > 0) {
        subcats[catNo] = m;
      }
    });
    r.subcategories = subcats;
    return r;
  }

  async validateRules() {
    try {
      const res = await apiFetch("/api/rules/validate", {
        method: "POST",
        body: { rules: this.collectRulesObject() },
      });
      toast(res.valid ? "规则校验通过 ✓" : `校验发现问题：${(res.errors || []).join("; ")}`, res.valid ? "info" : "warn");
    } catch (err) {
      toast(`校验失败：${err.message}`, "error");
    }
  }

  async saveRules(recompute) {
    try {
      const rulesObj = this.collectRulesObject();
      const saveRes = await apiFetch("/api/rules/current", {
        method: "PUT",
        body: { rules: rulesObj, note: recompute ? "Web 热更新并重算" : "Web 热更新保存" },
      });
      this.rulesData = saveRes.rules || rulesObj;
      if (saveRes.yaml_text) {
        document.getElementById("rule-raw-yaml").value = saveRes.yaml_text;
      }
      // 同步通知主复核工作台刷新动态子目
      if (this.app.views.review && typeof this.app.views.review.setRulesSubcats === "function") {
        this.app.views.review.setRulesSubcats(this.rulesData.subcategories || {});
      }
      this.renderSubcats(this.rulesData.subcategories || {});
      await this.loadHistory();
      toast(`规则已保存（备份：${saveRes.backup_file || "已生成"}）`, "info");

      if (recompute) {
        if (!this.app.currentBatchId) {
          toast("规则已保存；当前未选中批次，暂跳过重算。", "warn");
          return;
        }
        const rec = await apiFetch(`/api/rules/recompute/${encodeURIComponent(this.app.currentBatchId)}`, {
          method: "POST",
          body: {},
        });
        toast(`重算完成！重排 ${rec.updated_materials ?? 0} 份，保护锁定 ${rec.skipped_locked ?? 0} 份（耗时 ${rec.elapsed_ms ?? 0} ms）`, "info", 5000);
        if (this.app.views.review) this.app.views.review.reloadCurrentPerson();
      }
    } catch (err) {
      toast(`保存/重算失败：${err.message}`, "error");
    }
  }

  async rollbackRules() {
    const filename = document.getElementById("rules-history-select").value;
    if (!filename) {
      toast("请先在下拉框中选择要回滚的历史快照", "warn");
      return;
    }
    try {
      await apiFetch("/api/rules/rollback", { method: "POST", body: { filename } });
      toast(`已回滚到历史版本：${filename}`, "info");
      await this.loadRules();
    } catch (err) {
      toast(`回滚失败：${err.message}`, "error");
    }
  }
}
