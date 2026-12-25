/* SCM Data Viewer — Vanilla JS Client (XSS-safe DOM rendering, zero dependencies) */
"use strict";

(() => {
  const THEME_KEY = "scm_viewer_theme";
  const COL_VIS_PREFIX = "scm_viewer_cols_v1_";

  const OPERATOR_LABELS = {
    eq: "=",
    neq: "≠",
    contains: "contains",
    gt: ">",
    gte: "≥",
    lt: "<",
    lte: "≤",
    between: "between",
    is_null: "is empty",
    not_null: "not empty",
  };

  const state = {
    authEnabled: false,
    authenticated: false,
    username: null,
    tables: [],
    tableMap: {},
    facetsCache: {},

    activeView: "overview", // "overview" | tableName
    page: 1,
    pageSize: 50,
    sortBy: null,
    sortDir: null,
    q: "",
    filters: [], // [{ id, column, op, value }]
    includeJoins: false,
    exactCount: false,
    cursorMode: false,
    cursorHistory: [], // stack of previous after_id values (undefined for first chunk)
    currentAfterId: null,
    nextCursor: null,
    lastResult: null,
    filterSeq: 1,

    visibleCols: {}, // { tableName: Set<string> }
    drawerHistory: [], // [{ table, pk }]
    abortController: null,
    searchTimer: null,
  };

  // DOM helpers (always safe, never inject raw DB strings with innerHTML)
  const $ = (id) => document.getElementById(id);

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [key, val] of Object.entries(attrs)) {
      if (val === undefined || val === null || val === false) continue;
      if (key === "class") node.className = val;
      else if (key === "text") node.textContent = val;
      else if (key.startsWith("on") && typeof val === "function") {
        node.addEventListener(key.slice(2).toLowerCase(), val);
      } else if (val === true) {
        node.setAttribute(key, "");
      } else {
        node.setAttribute(key, String(val));
      }
    }
    for (const child of children) {
      if (child === null || child === undefined || child === false) continue;
      node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    }
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  // Formatters
  const intFmt = new Intl.NumberFormat("en-US");
  const moneyFmt = new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  const compactMoneyFmt = new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    notation: "compact",
    maximumFractionDigits: 2,
  });

  function formatInt(n) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
    return intFmt.format(Number(n));
  }

  function formatMoney(n) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
    return moneyFmt.format(Number(n));
  }

  function formatPercent(n) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
    return `${(Number(n) * 100).toFixed(1)}%`;
  }

  function isSafeHttpUrl(raw) {
    if (!raw || typeof raw !== "string") return false;
    try {
      const u = new URL(raw);
      return u.protocol === "https:" || u.protocol === "http:";
    } catch {
      return false;
    }
  }

  function statusPillClass(val, hint) {
    const s = String(val || "").toUpperCase();
    if (hint === "boolean") {
      return val ? "pill pill-danger" : "pill pill-success";
    }
    if (hint === "delivery_status") {
      if (s.includes("LATE")) return "pill pill-danger";
      if (s.includes("ADVANCE")) return "pill pill-success";
      if (s.includes("ON TIME")) return "pill pill-info";
      if (s.includes("CANCELED")) return "pill pill-warning";
    }
    if (hint === "order_status") {
      if (s === "COMPLETE" || s === "CLOSED") return "pill pill-success";
      if (s === "CANCELED" || s === "SUSPECTED_FRAUD") return "pill pill-danger";
      if (s.includes("PENDING") || s === "ON_HOLD") return "pill pill-warning";
      if (s === "PROCESSING" || s === "PAYMENT_REVIEW") return "pill pill-info";
    }
    return "pill";
  }

  function renderCellContent(col, value, row) {
    if (value === null || value === undefined || value === "") {
      return el("span", { text: "null" });
    }

    // Foreign key links (ID or joined label)
    if (col.fk_table && col.fk_column) {
      const targetId = col.is_joined ? row[col.fk_column] : value;
      if (targetId !== null && targetId !== undefined) {
        return el("button", {
          type: "button",
          class: col.is_joined ? "fk-link text-link" : "fk-link",
          title: `Inspect ${col.fk_table} #${targetId}`,
          text: String(value),
          onClick: (ev) => {
            ev.stopPropagation();
            openDetail(col.fk_table, targetId, { resetHistory: true });
          },
        });
      }
    }

    switch (col.format_hint) {
      case "currency": {
        const cls =
          col.name === "benefit_per_order" || col.name === "order_profit_per_order"
            ? Number(value) < 0
              ? "profit-neg"
              : Number(value) > 0
                ? "profit-pos"
                : ""
            : "";
        return el("span", { class: cls, text: formatMoney(value) });
      }
      case "percent": {
        const cls =
          col.name === "profit_ratio"
            ? Number(value) < 0
              ? "profit-neg"
              : Number(value) > 0
                ? "profit-pos"
                : ""
            : "";
        return el("span", { class: cls, text: formatPercent(value) });
      }
      case "int":
        return document.createTextNode(formatInt(value));
      case "coord":
        return document.createTextNode(Number(value).toFixed(4));
      case "boolean":
        return el("span", {
          class: statusPillClass(value, "boolean"),
          text: value ? "Late risk" : "On time",
        });
      case "order_status":
      case "delivery_status":
      case "badge":
        return el("span", {
          class: statusPillClass(value, col.format_hint),
          text: String(value),
        });
      case "image_url":
        if (isSafeHttpUrl(String(value))) {
          return el("a", {
            href: String(value),
            target: "_blank",
            rel: "noopener noreferrer",
            class: "fk-link text-link",
            text: "Open image",
            onClick: (ev) => ev.stopPropagation(),
          });
        }
        return document.createTextNode(String(value));
      default:
        return document.createTextNode(String(value));
    }
  }

  function isNumericCol(col) {
    return (
      col.data_type === "integer" ||
      col.data_type === "double precision"
    ) && col.format_hint !== "id";
  }

  // Theme
  function applyTheme(theme) {
    const resolved = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", resolved);
    try {
      localStorage.setItem(THEME_KEY, resolved);
    } catch {
      /* ignore storage errors */
    }
    const label = resolved === "dark" ? "Light mode" : "Dark mode";
    $("theme-toggle").textContent = label;
    $("login-theme-toggle").textContent = label;
  }

  function toggleTheme() {
    const current = document.documentElement.getAttribute("data-theme");
    applyTheme(current === "dark" ? "light" : "dark");
  }

  // API client
  function showBanner(message) {
    const banner = $("global-banner");
    if (!message) {
      banner.hidden = true;
      banner.textContent = "";
      return;
    }
    banner.textContent = message;
    banner.hidden = false;
  }

  async function apiFetch(url, options = {}) {
    const res = await fetch(url, {
      credentials: "same-origin",
      headers: {
        Accept: "application/json",
        ...(options.headers || {}),
      },
      ...options,
    });
    if (res.status === 401 && state.authEnabled && !url.startsWith("/api/auth/")) {
      state.authenticated = false;
      state.username = null;
      showLoginScreen();
      throw new Error("Authentication required");
    }
    if (!res.ok) {
      let msg = `Request failed (${res.status})`;
      try {
        const body = await res.json();
        if (body && body.error) msg = body.error;
      } catch {
        /* ignore parse errors */
      }
      throw new Error(msg);
    }
    return res.json();
  }

  // Column visibility persistence
  function getVisibleColsSet(tableSpec) {
    if (state.visibleCols[tableSpec.name]) {
      return state.visibleCols[tableSpec.name];
    }
    const validNames = new Set(tableSpec.columns.map((c) => c.name));
    try {
      const saved = localStorage.getItem(COL_VIS_PREFIX + tableSpec.name);
      if (saved) {
        const parsed = JSON.parse(saved);
        if (Array.isArray(parsed)) {
          const filtered = parsed.filter((n) => validNames.has(n));
          if (filtered.length > 0) {
            state.visibleCols[tableSpec.name] = new Set(filtered);
            return state.visibleCols[tableSpec.name];
          }
        }
      }
    } catch {
      /* ignore */
    }
    const defaults = new Set(
      tableSpec.columns.filter((c) => c.default_visible !== false).map((c) => c.name)
    );
    state.visibleCols[tableSpec.name] = defaults;
    return defaults;
  }

  function saveVisibleCols(tableName) {
    try {
      const set = state.visibleCols[tableName];
      if (set) {
        localStorage.setItem(COL_VIS_PREFIX + tableName, JSON.stringify([...set]));
      }
    } catch {
      /* ignore */
    }
  }

  // URL synchronization
  function serializeFilter(f) {
    if (f.op === "is_null" || f.op === "not_null") {
      return `${f.column}:${f.op}:`;
    }
    return `${f.column}:${f.op}:${f.value}`;
  }

  function isFilterReady(f) {
    if (!f.column || !f.op) return false;
    if (f.op === "is_null" || f.op === "not_null") return true;
    if (f.op === "between") {
      const parts = String(f.value || "").split(",");
      return parts.length === 2 && (parts[0].trim() !== "" || parts[1].trim() !== "");
    }
    return String(f.value ?? "").trim() !== "";
  }

  function syncUrl() {
    const params = new URLSearchParams();
    if (state.activeView !== "overview") {
      params.set("table", state.activeView);
      if (state.page > 1 && !state.cursorMode) params.set("page", String(state.page));
      if (state.pageSize !== 50) params.set("page_size", String(state.pageSize));
      const spec = state.tableMap[state.activeView];
      if (state.sortBy && (!spec || state.sortBy !== spec.default_sort || state.sortDir !== spec.default_sort_dir)) {
        params.set("sort_by", state.sortBy);
        params.set("sort_dir", state.sortDir);
      }
      if (state.q.trim()) params.set("q", state.q.trim());
      if (state.includeJoins) params.set("joins", "1");
      if (state.exactCount) params.set("exact", "1");
      for (const f of state.filters) {
        if (isFilterReady(f)) params.append("filter", serializeFilter(f));
      }
    }
    const qs = params.toString();
    const nextUrl = qs ? `${location.pathname}?${qs}` : location.pathname;
    history.replaceState(null, "", nextUrl);
  }

  function readStateFromUrl() {
    const params = new URLSearchParams(location.search);
    const table = params.get("table");
    if (table && state.tableMap[table]) {
      state.activeView = table;
      const spec = state.tableMap[table];
      const page = parseInt(params.get("page") || "1", 10);
      state.page = Number.isFinite(page) && page >= 1 ? page : 1;
      const ps = parseInt(params.get("page_size") || "50", 10);
      state.pageSize = [25, 50, 100, 200].includes(ps) ? ps : 50;
      const sortBy = params.get("sort_by");
      state.sortBy = sortBy && spec.columns.some((c) => c.name === sortBy) ? sortBy : spec.default_sort;
      const sortDir = (params.get("sort_dir") || "").toLowerCase();
      state.sortDir = sortDir === "asc" || sortDir === "desc" ? sortDir : spec.default_sort_dir;
      state.q = params.get("q") || "";
      state.includeJoins = params.get("joins") === "1" && spec.supports_joins;
      state.exactCount = params.get("exact") === "1";
      state.filters = [];
      for (const raw of params.getAll("filter")) {
        const parts = raw.split(":");
        if (parts.length >= 2 && spec.columns.some((c) => c.name === parts[0])) {
          state.filters.push({
            id: state.filterSeq++,
            column: parts[0],
            op: parts[1],
            value: parts.slice(2).join(":"),
          });
        }
      }
    } else {
      state.activeView = "overview";
    }
  }

  // Screens & Navigation
  function showLoginScreen() {
    $("boot-screen").hidden = true;
    $("app-shell").hidden = true;
    $("login-screen").hidden = false;
    $("login-error").hidden = true;
    $("login-password").value = "";
    $("login-username").focus();
  }

  function showAppShell() {
    $("boot-screen").hidden = true;
    $("login-screen").hidden = true;
    $("app-shell").hidden = false;

    const pill = $("auth-user-pill");
    const logoutBtn = $("logout-btn");
    if (state.authEnabled && state.authenticated) {
      pill.textContent = state.username || "signed in";
      pill.hidden = false;
      logoutBtn.hidden = false;
    } else {
      pill.hidden = true;
      logoutBtn.hidden = true;
    }
  }

  function renderNav() {
    const container = $("nav-tables");
    clear(container);
    for (const t of state.tables) {
      const btn = el(
        "button",
        {
          type: "button",
          class: `nav-item${state.activeView === t.name ? " active" : ""}`,
          "data-view": t.name,
          onClick: () => navigateToTable(t.name),
        },
        [
          el("span", { class: "nav-label", text: t.label }),
          el("span", {
            class: "nav-badge",
            text: (t.count_is_estimate ? "~" : "") + formatInt(t.estimated_rows),
          }),
        ]
      );
      container.appendChild(btn);
    }

    const overviewBtn = document.querySelector('.nav-item[data-view="overview"]');
    if (overviewBtn) {
      overviewBtn.classList.toggle("active", state.activeView === "overview");
    }
  }

  function closeMobileSidebar() {
    $("sidebar").classList.remove("open");
  }

  function navigateToOverview() {
    if (state.abortController) state.abortController.abort();
    closeMobileSidebar();
    closeColumnsPopover();
    state.activeView = "overview";
    showBanner("");
    renderNav();
    syncUrl();
    $("overview-view").hidden = false;
    $("table-view").hidden = true;
    $("page-title").textContent = "Overview";
    $("page-subtitle").textContent = "Supply Chain Management dataset summary";
    clear($("topbar-meta"));
    loadOverview();
  }

  function navigateToTable(tableName, { preserveUrlState = false } = {}) {
    const spec = state.tableMap[tableName];
    if (!spec) return;
    closeMobileSidebar();
    closeColumnsPopover();
    showBanner("");

    state.activeView = tableName;
    if (!preserveUrlState) {
      state.page = 1;
      state.sortBy = spec.default_sort;
      state.sortDir = spec.default_sort_dir;
      state.q = "";
      state.filters = [];
      state.includeJoins = false;
      state.cursorMode = false;
      state.cursorHistory = [];
      state.currentAfterId = null;
      state.nextCursor = null;
    }

    renderNav();
    $("overview-view").hidden = true;
    $("table-view").hidden = false;
    $("page-title").textContent = spec.label;
    $("page-subtitle").textContent = spec.description;

    // Sync controls
    $("search-input").value = state.q;
    $("search-clear").hidden = !state.q;
    $("page-size-select").value = String(state.pageSize);
    $("joins-toggle").checked = state.includeJoins;
    $("joins-toggle").disabled = !spec.supports_joins;
    $("exact-count-toggle").checked = state.exactCount;
    $("cursor-mode-toggle").checked = state.cursorMode;

    renderColumnsPopover(spec);
    renderFiltersBar(spec);
    syncUrl();

    // Load facets lazily for filter dropdowns, then load rows
    ensureFacets(tableName).then(() => {
      if (state.activeView === tableName && state.filters.length > 0) {
        renderFiltersBar(spec);
      }
    });
    loadTableRows();
  }

  // Overview
  async function loadOverview() {
    const kpiGrid = $("kpi-grid");
    const chartsGrid = $("charts-grid");
    clear(kpiGrid);
    clear(chartsGrid);
    kpiGrid.appendChild(el("div", { class: "muted", text: "Loading overview metrics…" }));

    try {
      const data = await apiFetch("/api/overview");
      clear(kpiGrid);
      clear(chartsGrid);

      const { counts, kpis, breakdowns } = data;
      const cards = [
        { label: "Customers", val: formatInt(counts.customers), sub: "Unique customer profiles", table: "customers" },
        { label: "Products", val: formatInt(counts.products), sub: "Catalog SKUs", table: "products" },
        { label: "Orders", val: formatInt(counts.orders), sub: `${kpis.min_order_date.slice(0, 10)} → ${kpis.max_order_date.slice(0, 10)}`, table: "orders" },
        { label: "Order Items", val: formatInt(counts.order_items), sub: `${formatInt(kpis.total_units)} units sold`, table: "order_items" },
        { label: "Gross Sales", val: compactMoneyFmt.format(kpis.total_sales), sub: formatMoney(kpis.total_sales) },
        { label: "Total Profit", val: compactMoneyFmt.format(kpis.total_profit), sub: `Net sales ${compactMoneyFmt.format(kpis.total_net_sales)}` },
        { label: "Late Delivery Risk", val: formatPercent(kpis.late_delivery_rate), sub: `${formatInt(kpis.late_delivery_count)} flagged orders` },
        { label: "Avg Shipping Time", val: `${kpis.avg_real_ship_days} d`, sub: `Scheduled: ${kpis.avg_sched_ship_days} d` },
      ];

      for (const c of cards) {
        const card = el(
          "div",
          {
            class: `kpi-card${c.table ? " clickable" : ""}`,
            onClick: c.table ? () => navigateToTable(c.table) : undefined,
          },
          [
            el("div", { class: "kpi-label", text: c.label }),
            el("div", { class: "kpi-value", text: c.val }),
            el("div", { class: "kpi-sub", text: c.sub }),
          ]
        );
        kpiGrid.appendChild(card);
      }

      // Pure CSS bar charts
      chartsGrid.appendChild(
        buildBarChartCard(
          "Orders by Market",
          breakdowns.markets.map((x) => ({ label: x.label, value: x.count, display: formatInt(x.count) })),
          "alt-1"
        )
      );
      chartsGrid.appendChild(
        buildBarChartCard(
          "Orders by Status",
          breakdowns.order_statuses.map((x) => ({ label: x.label, value: x.count, display: formatInt(x.count) })),
          ""
        )
      );
      chartsGrid.appendChild(
        buildBarChartCard(
          "Delivery Status",
          breakdowns.delivery_statuses.map((x) => ({ label: x.label, value: x.count, display: formatInt(x.count) })),
          "alt-3"
        )
      );
      chartsGrid.appendChild(
        buildBarChartCard(
          "Top 10 Categories by Sales",
          breakdowns.top_categories.map((x) => ({
            label: x.label,
            value: x.sales,
            display: compactMoneyFmt.format(x.sales),
          })),
          "alt-2"
        )
      );
    } catch (err) {
      clear(kpiGrid);
      if (err.message !== "Authentication required") {
        showBanner(`Failed to load overview: ${err.message}`);
      }
    }
  }

  function buildBarChartCard(title, items, colorClass) {
    const SVG_NS = "http://www.w3.org/2000/svg";
    const maxVal = Math.max(1, ...items.map((i) => i.value));
    const list = el("div", { class: "bar-list" });
    for (const item of items) {
      const pct = Math.max(2, (item.value / maxVal) * 100);
      const svg = document.createElementNS(SVG_NS, "svg");
      svg.setAttribute("class", "bar-svg");
      svg.setAttribute("viewBox", "0 0 100 10");
      svg.setAttribute("preserveAspectRatio", "none");
      svg.setAttribute("aria-hidden", "true");
      const rect = document.createElementNS(SVG_NS, "rect");
      rect.setAttribute("x", "0");
      rect.setAttribute("y", "0");
      rect.setAttribute("width", pct.toFixed(1));
      rect.setAttribute("height", "10");
      rect.setAttribute("rx", "2");
      rect.setAttribute("class", colorClass ? `bar-rect ${colorClass}` : "bar-rect");
      svg.appendChild(rect);

      list.appendChild(
        el("div", { class: "bar-row" }, [
          el("div", { class: "bar-name", title: item.label, text: item.label }),
          el("div", { class: "bar-track" }, [svg]),
          el("div", { class: "bar-val", text: item.display }),
        ])
      );
    }
    return el("div", { class: "chart-card" }, [el("h2", { text: title }), list]);
  }

  // Facets
  async function ensureFacets(tableName) {
    if (state.facetsCache[tableName]) return state.facetsCache[tableName];
    const spec = state.tableMap[tableName];
    if (!spec || !spec.facet_columns.length) return {};
    try {
      const data = await apiFetch(`/api/tables/${encodeURIComponent(tableName)}/facets`);
      state.facetsCache[tableName] = data.facets || {};
      return state.facetsCache[tableName];
    } catch {
      return {};
    }
  }

  // Column visibility popover
  function renderColumnsPopover(spec) {
    const list = $("columns-list");
    clear(list);
    const vis = getVisibleColsSet(spec);
    for (const col of spec.columns) {
      const cb = el("input", {
        type: "checkbox",
        checked: vis.has(col.name),
        onChange: () => {
          if (cb.checked) {
            vis.add(col.name);
          } else if (vis.size > 1) {
            vis.delete(col.name);
          } else {
            cb.checked = true;
            return;
          }
          saveVisibleCols(spec.name);
          if (state.lastResult && state.lastResult.table === spec.name) {
            renderDataGrid(state.lastResult);
          }
        },
      });
      list.appendChild(
        el("label", { class: "column-option" }, [cb, document.createTextNode(col.label)])
      );
    }
  }

  function closeColumnsPopover() {
    $("columns-popover").hidden = true;
    $("columns-btn").setAttribute("aria-expanded", "false");
  }

  // Filters UI
  function defaultOpForCol(col) {
    if (col.facet || col.data_type === "boolean") return "eq";
    if (col.data_type === "text") return "contains";
    if (col.data_type === "timestamp") return "between";
    return "gte";
  }

  function renderFiltersBar(spec) {
    const bar = $("filters-bar");
    clear(bar);
    if (!state.filters.length) {
      bar.hidden = true;
      return;
    }
    bar.hidden = false;
    const facets = state.facetsCache[spec.name] || {};

    for (const f of state.filters) {
      const colSpec = spec.columns.find((c) => c.name === f.column) || spec.columns[0];
      const chip = el("div", { class: "filter-chip" });

      // Column selector
      const colSelect = el(
        "select",
        {
          "aria-label": "Filter column",
          onChange: () => {
            f.column = colSelect.value;
            const nextCol = spec.columns.find((c) => c.name === f.column);
            f.op = defaultOpForCol(nextCol);
            f.value = "";
            renderFiltersBar(spec);
          },
        },
        spec.columns.map((c) =>
          el("option", { value: c.name, selected: c.name === colSpec.name, text: c.label })
        )
      );
      chip.appendChild(colSelect);

      // Operator selector
      const opSelect = el(
        "select",
        {
          "aria-label": "Filter operator",
          onChange: () => {
            const prevOp = f.op;
            f.op = opSelect.value;
            if (prevOp === "between" || f.op === "between" || f.op === "is_null" || f.op === "not_null") {
              f.value = "";
            }
            renderFiltersBar(spec);
            if (f.op === "is_null" || f.op === "not_null") {
              resetToFirstPageAndFetch();
            }
          },
        },
        colSpec.operators.map((op) =>
          el("option", { value: op, selected: op === f.op, text: OPERATOR_LABELS[op] || op })
        )
      );
      chip.appendChild(opSelect);

      // Value input(s)
      if (f.op !== "is_null" && f.op !== "not_null") {
        if (colSpec.data_type === "boolean") {
          const boolSel = el(
            "select",
            {
              "aria-label": "Boolean value",
              onChange: () => {
                f.value = boolSel.value;
                resetToFirstPageAndFetch();
              },
            },
            [
              el("option", { value: "", selected: f.value === "", text: "Select…" }),
              el("option", { value: "true", selected: f.value === "true", text: "True (Late risk)" }),
              el("option", { value: "false", selected: f.value === "false", text: "False (On time)" }),
            ]
          );
          chip.appendChild(boolSel);
        } else if ((f.op === "eq" || f.op === "neq") && facets[colSpec.name]?.length) {
          const facetSel = el(
            "select",
            {
              "aria-label": "Filter value",
              onChange: () => {
                f.value = facetSel.value;
                resetToFirstPageAndFetch();
              },
            },
            [
              el("option", { value: "", selected: f.value === "", text: "Select…" }),
              ...facets[colSpec.name].map((opt) =>
                el("option", {
                  value: String(opt.value),
                  selected: String(f.value) === String(opt.value),
                  text: `${opt.value} (${formatInt(opt.count)})`,
                })
              ),
            ]
          );
          chip.appendChild(facetSel);
        } else if (f.op === "between") {
          const [low = "", high = ""] = String(f.value || "").split(",");
          const inputType = colSpec.data_type === "timestamp" ? "date" : "number";
          const lowInput = el("input", {
            type: inputType,
            step: colSpec.data_type === "double precision" ? "any" : undefined,
            placeholder: "Min",
            value: low,
            onChange: () => {
              f.value = `${lowInput.value},${highInput.value}`;
              if (lowInput.value || highInput.value) resetToFirstPageAndFetch();
            },
          });
          const highInput = el("input", {
            type: inputType,
            step: colSpec.data_type === "double precision" ? "any" : undefined,
            placeholder: "Max",
            value: high,
            onChange: () => {
              f.value = `${lowInput.value},${highInput.value}`;
              if (lowInput.value || highInput.value) resetToFirstPageAndFetch();
            },
          });
          chip.appendChild(lowInput);
          chip.appendChild(el("span", { class: "muted", text: "to" }));
          chip.appendChild(highInput);
        } else {
          const inputType =
            colSpec.data_type === "timestamp"
              ? "date"
              : colSpec.data_type === "integer" || colSpec.data_type === "double precision"
                ? "number"
                : "text";
          const valInput = el("input", {
            type: inputType,
            step: colSpec.data_type === "double precision" ? "any" : undefined,
            placeholder: "Value…",
            value: f.value,
            onKeydown: (ev) => {
              if (ev.key === "Enter") {
                f.value = valInput.value;
                resetToFirstPageAndFetch();
              }
            },
            onChange: () => {
              f.value = valInput.value;
              resetToFirstPageAndFetch();
            },
          });
          chip.appendChild(valInput);
        }
      }

      chip.appendChild(
        el("button", {
          type: "button",
          class: "filter-remove",
          title: "Remove filter",
          "aria-label": "Remove filter",
          text: "×",
          onClick: () => {
            state.filters = state.filters.filter((x) => x.id !== f.id);
            renderFiltersBar(spec);
            resetToFirstPageAndFetch();
          },
        })
      );
      bar.appendChild(chip);
    }

    bar.appendChild(
      el("button", {
        type: "button",
        class: "btn btn-ghost btn-sm",
        text: "Clear all",
        onClick: () => {
          state.filters = [];
          renderFiltersBar(spec);
          resetToFirstPageAndFetch();
        },
      })
    );
  }

  function resetToFirstPageAndFetch() {
    state.page = 1;
    state.cursorHistory = [];
    state.currentAfterId = null;
    state.nextCursor = null;
    syncUrl();
    loadTableRows();
  }

  // Fetch & render rows
  function buildQueryParams({ forExport = false } = {}) {
    const params = new URLSearchParams();
    if (!forExport) {
      params.set("page_size", String(state.pageSize));
      if (state.cursorMode && state.currentAfterId !== null) {
        params.set("after_id", String(state.currentAfterId));
      } else if (!state.cursorMode) {
        params.set("page", String(state.page));
      }
      const spec = state.tableMap[state.activeView];
      const hasActiveFilter = state.filters.some(isFilterReady) || Boolean(state.q.trim());
      const wantExact = state.exactCount || hasActiveFilter || (spec && spec.estimated_rows < 5000);
      params.set("include_total", wantExact ? "true" : "false");
    }
    if (state.sortBy) params.set("sort_by", state.sortBy);
    if (state.sortDir) params.set("sort_dir", state.sortDir);
    if (state.q.trim()) params.set("q", state.q.trim());
    if (state.includeJoins) params.set("include_joins", "true");
    for (const f of state.filters) {
      if (isFilterReady(f)) params.append("filter", serializeFilter(f));
    }
    return params;
  }

  async function loadTableRows() {
    const tableName = state.activeView;
    const spec = state.tableMap[tableName];
    if (!spec) return;

    if (state.abortController) state.abortController.abort();
    const ac = new AbortController();
    state.abortController = ac;

    // Cursor mode requires sorting by PK
    if (state.cursorMode && state.sortBy !== spec.pk) {
      state.cursorMode = false;
      state.cursorHistory = [];
      state.currentAfterId = null;
      $("cursor-mode-toggle").checked = false;
    }

    $("table-loading").hidden = false;
    showBanner("");

    const params = buildQueryParams();
    try {
      const data = await apiFetch(
        `/api/tables/${encodeURIComponent(tableName)}/rows?${params.toString()}`,
        { signal: ac.signal }
      );
      if (ac.signal.aborted || state.activeView !== tableName) return;

      state.lastResult = data;
      state.nextCursor = data.next_cursor;
      renderDataGrid(data);
      renderPagination(data, spec);
    } catch (err) {
      if (err.name === "AbortError") return;
      if (err.message !== "Authentication required") {
        showBanner(err.message);
      }
    } finally {
      if (state.abortController === ac) {
        $("table-loading").hidden = true;
      }
    }
  }

  function renderDataGrid(data) {
    const spec = state.tableMap[data.table];
    const vis = getVisibleColsSet(spec);
    const displayCols = data.columns.filter((c) => c.is_joined || vis.has(c.name));

    const thead = $("table-head");
    const tbody = $("table-body");
    clear(thead);
    clear(tbody);

    // Header row
    const headRow = el("tr");
    for (const col of displayCols) {
      const isSorted = state.sortBy === col.name;
      const thClasses = [];
      if (col.sortable) thClasses.push("sortable");
      if (col.is_joined) thClasses.push("joined-col");
      if (isNumericCol(col)) thClasses.push("num");

      const children = [document.createTextNode(col.label)];
      if (col.sortable && isSorted) {
        children.push(
          el("span", {
            class: "sort-indicator",
            text: state.sortDir === "asc" ? "▲" : "▼",
          })
        );
      }
      headRow.appendChild(
        el(
          "th",
          {
            class: thClasses.join(" "),
            title: col.is_joined
              ? `Joined label (${col.label})`
              : col.sortable
                ? `Sort by ${col.label}`
                : col.label,
            onClick: col.sortable
              ? () => {
                  if (state.sortBy === col.name) {
                    state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
                  } else {
                    state.sortBy = col.name;
                    state.sortDir = col.data_type === "timestamp" || col.format_hint === "currency" ? "desc" : "asc";
                  }
                  resetToFirstPageAndFetch();
                }
              : undefined,
          },
          children
        )
      );
    }
    thead.appendChild(headRow);

    // Rows
    if (!data.rows.length) {
      $("table-empty").hidden = false;
      return;
    }
    $("table-empty").hidden = true;

    for (const row of data.rows) {
      const tr = el("tr", {
        onClick: () => openDetail(data.table, row[spec.pk], { resetHistory: true }),
      });
      for (const col of displayCols) {
        const val = row[col.name];
        const tdClasses = [];
        if (isNumericCol(col) || col.format_hint === "id") tdClasses.push("num");
        if (val === null || val === undefined || val === "") tdClasses.push("null-cell");

        const td = el("td", {
          class: tdClasses.join(" "),
          title: val !== null && val !== undefined ? String(val) : "",
        });
        td.appendChild(renderCellContent(col, val, row));
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
  }

  function renderPagination(data, spec) {
    const info = $("pagination-info");
    clear(info);

    const activeFilterCount = state.filters.filter(isFilterReady).length;
    const totalStr = data.total !== null && data.total !== undefined
      ? `${data.total_is_estimate ? "~" : ""}${formatInt(data.total)}`
      : "—";

    if (state.cursorMode) {
      info.appendChild(
        el("span", {
          text: `Showing ${formatInt(data.rows.length)} rows (cursor mode) of ${totalStr}`,
        })
      );
    } else {
      const startRow = data.rows.length ? (data.page - 1) * data.page_size + 1 : 0;
      const endRow = data.rows.length ? startRow + data.rows.length - 1 : 0;
      info.appendChild(
        el("span", {
          text: data.rows.length
            ? `Showing ${formatInt(startRow)}–${formatInt(endRow)} of ${totalStr}`
            : `0 of ${totalStr}`,
        })
      );
    }

    if (activeFilterCount > 0) {
      info.appendChild(
        el("span", { class: "meta-pill", text: `${activeFilterCount} filter${activeFilterCount === 1 ? "" : "s"}` })
      );
    }
    info.appendChild(el("span", { class: "meta-pill", text: `${data.elapsed_ms} ms` }));

    const topMeta = $("topbar-meta");
    clear(topMeta);
    topMeta.appendChild(el("span", { class: "meta-pill", text: `${totalStr} rows` }));
    topMeta.appendChild(el("span", { class: "meta-pill", text: `${data.elapsed_ms} ms` }));

    // Controls
    const totalPages =
      data.total !== null && data.total !== undefined
        ? Math.max(1, Math.ceil(data.total / data.page_size))
        : 1;

    const canCursor = state.sortBy === spec.pk;
    $("cursor-toggle-wrap").hidden = !canCursor;

    if (state.cursorMode) {
      $("page-first").disabled = state.cursorHistory.length === 0;
      $("page-prev").disabled = state.cursorHistory.length === 0;
      $("page-next").disabled = !data.has_more || data.next_cursor === null;
      $("page-last").disabled = true;
      $("page-jump-wrap").hidden = true;
    } else {
      $("page-jump-wrap").hidden = false;
      $("page-first").disabled = data.page <= 1;
      $("page-prev").disabled = data.page <= 1;
      $("page-next").disabled = !data.has_more;
      $("page-last").disabled = data.page >= totalPages || data.total_is_estimate;
      $("page-input").value = String(data.page);
      $("page-input").max = String(totalPages);
      $("page-total-label").textContent = `of ${data.total_is_estimate ? "~" : ""}${formatInt(totalPages)}`;
    }
  }

  // Record Detail Drawer
  function closeDetailDrawer() {
    $("detail-drawer").hidden = true;
    $("drawer-backdrop").hidden = true;
    state.drawerHistory = [];
  }

  async function openDetail(tableName, pk, { resetHistory = false, pushHistory = true } = {}) {
    const drawer = $("detail-drawer");
    const backdrop = $("drawer-backdrop");
    const body = $("drawer-body");

    if (resetHistory) {
      state.drawerHistory = [{ table: tableName, pk }];
    } else if (pushHistory) {
      state.drawerHistory.push({ table: tableName, pk });
    }

    $("drawer-back").hidden = state.drawerHistory.length <= 1;
    $("drawer-kicker").textContent = tableName;
    $("drawer-title").textContent = `#${pk}`;
    clear(body);
    body.appendChild(el("div", { class: "muted", text: "Loading record details…" }));
    drawer.hidden = false;
    backdrop.hidden = false;

    try {
      const data = await apiFetch(`/api/tables/${encodeURIComponent(tableName)}/rows/${encodeURIComponent(pk)}`);
      renderDetailContent(data);
    } catch (err) {
      clear(body);
      body.appendChild(el("div", { class: "alert alert-error", text: err.message }));
    }
  }

  function renderKvGrid(tableSpec, record) {
    const grid = el("div", { class: "kv-grid" });
    for (const col of tableSpec.columns) {
      const val = record[col.name];
      const valNode = el("div", {
        class: "kv-val",
        title: val !== null && val !== undefined ? String(val) : "",
      });
      if (col.fk_table && val !== null && val !== undefined) {
        valNode.appendChild(
          el("button", {
            type: "button",
            class: "fk-link",
            text: `${val} →`,
            onClick: () => openDetail(col.fk_table, val),
          })
        );
      } else if (col.format_hint === "image_url" && isSafeHttpUrl(String(val || ""))) {
        valNode.appendChild(
          el("a", {
            href: String(val),
            target: "_blank",
            rel: "noopener noreferrer",
            text: String(val),
          })
        );
      } else {
        valNode.appendChild(renderCellContent(col, val, record));
      }

      grid.appendChild(
        el("div", { class: "kv-item" }, [
          el("div", { class: "kv-key", text: col.label }),
          valNode,
        ])
      );
    }
    return grid;
  }

  function renderSummaryTiles(tiles) {
    const grid = el("div", { class: "detail-summary-grid" });
    for (const t of tiles) {
      grid.appendChild(
        el("div", { class: "summary-tile" }, [
          el("div", { class: "summary-tile-label", text: t.label }),
          el("div", { class: "summary-tile-val", text: t.value }),
        ])
      );
    }
    return grid;
  }

  function renderMiniTable(headers, rows, onRowClick) {
    const table = el("table", { class: "mini-table" });
    const thead = el("thead");
    thead.appendChild(
      el(
        "tr",
        {},
        headers.map((h) => el("th", { class: h.num ? "num" : "", text: h.label }))
      )
    );
    table.appendChild(thead);

    const tbody = el("tbody");
    for (const row of rows) {
      const tr = el(
        "tr",
        {
          class: onRowClick ? "clickable-row" : "",
          onClick: onRowClick ? () => onRowClick(row) : undefined,
        },
        headers.map((h) => {
          const td = el("td", { class: h.num ? "num" : "" });
          const content = h.render ? h.render(row) : document.createTextNode(row[h.key] ?? "—");
          td.appendChild(content);
          return td;
        })
      );
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    return el("div", { class: "mini-table-wrap" }, [table]);
  }

  function renderDetailContent(data) {
    const { table, record, related } = data;
    const spec = state.tableMap[table];
    const body = $("drawer-body");
    clear(body);

    $("drawer-kicker").textContent = spec ? spec.label : table;
    if (table === "customers") {
      $("drawer-title").textContent = `${record.first_name || ""} ${record.last_name || ""}`.trim() || `Customer #${record.customer_id}`;
    } else if (table === "products") {
      $("drawer-title").textContent = record.product_name || `Product #${record.product_id}`;
    } else if (table === "orders") {
      $("drawer-title").textContent = `Order #${record.order_id}`;
    } else {
      $("drawer-title").textContent = `Order Item #${record.order_item_id}`;
    }

    // Product image preview with graceful fallback
    if (table === "products" && record.product_image && isSafeHttpUrl(record.product_image)) {
      const preview = el("div", { class: "product-preview" });
      const img = el("img", {
        src: record.product_image,
        alt: record.product_name || "Product image",
        loading: "lazy",
        referrerpolicy: "no-referrer",
      });
      img.addEventListener("error", () => {
        img.remove();
      });
      preview.appendChild(img);
      preview.appendChild(
        el("div", {}, [
          el("div", { class: "fw-600 mb-4", text: "Product Image URL" }),
          el("a", {
            href: record.product_image,
            target: "_blank",
            rel: "noopener noreferrer",
            class: "fk-link text-link",
            text: record.product_image,
          }),
        ])
      );
      body.appendChild(preview);
    }

    // Table-specific summary KPIs
    if (table === "customers" && related.summary) {
      const s = related.summary;
      body.appendChild(
        el("section", { class: "detail-section" }, [
          el("h3", { text: "Lifetime Summary" }),
          renderSummaryTiles([
            { label: "Orders", value: formatInt(s.order_count) },
            { label: "Late Risk Orders", value: formatInt(s.late_orders) },
            { label: "Total Sales", value: formatMoney(s.total_sales) },
            { label: "Total Profit", value: formatMoney(s.total_profit) },
          ]),
        ])
      );
    } else if (table === "products" && related.summary) {
      const s = related.summary;
      body.appendChild(
        el("section", { class: "detail-section" }, [
          el("h3", { text: "Sales Summary" }),
          renderSummaryTiles([
            { label: "Line Items", value: formatInt(s.order_item_count) },
            { label: "Units Sold", value: formatInt(s.units_sold) },
            { label: "Total Sales", value: formatMoney(s.total_sales) },
            { label: "Total Profit", value: formatMoney(s.total_profit) },
            { label: "Avg Discount", value: formatPercent(s.avg_discount_rate) },
          ]),
        ])
      );
    } else if (table === "orders" && related.summary) {
      const s = related.summary;
      body.appendChild(
        el("section", { class: "detail-section" }, [
          el("h3", { text: "Order Totals" }),
          renderSummaryTiles([
            { label: "Line Items", value: formatInt(s.item_count) },
            { label: "Total Units", value: formatInt(s.total_units) },
            { label: "Gross Sales", value: formatMoney(s.total_sales) },
            { label: "Net Total", value: formatMoney(s.total_net) },
            { label: "Total Profit", value: formatMoney(s.total_profit) },
          ]),
        ])
      );
    }

    // Main record fields
    if (spec) {
      body.appendChild(
        el("section", { class: "detail-section" }, [
          el("h3", { text: "Record Fields" }),
          renderKvGrid(spec, record),
        ])
      );
    }

    // Linked records
    if (table === "customers" && related.recent_orders?.length) {
      body.appendChild(
        el("section", { class: "detail-section" }, [
          el("h3", { text: `Recent Orders (${related.recent_orders.length})` }),
          renderMiniTable(
            [
              { label: "Order ID", render: (r) => el("span", { class: "fk-link", text: `#${r.order_id}` }) },
              { label: "Date", key: "order_date" },
              { label: "Status", render: (r) => el("span", { class: statusPillClass(r.order_status, "order_status"), text: r.order_status }) },
              { label: "Delivery", key: "delivery_status" },
              { label: "Items", key: "item_count", num: true },
              { label: "Total", render: (r) => document.createTextNode(formatMoney(r.order_total)), num: true },
            ],
            related.recent_orders,
            (r) => openDetail("orders", r.order_id)
          ),
        ])
      );
    }

    if (table === "products" && related.recent_order_items?.length) {
      body.appendChild(
        el("section", { class: "detail-section" }, [
          el("h3", { text: `Recent Order Items (${related.recent_order_items.length})` }),
          renderMiniTable(
            [
              { label: "Item ID", render: (r) => el("span", { class: "fk-link", text: `#${r.order_item_id}` }) },
              { label: "Order", render: (r) => el("button", { type: "button", class: "fk-link", text: `#${r.order_id}`, onClick: (ev) => { ev.stopPropagation(); openDetail("orders", r.order_id); } }) },
              { label: "Date", key: "order_date" },
              { label: "Qty", key: "quantity", num: true },
              { label: "Total", render: (r) => document.createTextNode(formatMoney(r.item_total)), num: true },
            ],
            related.recent_order_items,
            (r) => openDetail("order_items", r.order_item_id)
          ),
        ])
      );
    }

    if (table === "orders") {
      if (related.customer) {
        const c = related.customer;
        body.appendChild(
          el("section", { class: "detail-section" }, [
            el("h3", { text: "Customer" }),
            el("div", { class: "product-preview preview-between" }, [
              el("div", {}, [
                el("div", { class: "fw-700", text: `${c.first_name || ""} ${c.last_name || ""}`.trim() }),
                el("div", { class: "muted", text: `${c.segment} · ${c.city}, ${c.state}, ${c.country}` }),
              ]),
              el("button", {
                type: "button",
                class: "btn btn-secondary btn-sm",
                text: `View #${c.customer_id}`,
                onClick: () => openDetail("customers", c.customer_id),
              }),
            ]),
          ])
        );
      }
      if (related.order_items?.length) {
        body.appendChild(
          el("section", { class: "detail-section" }, [
            el("h3", { text: `Line Items (${related.order_items.length})` }),
            renderMiniTable(
              [
                { label: "Item", render: (r) => el("span", { class: "fk-link", text: `#${r.order_item_id}` }) },
                { label: "Product", render: (r) => el("button", { type: "button", class: "fk-link text-link", text: r.product_name, onClick: (ev) => { ev.stopPropagation(); openDetail("products", r.product_id); } }) },
                { label: "Qty", key: "quantity", num: true },
                { label: "Sales", render: (r) => document.createTextNode(formatMoney(r.sales)), num: true },
                { label: "Benefit", render: (r) => el("span", { class: r.benefit_per_order < 0 ? "profit-neg" : "profit-pos", text: formatMoney(r.benefit_per_order) }), num: true },
              ],
              related.order_items,
              (r) => openDetail("order_items", r.order_item_id)
            ),
          ])
        );
      }
    }

    if (table === "order_items") {
      const links = [];
      if (related.order) {
        links.push({
          title: `Order #${related.order.order_id}`,
          meta: `${related.order.order_date} · ${related.order.order_status} · ${related.order.delivery_status}`,
          onClick: () => openDetail("orders", related.order.order_id),
        });
      }
      if (related.product) {
        links.push({
          title: related.product.product_name,
          meta: `${related.product.category_name} · ${related.product.department_name} · ${formatMoney(related.product.product_price)}`,
          onClick: () => openDetail("products", related.product.product_id),
        });
      }
      if (related.customer) {
        links.push({
          title: `${related.customer.first_name || ""} ${related.customer.last_name || ""}`.trim(),
          meta: `${related.customer.segment} · ${related.customer.city}, ${related.customer.country}`,
          onClick: () => openDetail("customers", related.customer.customer_id),
        });
      }
      if (links.length) {
        body.appendChild(
          el("section", { class: "detail-section" }, [
            el("h3", { text: "Related Records" }),
            ...links.map((lk) =>
              el("div", { class: "product-preview preview-between preview-spacer" }, [
                el("div", {}, [
                  el("div", { class: "fw-600", text: lk.title }),
                  el("div", { class: "muted", text: lk.meta }),
                ]),
                el("button", {
                  type: "button",
                  class: "btn btn-secondary btn-sm",
                  text: "Inspect",
                  onClick: lk.onClick,
                }),
              ])
            ),
          ])
        );
      }
    }
  }

  // Export CSV
  function triggerCsvExport() {
    if (state.activeView === "overview") return;
    const params = buildQueryParams({ forExport: true });
    const url = `/api/tables/${encodeURIComponent(state.activeView)}/export.csv?${params.toString()}`;
    const a = document.createElement("a");
    a.href = url;
    a.download = `${state.activeView}_export.csv`;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  // Bootstrap after auth is satisfied
  async function initAuthenticatedApp() {
    try {
      const [healthRes, tablesRes] = await Promise.all([
        apiFetch("/api/health").catch(() => null),
        apiFetch("/api/tables"),
      ]);
      if (healthRes && healthRes.database === "connected") {
        const dbEl = $("db-status");
        dbEl.textContent = `PostgreSQL ${healthRes.postgres_version || ""}`.trim();
        dbEl.classList.remove("error");
      } else {
        const dbEl = $("db-status");
        dbEl.textContent = "DB disconnected";
        dbEl.classList.add("error");
      }

      state.tables = tablesRes.tables || [];
      state.tableMap = {};
      for (const t of state.tables) {
        state.tableMap[t.name] = t;
      }

      showAppShell();
      readStateFromUrl();
      renderNav();

      if (state.activeView === "overview") {
        navigateToOverview();
      } else {
        navigateToTable(state.activeView, { preserveUrlState: true });
      }
    } catch (err) {
      if (err.message !== "Authentication required") {
        showAppShell();
        showBanner(`Startup error: ${err.message}`);
      }
    }
  }

  async function boot() {
    let savedTheme = "light";
    try {
      savedTheme = localStorage.getItem(THEME_KEY) || "light";
    } catch {
      /* ignore */
    }
    applyTheme(savedTheme);

    try {
      const status = await apiFetch("/api/auth/status");
      state.authEnabled = Boolean(status.auth_enabled);
      state.authenticated = Boolean(status.authenticated);
      state.username = status.username || null;

      if (state.authEnabled && !state.authenticated) {
        showLoginScreen();
      } else {
        await initAuthenticatedApp();
      }
    } catch (err) {
      $("boot-screen").hidden = true;
      showAppShell();
      showBanner(`Unable to contact server: ${err.message}`);
    }
  }

  // Event wiring
  function bindEvents() {
    $("theme-toggle").addEventListener("click", toggleTheme);
    $("login-theme-toggle").addEventListener("click", toggleTheme);

    $("menu-toggle").addEventListener("click", () => $("sidebar").classList.add("open"));
    $("sidebar-close").addEventListener("click", closeMobileSidebar);

    document.querySelector('.nav-item[data-view="overview"]').addEventListener("click", navigateToOverview);

    // Login form
    $("login-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const errBox = $("login-error");
      const btn = $("login-submit");
      errBox.hidden = true;
      btn.disabled = true;
      try {
        const res = await apiFetch("/api/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            username: $("login-username").value.trim(),
            password: $("login-password").value,
          }),
        });
        state.authenticated = Boolean(res.authenticated);
        state.username = res.username || null;
        await initAuthenticatedApp();
      } catch (err) {
        errBox.textContent = err.message;
        errBox.hidden = false;
      } finally {
        btn.disabled = false;
      }
    });

    // Logout
    $("logout-btn").addEventListener("click", async () => {
      try {
        await apiFetch("/api/auth/logout", { method: "POST" });
      } catch {
        /* ignore */
      }
      state.authenticated = false;
      state.username = null;
      closeDetailDrawer();
      showLoginScreen();
    });

    // Search (300ms debounce)
    const searchInput = $("search-input");
    searchInput.addEventListener("input", () => {
      $("search-clear").hidden = !searchInput.value;
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(() => {
        state.q = searchInput.value;
        resetToFirstPageAndFetch();
      }, 300);
    });
    $("search-clear").addEventListener("click", () => {
      searchInput.value = "";
      $("search-clear").hidden = true;
      state.q = "";
      resetToFirstPageAndFetch();
      searchInput.focus();
    });

    // Add filter
    $("add-filter-btn").addEventListener("click", async () => {
      const spec = state.tableMap[state.activeView];
      if (!spec) return;
      await ensureFacets(spec.name);
      const firstFacet = spec.columns.find((c) => c.facet) || spec.columns[0];
      state.filters.push({
        id: state.filterSeq++,
        column: firstFacet.name,
        op: defaultOpForCol(firstFacet),
        value: "",
      });
      renderFiltersBar(spec);
    });

    // Columns popover
    $("columns-btn").addEventListener("click", (ev) => {
      ev.stopPropagation();
      const pop = $("columns-popover");
      const open = pop.hidden;
      pop.hidden = !open;
      $("columns-btn").setAttribute("aria-expanded", String(open));
    });
    $("columns-popover").addEventListener("click", (ev) => ev.stopPropagation());
    document.addEventListener("click", closeColumnsPopover);
    $("columns-reset").addEventListener("click", () => {
      const spec = state.tableMap[state.activeView];
      if (!spec) return;
      state.visibleCols[spec.name] = new Set(
        spec.columns.filter((c) => c.default_visible !== false).map((c) => c.name)
      );
      saveVisibleCols(spec.name);
      renderColumnsPopover(spec);
      if (state.lastResult) renderDataGrid(state.lastResult);
    });

    // Toggles
    $("joins-toggle").addEventListener("change", () => {
      state.includeJoins = $("joins-toggle").checked;
      syncUrl();
      loadTableRows();
    });
    $("exact-count-toggle").addEventListener("change", () => {
      state.exactCount = $("exact-count-toggle").checked;
      syncUrl();
      loadTableRows();
    });
    $("cursor-mode-toggle").addEventListener("change", () => {
      state.cursorMode = $("cursor-mode-toggle").checked;
      state.page = 1;
      state.cursorHistory = [];
      state.currentAfterId = null;
      state.nextCursor = null;
      syncUrl();
      loadTableRows();
    });

    // Page size & export
    $("page-size-select").addEventListener("change", () => {
      state.pageSize = parseInt($("page-size-select").value, 10) || 50;
      resetToFirstPageAndFetch();
    });
    $("export-btn").addEventListener("click", triggerCsvExport);
    $("empty-clear-btn").addEventListener("click", () => {
      state.q = "";
      state.filters = [];
      $("search-input").value = "";
      $("search-clear").hidden = true;
      const spec = state.tableMap[state.activeView];
      if (spec) renderFiltersBar(spec);
      resetToFirstPageAndFetch();
    });

    // Pagination buttons
    $("page-first").addEventListener("click", () => {
      if (state.cursorMode) {
        state.cursorHistory = [];
        state.currentAfterId = null;
        loadTableRows();
      } else {
        state.page = 1;
        syncUrl();
        loadTableRows();
      }
    });
    $("page-prev").addEventListener("click", () => {
      if (state.cursorMode) {
        if (!state.cursorHistory.length) return;
        state.currentAfterId = state.cursorHistory.pop();
        loadTableRows();
      } else if (state.page > 1) {
        state.page -= 1;
        syncUrl();
        loadTableRows();
      }
    });
    $("page-next").addEventListener("click", () => {
      if (state.cursorMode) {
        if (state.nextCursor === null || !state.lastResult?.has_more) return;
        state.cursorHistory.push(state.currentAfterId);
        state.currentAfterId = state.nextCursor;
        loadTableRows();
      } else if (state.lastResult?.has_more) {
        state.page += 1;
        syncUrl();
        loadTableRows();
      }
    });
    $("page-last").addEventListener("click", () => {
      if (state.cursorMode || !state.lastResult || state.lastResult.total === null) return;
      const totalPages = Math.max(1, Math.ceil(state.lastResult.total / state.pageSize));
      state.page = totalPages;
      syncUrl();
      loadTableRows();
    });
    $("page-input").addEventListener("change", () => {
      const target = parseInt($("page-input").value, 10);
      if (!Number.isFinite(target) || target < 1) return;
      state.page = target;
      syncUrl();
      loadTableRows();
    });

    // Drawer
    $("drawer-close").addEventListener("click", closeDetailDrawer);
    $("drawer-backdrop").addEventListener("click", closeDetailDrawer);
    $("drawer-back").addEventListener("click", () => {
      if (state.drawerHistory.length <= 1) return;
      state.drawerHistory.pop();
      const prev = state.drawerHistory[state.drawerHistory.length - 1];
      openDetail(prev.table, prev.pk, { pushHistory: false });
    });

    // Keyboard shortcuts
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        if (!$("detail-drawer").hidden) {
          closeDetailDrawer();
          return;
        }
        if (!$("columns-popover").hidden) {
          closeColumnsPopover();
          return;
        }
        closeMobileSidebar();
        return;
      }

      const tag = (ev.target && ev.target.tagName) || "";
      const isTyping = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || ev.target?.isContentEditable;
      if (isTyping || $("app-shell").hidden) return;

      if (ev.key === "/" && state.activeView !== "overview") {
        ev.preventDefault();
        $("search-input").focus();
      } else if (ev.key === "[" && state.activeView !== "overview") {
        $("page-prev").click();
      } else if (ev.key === "]" && state.activeView !== "overview") {
        $("page-next").click();
      }
    });
  }

  bindEvents();
  boot();
})();
