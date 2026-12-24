"use strict";

/*
 * Seller FIFO Analytics Frontend
 * - Strict XSS defense: DOM elements are built exclusively with createElement / textContent
 *   (no raw HTML string injection with user or API values).
 * - Exact money formatting directly from Decimal string values returned by the server.
 */

const state = {
  dashboard: null,
  dateFrom: "",
  dateTo: "",
  mpFilter: "",
  searchQuery: "",
  activeTab: "analytics",
  expandedSales: new Set(),
  batchMode: "existing",
  confirmAction: null,
  formKeys: { batch: "", sale: "" },
};

/* ---------- Pure DOM & Formatting Helpers ---------- */

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") {
      node.className = v;
    } else if (k === "text") {
      node.textContent = String(v);
    } else if (k.startsWith("data-")) {
      node.setAttribute(k, String(v));
    } else if (k === "style") {
      // CSSOM is allowed by CSP "style-src 'self'", unlike an inline style attribute.
      node.style.cssText = String(v);
    } else {
      node.setAttribute(k, String(v));
    }
  }
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

function svgEl(tag, attrs = {}) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== null && v !== undefined) {
      node.setAttribute(k, String(v));
    }
  }
  return node;
}

function clearNode(node) {
  while (node.firstChild) {
    node.removeChild(node.firstChild);
  }
}

/**
 * Format canonical decimal string (e.g. "7200.00" or "-150.50") into Russian display format
 * strictly via string manipulation to avoid floating-point rounding artifacts.
 */
function formatMoney(rawStr, { showCurrency = true, showSign = false } = {}) {
  const str = String(rawStr ?? "0.00").trim();
  const isNeg = str.startsWith("-");
  const abs = isNeg ? str.slice(1) : str;
  const parts = abs.split(".");
  const intPart = parts[0] || "0";
  const decPart = (parts[1] || "00").padEnd(2, "0").slice(0, 2);

  const grouped = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, "\u00a0");
  const sign = isNeg ? "−" : (showSign && (intPart !== "0" || decPart !== "00") ? "+" : "");
  const formatted = decPart === "00" ? `${sign}${grouped}` : `${sign}${grouped}.${decPart}`;
  return showCurrency ? `${formatted}\u00a0₽` : formatted;
}

function formatDateRu(isoDate) {
  if (!isoDate || isoDate.length !== 10) return String(isoDate || "");
  const [y, m, d] = isoDate.split("-");
  return `${d}.${m}.${y}`;
}

function formatShortDateRu(isoDate) {
  if (!isoDate || isoDate.length !== 10) return String(isoDate || "");
  const [, m, d] = isoDate.split("-");
  return `${d}.${m}`;
}

function formatPercent(rawStr) {
  const s = String(rawStr ?? "0.00").trim();
  return `${s}%`;
}

function moneyStrToCentsBigInt(rawStr) {
  const cleaned = String(rawStr ?? "0")
    .trim()
    .replace(/\u00a0/g, "")
    .replace(/\s+/g, "")
    .replace(",", ".");
  if (!cleaned) return 0n;
  const neg = cleaned.startsWith("-");
  const abs = neg ? cleaned.slice(1) : cleaned;
  if (!/^\d+(\.\d+)?$/.test(abs)) return null;
  const [iPart, fPart = ""] = abs.split(".");
  const padded = (fPart + "000").slice(0, 3);
  let cents = BigInt(iPart) * 100n + BigInt(padded.slice(0, 2));
  if (Number(padded[2]) >= 5) {
    cents += 1n; // ROUND_HALF_UP
  }
  return neg ? -cents : cents;
}

function centsBigIntToMoneyStr(cents) {
  const neg = cents < 0n;
  const abs = neg ? -cents : cents;
  const iPart = abs / 100n;
  const fPart = String(abs % 100n).padStart(2, "0");
  return `${neg ? "-" : ""}${iPart}.${fPart}`;
}

function parseNumericPercent(rawStr) {
  const n = Number(String(rawStr ?? "0").replace(",", "."));
  return Number.isFinite(n) ? n : 0;
}

/* ---------- API & Notifications ---------- */

function showToast(message, type = "info") {
  const container = document.getElementById("toast-container");
  const toast = el("div", { class: `toast toast-${type}`, text: message });
  container.appendChild(toast);
  window.setTimeout(() => {
    toast.remove();
  }, 4200);
}

/**
 * One key per opened form: the server recognises a repeated submit and does not create a duplicate.
 * getRandomValues (unlike randomUUID) also works over plain http in a local network.
 */
function newIdempotencyKey() {
  return [...window.crypto.getRandomValues(new Uint8Array(16))]
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

async function apiRequest(url, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  let res;
  try {
    res = await fetch(url, { ...options, headers });
  } catch {
    const hint = headers["Idempotency-Key"] ? " Отправьте эту же форму ещё раз: дубль не появится." : "";
    throw new Error(`Нет ответа от сервера.${hint}`);
  }
  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  if (!res.ok) {
    let msg = "Ошибка выполнения запроса.";
    if (data && data.detail) {
      if (typeof data.detail === "string") {
        msg = data.detail;
      } else if (Array.isArray(data.detail) && data.detail.length > 0) {
        msg = data.detail.map((item) => item.msg || String(item)).join("; ");
      }
    }
    const err = new Error(msg);
    err.status = res.status;
    throw err;
  }
  return data;
}

async function loadDashboard() {
  const params = new URLSearchParams();
  if (state.dateFrom) params.set("date_from", state.dateFrom);
  if (state.dateTo) params.set("date_to", state.dateTo);

  const query = params.toString();
  const url = query ? `/api/dashboard?${query}` : "/api/dashboard";
  try {
    const data = await apiRequest(url);
    state.dashboard = data;
    renderAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

/* ---------- Rendering ---------- */

function renderAll() {
  const d = state.dashboard;
  if (!d) return;

  renderKpi(d.kpi, d.reconciliation);
  renderDailyChart(d.daily_series);
  renderMarketplaces(d.marketplaces);
  renderSalesTable(d.sales);
  renderInventoryTab(d.stock_summary, d.batches);
  renderProductsTab(d.products);
  renderReconciliationTab(d.reconciliation);
  populateProductSelects(d.stock_summary);

  document.getElementById("count-batches").textContent = String(d.batches.length);
  document.getElementById("count-products").textContent = String(d.products.length);
}

function renderKpi(kpi, recon) {
  document.getElementById("kpi-revenue").textContent = formatMoney(kpi.revenue);
  document.getElementById("kpi-sales-count").textContent = `${kpi.sales_count} ${pluralize(kpi.sales_count, "продажа", "продажи", "продаж")}`;
  document.getElementById("kpi-units-sold").textContent = `Продано: ${kpi.units_sold} шт.`;

  document.getElementById("kpi-cogs").textContent = formatMoney(kpi.cogs);
  document.getElementById("kpi-cogs-share").textContent = formatPercent(kpi.cogs_share_percent);

  document.getElementById("kpi-expenses").textContent = formatMoney(kpi.expenses);
  document.getElementById("kpi-exp-share").textContent = formatPercent(kpi.expenses_share_percent);
  document.getElementById("kpi-exp-breakdown").textContent =
    `Ком. ${formatMoney(kpi.commission, { showCurrency: false })} · ` +
    `Лог. ${formatMoney(kpi.logistics, { showCurrency: false })} · ` +
    `Рек. ${formatMoney(kpi.ads, { showCurrency: false })}`;

  const profitEl = document.getElementById("kpi-profit");
  const isNeg = String(kpi.profit).startsWith("-");
  profitEl.textContent = formatMoney(kpi.profit);
  profitEl.className = `kpi-value ${isNeg ? "kpi-value-loss" : "kpi-value-profit"}`;

  const marginEl = document.getElementById("kpi-margin");
  marginEl.textContent = formatPercent(kpi.margin_percent);
  const marginNum = Math.max(0, Math.min(100, Math.abs(parseNumericPercent(kpi.margin_percent))));
  const barEl = document.getElementById("kpi-margin-bar");
  barEl.style.width = `${marginNum}%`;
  barEl.className = `progress-fill ${isNeg ? "progress-rose" : "progress-emerald"}`;

  document.getElementById("kpi-stock-value").textContent = formatMoney(kpi.stock_value);
  document.getElementById("kpi-stock-units").textContent = `Всего на складе: ${kpi.stock_units} шт.`;

  const balEl = document.getElementById("balance-badge");
  const balanced = Boolean(recon && recon.value_balanced && recon.units_balanced);
  balEl.textContent = balanced ? "Баланс FIFO сходится" : "Внимание: расхождение";
  balEl.className = `balance-badge ${balanced ? "balance-ok" : "balance-err"}`;
}

function renderDailyChart(series) {
  const container = document.getElementById("daily-chart-container");
  clearNode(container);

  if (!series || series.length === 0) {
    container.appendChild(el("div", { class: "empty-state", text: "Нет данных для графика за выбранный период." }));
    return;
  }

  const W = 640;
  const H = 170; // keep equal to .chart-svg height in styles.css so axis text is not scaled down
  const padL = 56;
  const padR = 16;
  const padT = 10;
  const padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const parsed = series.map((item) => ({
    ...item,
    revVal: Number(item.revenue) || 0,
    cogsVal: Number(item.cogs) || 0,
    profitVal: Number(item.profit) || 0,
  }));

  const maxAbs = Math.max(
    100,
    ...parsed.flatMap((d) => [d.revVal, d.cogsVal, Math.max(0, d.profitVal)])
  );
  const niceMax = Math.ceil(maxAbs / 500) * 500;

  const svg = svgEl("svg", {
    class: "chart-svg",
    viewBox: `0 0 ${W} ${H}`,
    role: "img",
    "aria-label": "График динамики продаж по дням",
  });

  // Gridlines
  const steps = 4;
  for (let i = 0; i <= steps; i++) {
    const val = (niceMax / steps) * i;
    const y = padT + plotH - (val / niceMax) * plotH;
    svg.appendChild(svgEl("line", { class: "chart-grid-line", x1: padL, y1: y, x2: W - padR, y2: y }));
    const label = svgEl("text", {
      class: "chart-axis-text",
      x: padL - 8,
      y: y + 4,
      "text-anchor": "end",
    });
    label.textContent = val >= 1000 ? `${(val / 1000).toFixed(val % 1000 === 0 ? 0 : 1)}k` : String(Math.round(val));
    svg.appendChild(label);
  }

  const slotW = plotW / parsed.length;
  const barW = Math.min(26, Math.max(10, (slotW - 22) / 3));
  const groupW = barW * 3 + 8;

  parsed.forEach((d, idx) => {
    const cx = padL + idx * slotW + slotW / 2;
    const startX = cx - groupW / 2;

    const bars = [
      { x: startX, val: d.revVal, color: "var(--primary)" },
      { x: startX + barW + 4, val: d.cogsVal, color: "var(--slate-bar)" },
      {
        x: startX + (barW + 4) * 2,
        val: Math.max(0, d.profitVal),
        color: d.profitVal < 0 ? "var(--rose)" : "var(--emerald)",
      },
    ];

    bars.forEach((b) => {
      const h = Math.max(b.val > 0 ? 2 : 0, (b.val / niceMax) * plotH);
      const y = padT + plotH - h;
      const rect = svgEl("rect", {
        class: "chart-bar",
        x: b.x.toFixed(1),
        y: y.toFixed(1),
        width: barW.toFixed(1),
        height: h.toFixed(1),
        rx: 4,
        fill: b.color,
      });
      rect.addEventListener("mouseenter", (e) => showChartTooltip(e, d));
      rect.addEventListener("mousemove", (e) => positionTooltip(e));
      rect.addEventListener("mouseleave", hideChartTooltip);
      svg.appendChild(rect);
    });

    const dateLabel = svgEl("text", {
      class: "chart-axis-text",
      x: cx.toFixed(1),
      y: H - 8,
      "text-anchor": "middle",
    });
    dateLabel.textContent = formatShortDateRu(d.date);
    svg.appendChild(dateLabel);
  });

  container.appendChild(svg);
}

function showChartTooltip(event, day) {
  const tip = document.getElementById("chart-tooltip");
  clearNode(tip);
  tip.appendChild(el("div", { style: "font-weight:700;margin-bottom:4px;", text: formatDateRu(day.date) }));
  tip.appendChild(el("div", { text: `Выручка: ${formatMoney(day.revenue)}` }));
  tip.appendChild(el("div", { text: `FIFO: ${formatMoney(day.cogs)}` }));
  tip.appendChild(el("div", { text: `Расходы: ${formatMoney(day.expenses)}` }));
  tip.appendChild(el("div", { text: `Прибыль: ${formatMoney(day.profit)}` }));
  tip.classList.remove("hidden");
  positionTooltip(event);
}

function positionTooltip(event) {
  const tip = document.getElementById("chart-tooltip");
  const x = Math.min(window.innerWidth - 190, event.clientX + 14);
  const y = Math.max(12, event.clientY - 12);
  tip.style.left = `${x}px`;
  tip.style.top = `${y}px`;
}

function hideChartTooltip() {
  document.getElementById("chart-tooltip").classList.add("hidden");
}

function renderMarketplaces(marketplaces) {
  const container = document.getElementById("marketplace-breakdown");
  clearNode(container);

  marketplaces.forEach((mp) => {
    const isOzon = mp.marketplace === "Ozon";
    const share = Math.max(0, Math.min(100, parseNumericPercent(mp.revenue_share_percent)));
    const isNeg = String(mp.profit).startsWith("-");

    const card = el("div", { class: "mp-card" }, [
      el("div", { class: "mp-top" }, [
        el("span", { class: `badge ${isOzon ? "badge-ozon" : "badge-wb"}`, text: mp.marketplace }),
        el("span", { class: "kpi-sub", text: `Доля выручки: ${formatPercent(mp.revenue_share_percent)}` }),
      ]),
      el("div", { class: "progress-track" }, [
        el("div", {
          class: "progress-fill",
          style: `width:${share}%;background:${isOzon ? "var(--ozon)" : "var(--wb)"};`,
        }),
      ]),
      el("div", { class: "mp-metrics" }, [
        el("div", {}, [
          el("div", { class: "mp-metric-label", text: "Выручка" }),
          el("div", { class: "mp-metric-val", text: formatMoney(mp.revenue) }),
        ]),
        el("div", {}, [
          el("div", { class: "mp-metric-label", text: "Прибыль" }),
          el("div", {
            class: `mp-metric-val ${isNeg ? "val-loss" : "val-profit"}`,
            text: formatMoney(mp.profit),
          }),
        ]),
        el("div", {}, [
          el("div", { class: "mp-metric-label", text: "Маржа" }),
          el("div", { class: "mp-metric-val", text: formatPercent(mp.margin_percent) }),
        ]),
      ]),
      el("div", { class: "mp-meta" }, [
        el("span", { text: `FIFO: ${formatMoney(mp.cogs)} · Расходы: ${formatMoney(mp.expenses)}` }),
        el("span", { text: `${mp.qty_sold} шт.` }),
      ]),
    ]);
    container.appendChild(card);
  });
}

function renderSalesTable(sales) {
  const tbody = document.getElementById("sales-tbody");
  const empty = document.getElementById("sales-empty");
  clearNode(tbody);

  const q = state.searchQuery.trim().toLowerCase();
  // Marketplace chips and search narrow only this table; KPIs on the "Аналитика" tab stay untouched.
  const filtered = sales.filter(
    (s) =>
      (!state.mpFilter || s.marketplace === state.mpFilter) &&
      (!q ||
        s.product_name.toLowerCase().includes(q) ||
        s.sku.toLowerCase().includes(q) ||
        s.marketplace.toLowerCase().includes(q) ||
        (s.note || "").toLowerCase().includes(q))
  );
  document.getElementById("count-sales").textContent = String(filtered.length);

  if (filtered.length === 0) {
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  filtered.forEach((sale) => {
    const isExpanded = state.expandedSales.has(sale.id);
    const isOzon = sale.marketplace === "Ozon";
    const isNeg = String(sale.profit).startsWith("-");

    const expandBtn = el("button", {
      type: "button",
      class: `btn-expand ${isExpanded ? "expanded" : ""}`,
      title: "Показать списание по партиям FIFO",
      "aria-expanded": String(isExpanded),
      text: "▸",
    });

    const delBtn = el("button", {
      type: "button",
      class: "btn-row-del",
      title: "Удалить продажу и пересчитать FIFO",
      text: "×",
    });
    delBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      openConfirm(
        "Удалить продажу?",
        `Продажа «${sale.product_name}» (${sale.qty} шт. от ${formatDateRu(sale.sale_date)}) будет удалена, а партионные остатки FIFO пересчитаны автоматически.`,
        async () => {
          await apiRequest(`/api/sales/${sale.id}`, { method: "DELETE" });
          state.expandedSales.delete(sale.id);
          showToast("Продажа удалена, FIFO пересчитан.", "success");
          await loadDashboard();
        }
      );
    });

    const tr = el("tr", { class: "sale-row" }, [
      el("td", { class: "col-toggle" }, [expandBtn]),
      el("td", { text: formatDateRu(sale.sale_date) }),
      el("td", {}, [el("span", { class: `badge ${isOzon ? "badge-ozon" : "badge-wb"}`, text: sale.marketplace })]),
      el("td", {}, [
        el("div", { class: "product-cell-main", text: sale.product_name }),
        sale.note ? el("div", { class: "product-cell-sub", text: sale.note }) : el("div", { class: "product-cell-sub", text: sale.sku }),
      ]),
      el("td", { class: "num", text: `${sale.qty} шт.` }),
      el("td", { class: "num", text: formatMoney(sale.revenue) }),
      el("td", { class: "num", text: formatMoney(sale.cogs) }),
      el("td", {
        class: "num",
        title: `Ком: ${formatMoney(sale.commission)}, Лог: ${formatMoney(sale.logistics)}, Рек: ${formatMoney(sale.ads)}`,
        text: formatMoney(sale.total_expenses),
      }),
      el("td", { class: `num ${isNeg ? "val-loss" : "val-profit"}`, text: formatMoney(sale.profit) }),
      el("td", { class: "num", text: formatPercent(sale.margin_percent) }),
      el("td", { class: "col-actions" }, [delBtn]),
    ]);

    const toggleRow = () => {
      if (state.expandedSales.has(sale.id)) {
        state.expandedSales.delete(sale.id);
      } else {
        state.expandedSales.add(sale.id);
      }
      renderSalesTable(state.dashboard.sales);
      // The table may scroll inside its card: keep freshly opened details in view.
      const detail = document.getElementById(`alloc-detail-${sale.id}`);
      if (detail) detail.scrollIntoView({ block: "nearest" });
    };

    tr.addEventListener("click", toggleRow);
    expandBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      toggleRow();
    });

    tbody.appendChild(tr);

    if (isExpanded) {
      const allocBody = el("tbody");
      sale.allocations.forEach((a) => {
        allocBody.appendChild(
          el("tr", {}, [
            el("td", { text: `Партия #${a.batch_id}` }),
            el("td", { text: formatDateRu(a.received_date) }),
            el("td", { text: a.supplier_note || "—" }),
            el("td", { class: "num", text: `${a.qty_allocated} шт.` }),
            el("td", { class: "num", text: formatMoney(a.unit_cost) }),
            el("td", { class: "num", style: "font-weight:600;", text: formatMoney(a.cost_total) }),
          ])
        );
      });

      const detailRow = el("tr", { class: "alloc-detail-row", id: `alloc-detail-${sale.id}` }, [
        el("td", { colspan: "11" }, [
          el("div", { class: "alloc-box" }, [
            el("div", { class: "alloc-box-title" }, [
              el("span", { text: `Детализация списания FIFO (продажа #${sale.id})` }),
              el("span", { text: `Цена: ${formatMoney(sale.unit_price)}/шт · Итого FIFO: ${formatMoney(sale.cogs)}` }),
            ]),
            el("table", { class: "alloc-mini-table" }, [
              el("thead", {}, [
                el("tr", {}, [
                  el("th", { text: "Партия" }),
                  el("th", { text: "Дата поступления" }),
                  el("th", { text: "Примечание" }),
                  el("th", { class: "num", text: "Списано" }),
                  el("th", { class: "num", text: "Цена партии" }),
                  el("th", { class: "num", text: "Сумма" }),
                ]),
              ]),
              allocBody,
            ]),
          ]),
        ]),
      ]);
      tbody.appendChild(detailRow);
    }
  });
}

function renderInventoryTab(stockSummary, batches) {
  const cardsGrid = document.getElementById("stock-cards-grid");
  clearNode(cardsGrid);

  stockSummary.forEach((item) => {
    const pct = item.qty_received_total > 0
      ? Math.round((item.qty_remaining / item.qty_received_total) * 100)
      : 0;
    cardsGrid.appendChild(
      el("div", { class: "stock-card" }, [
        el("div", { class: "stock-card-top" }, [
          el("span", { class: "stock-card-title", text: item.product_name }),
          el("span", { class: "stock-card-sku", text: item.sku }),
        ]),
        el("div", { class: "stock-card-value", text: formatMoney(item.stock_value) }),
        el("div", { class: "stock-card-meta" }, [
          el("span", { text: `Остаток: ${item.qty_remaining} из ${item.qty_received_total} шт.` }),
          el("span", { text: `Ср. цена: ${formatMoney(item.avg_unit_cost)}` }),
        ]),
        el("div", { class: "progress-track" }, [
          el("div", { class: "progress-fill progress-primary", style: `width:${pct}%;` }),
        ]),
      ])
    );
  });

  const tbody = document.getElementById("batches-tbody");
  const empty = document.getElementById("batches-empty");
  clearNode(tbody);

  if (!batches || batches.length === 0) {
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  const statusLabels = {
    in_stock: "В наличии",
    partial: "Частично",
    depleted: "Списана",
  };

  batches.forEach((b) => {
    const pct = b.qty_received > 0 ? Math.round((b.qty_remaining / b.qty_received) * 100) : 0;
    const locked = b.allocations_count > 0;
    const delBtn = el("button", {
      type: "button",
      class: `btn-row-del ${locked ? "is-locked" : ""}`,
      title: locked
        ? `Защита FIFO: по партии есть списания (${b.allocations_count})`
        : "Удалить партию без списаний",
      text: locked ? "🔒" : "×",
    });
    delBtn.addEventListener("click", () => {
      if (locked) {
        showToast(
          `Нельзя удалить партию #${b.id}: по ней уже есть списания FIFO (${b.qty_sold} шт.). Сначала удалите связанные продажи.`,
          "error"
        );
        return;
      }
      openConfirm(
        `Удалить партию #${b.id}?`,
        `Партия «${b.product_name}» (${b.qty_received} шт. от ${formatDateRu(b.received_date)}) не участвует в продажах и будет удалена.`,
        async () => {
          await apiRequest(`/api/batches/${b.id}`, { method: "DELETE" });
          showToast("Партия удалена.", "success");
          await loadDashboard();
        }
      );
    });

    const barClass = b.status === "in_stock" ? "progress-emerald" : b.status === "partial" ? "progress-amber" : "progress-primary";

    tbody.appendChild(
      el("tr", {}, [
        el("td", { text: `#${b.id}` }),
        el("td", { text: formatDateRu(b.received_date) }),
        el("td", {}, [
          el("div", { class: "product-cell-main", text: b.product_name }),
          el("div", { class: "product-cell-sub", text: b.sku }),
        ]),
        el("td", { text: b.supplier_note || "—" }),
        el("td", { class: "num", text: formatMoney(b.unit_cost) }),
        el("td", { class: "num", text: `${b.qty_received} шт.` }),
        el("td", { class: "num" }, [
          el("div", { class: "qty-bar-wrap" }, [
            el("span", { text: `${b.qty_remaining} шт.` }),
            el("div", { class: "qty-bar-track" }, [
              el("div", { class: `progress-fill ${barClass}`, style: `width:${pct}%;` }),
            ]),
          ]),
        ]),
        el("td", { class: "num", style: "font-weight:600;", text: formatMoney(b.remaining_value) }),
        el("td", {}, [el("span", { class: `badge badge-${b.status}`, text: statusLabels[b.status] || b.status })]),
        el("td", { class: "col-actions" }, [delBtn]),
      ])
    );
  });
}

function renderProductsTab(products) {
  const tbody = document.getElementById("products-tbody");
  clearNode(tbody);

  products.forEach((p) => {
    const isNeg = String(p.profit).startsWith("-");
    tbody.appendChild(
      el("tr", {}, [
        el("td", { class: "stock-card-sku", text: p.sku }),
        el("td", { class: "product-cell-main", text: p.product_name }),
        el("td", { class: "num", text: `${p.qty_sold} шт.` }),
        el("td", { class: "num", text: formatMoney(p.revenue) }),
        el("td", { class: "num", text: formatMoney(p.cogs) }),
        el("td", { class: "num", text: formatMoney(p.expenses) }),
        el("td", { class: `num ${isNeg ? "val-loss" : "val-profit"}`, text: formatMoney(p.profit) }),
        el("td", { class: "num", text: formatPercent(p.margin_percent) }),
        el("td", {
          class: "num",
          text: `${p.current_stock_qty} шт. (${formatMoney(p.current_stock_value)})`,
        }),
      ])
    );
  });
}

function renderReconciliationTab(recon) {
  const panel = document.getElementById("reconciliation-panel");
  clearNode(panel);

  const moneyCard = el("div", { class: "recon-card" }, [
    el("div", { class: "recon-title" }, [
      el("span", { text: "Денежный баланс закупок и FIFO" }),
      el("span", {
        class: `badge ${recon.value_balanced ? "badge-in_stock" : "badge-depleted"}`,
        text: recon.value_balanced ? "Сходится" : "Ошибка",
      }),
    ]),
    el("div", { class: "recon-eq" }, [
      el("div", { class: "recon-term" }, [
        el("div", { class: "recon-term-label", text: "Закуплено всего" }),
        el("div", { class: "recon-term-val", text: formatMoney(recon.total_purchased_value) }),
      ]),
      el("span", { class: "recon-op", text: "=" }),
      el("div", { class: "recon-term" }, [
        el("div", { class: "recon-term-label", text: "Списано (FIFO)" }),
        el("div", { class: "recon-term-val", text: formatMoney(recon.all_time_cogs) }),
      ]),
      el("span", { class: "recon-op", text: "+" }),
      el("div", { class: "recon-term" }, [
        el("div", { class: "recon-term-label", text: "Остаток на складе" }),
        el("div", { class: "recon-term-val", text: formatMoney(recon.current_stock_value) }),
      ]),
    ]),
    el("div", {
      class: "kpi-sub",
      text: "Проверка выполняется за весь период учёта в целых копейках без погрешности float.",
    }),
  ]);

  const qtyCard = el("div", { class: "recon-card" }, [
    el("div", { class: "recon-title" }, [
      el("span", { text: "Количественный баланс склада" }),
      el("span", {
        class: `badge ${recon.units_balanced ? "badge-in_stock" : "badge-depleted"}`,
        text: recon.units_balanced ? "Сходится" : "Ошибка",
      }),
    ]),
    el("div", { class: "recon-eq" }, [
      el("div", { class: "recon-term" }, [
        el("div", { class: "recon-term-label", text: "Поступило" }),
        el("div", { class: "recon-term-val", text: `${recon.total_purchased_units} шт.` }),
      ]),
      el("span", { class: "recon-op", text: "=" }),
      el("div", { class: "recon-term" }, [
        el("div", { class: "recon-term-label", text: "Продано" }),
        el("div", { class: "recon-term-val", text: `${recon.all_time_sold_units} шт.` }),
      ]),
      el("span", { class: "recon-op", text: "+" }),
      el("div", { class: "recon-term" }, [
        el("div", { class: "recon-term-label", text: "В наличии" }),
        el("div", { class: "recon-term-val", text: `${recon.current_stock_units} шт.` }),
      ]),
    ]),
    el("div", {
      class: "kpi-sub",
      text: "Гарантируется транзакциями SQLite и ограничениями CHECK (qty_remaining <= qty_received).",
    }),
  ]);

  panel.appendChild(moneyCard);
  panel.appendChild(qtyCard);
}

function populateProductSelects(stockSummary) {
  const batchSel = document.getElementById("batch-product-id");
  const saleSel = document.getElementById("sale-product-id");
  const prevBatch = batchSel.value;
  const prevSale = saleSel.value;

  clearNode(batchSel);
  clearNode(saleSel);

  stockSummary.forEach((p) => {
    batchSel.appendChild(el("option", { value: String(p.product_id), text: `${p.product_name} (${p.sku})` }));
    saleSel.appendChild(
      el("option", {
        value: String(p.product_id),
        text: `${p.product_name} — доступно ${p.qty_remaining} шт.`,
      })
    );
  });

  if (prevBatch && [...batchSel.options].some((o) => o.value === prevBatch)) {
    batchSel.value = prevBatch;
  }
  if (prevSale && [...saleSel.options].some((o) => o.value === prevSale)) {
    saleSel.value = prevSale;
  }
}

function pluralize(n, one, few, many) {
  const mod10 = n % 10;
  const mod100 = n % 100;
  if (mod100 >= 11 && mod100 <= 19) return many;
  if (mod10 === 1) return one;
  if (mod10 >= 2 && mod10 <= 4) return few;
  return many;
}

/* ---------- Modals ---------- */

function openModal(id) {
  document.getElementById(id).classList.remove("hidden");
}

function closeModal(id) {
  document.getElementById(id).classList.add("hidden");
}

function openConfirm(title, message, onOk) {
  document.getElementById("confirm-title").textContent = title;
  document.getElementById("confirm-message").textContent = message;
  state.confirmAction = onOk;
  openModal("modal-confirm");
}

function setBatchMode(mode) {
  state.batchMode = mode;
  document.getElementById("batch-mode-existing").classList.toggle("mode-active", mode === "existing");
  document.getElementById("batch-mode-new").classList.toggle("mode-active", mode === "new");
  document.getElementById("batch-existing-fields").classList.toggle("hidden", mode !== "existing");
  document.getElementById("batch-new-fields").classList.toggle("hidden", mode !== "new");
}

function updateBatchPreview() {
  const qty = Number(document.getElementById("batch-qty").value || 0);
  const costCents = moneyStrToCentsBigInt(document.getElementById("batch-cost").value);
  const out = document.getElementById("batch-preview-total");
  if (!Number.isInteger(qty) || qty <= 0 || costCents === null || costCents < 0n) {
    out.textContent = "—";
    return;
  }
  out.textContent = formatMoney(centsBigIntToMoneyStr(costCents * BigInt(qty)));
}

function updateSalePreview() {
  const qty = Number(document.getElementById("sale-qty").value || 0);
  const priceCents = moneyStrToCentsBigInt(document.getElementById("sale-price").value);
  const comm = moneyStrToCentsBigInt(document.getElementById("sale-commission").value) ?? 0n;
  const log = moneyStrToCentsBigInt(document.getElementById("sale-logistics").value) ?? 0n;
  const ads = moneyStrToCentsBigInt(document.getElementById("sale-ads").value) ?? 0n;

  const revOut = document.getElementById("sale-preview-rev");
  const expOut = document.getElementById("sale-preview-exp");
  if (!Number.isInteger(qty) || qty <= 0 || priceCents === null || priceCents < 0n) {
    revOut.textContent = "—";
  } else {
    revOut.textContent = formatMoney(centsBigIntToMoneyStr(priceCents * BigInt(qty)));
  }
  expOut.textContent = formatMoney(centsBigIntToMoneyStr(comm + log + ads));
}

function defaultOpDate() {
  if (state.dashboard && state.dashboard.max_date) return state.dashboard.max_date;
  return new Date().toISOString().slice(0, 10);
}

/* ---------- Theme ---------- */

function initTheme() {
  const saved = window.localStorage.getItem("seller_fifo_theme");
  const theme = saved === "dark" ? "dark" : "light";
  applyTheme(theme);
}

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  document.getElementById("icon-moon").classList.toggle("hidden", theme === "dark");
  document.getElementById("icon-sun").classList.toggle("hidden", theme !== "dark");
  window.localStorage.setItem("seller_fifo_theme", theme);
}

/* ---------- Event Binding ---------- */

function bindEvents() {
  // Theme
  document.getElementById("btn-theme-toggle").addEventListener("click", () => {
    const current = document.documentElement.getAttribute("data-theme") || "light";
    applyTheme(current === "dark" ? "light" : "dark");
  });

  // Tabs
  document.querySelectorAll(".tab").forEach((tabBtn) => {
    tabBtn.addEventListener("click", () => {
      const target = tabBtn.getAttribute("data-tab");
      state.activeTab = target;
      document.querySelectorAll(".tab").forEach((b) => {
        const active = b.getAttribute("data-tab") === target;
        b.classList.toggle("tab-active", active);
        b.setAttribute("aria-selected", String(active));
      });
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
      document.getElementById(`panel-${target}`).classList.remove("hidden");
    });
  });

  // Date inputs
  const fromInput = document.getElementById("filter-date-from");
  const toInput = document.getElementById("filter-date-to");

  const clearPresetHighlight = () => {
    document.querySelectorAll("[data-preset]").forEach((c) => c.classList.remove("chip-active"));
  };

  fromInput.addEventListener("change", () => {
    state.dateFrom = fromInput.value;
    clearPresetHighlight();
    loadDashboard();
  });
  toInput.addEventListener("change", () => {
    state.dateTo = toInput.value;
    clearPresetHighlight();
    loadDashboard();
  });

  // Quick period presets
  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const preset = btn.getAttribute("data-preset");
      document.querySelectorAll("[data-preset]").forEach((c) => c.classList.remove("chip-active"));
      btn.classList.add("chip-active");

      if (preset === "all") {
        state.dateFrom = "";
        state.dateTo = "";
      } else if (preset === "5-6") {
        state.dateFrom = "2026-12-05";
        state.dateTo = "2026-12-06";
      } else if (preset === "7") {
        state.dateFrom = "2026-12-07";
        state.dateTo = "2026-12-07";
      }
      fromInput.value = state.dateFrom;
      toInput.value = state.dateTo;
      loadDashboard();
    });
  });

  // Marketplace filter
  document.querySelectorAll("[data-mp-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.mpFilter = btn.getAttribute("data-mp-filter") || "";
      document.querySelectorAll("[data-mp-filter]").forEach((c) => c.classList.remove("chip-active"));
      btn.classList.add("chip-active");
      if (state.dashboard) renderSalesTable(state.dashboard.sales);
    });
  });

  // Sales search
  document.getElementById("sales-search").addEventListener("input", (e) => {
    state.searchQuery = e.target.value;
    if (state.dashboard) renderSalesTable(state.dashboard.sales);
  });

  // Open Batch Modal
  document.getElementById("btn-open-batch").addEventListener("click", () => {
    document.getElementById("batch-error").classList.add("hidden");
    document.getElementById("batch-date").value = defaultOpDate();
    document.getElementById("batch-qty").value = "1";
    document.getElementById("batch-cost").value = "";
    document.getElementById("batch-note").value = "";
    document.getElementById("batch-product-name").value = "";
    document.getElementById("batch-sku").value = "";
    setBatchMode(state.dashboard && state.dashboard.stock_summary.length > 0 ? "existing" : "new");
    updateBatchPreview();
    state.formKeys.batch = newIdempotencyKey();
    openModal("modal-batch");
  });

  document.getElementById("batch-mode-existing").addEventListener("click", () => setBatchMode("existing"));
  document.getElementById("batch-mode-new").addEventListener("click", () => setBatchMode("new"));
  document.getElementById("batch-qty").addEventListener("input", updateBatchPreview);
  document.getElementById("batch-cost").addEventListener("input", updateBatchPreview);

  // Submit Batch
  document.getElementById("form-batch").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("batch-error");
    errEl.classList.add("hidden");

    const payload = {
      received_date: document.getElementById("batch-date").value,
      qty: Number(document.getElementById("batch-qty").value),
      unit_cost: document.getElementById("batch-cost").value.trim(),
      supplier_note: document.getElementById("batch-note").value.trim(),
    };
    if (state.batchMode === "existing") {
      payload.product_id = Number(document.getElementById("batch-product-id").value);
    } else {
      payload.product_name = document.getElementById("batch-product-name").value.trim();
      const skuVal = document.getElementById("batch-sku").value.trim();
      if (skuVal) payload.sku = skuVal;
    }

    const submitBtn = document.getElementById("btn-submit-batch");
    submitBtn.disabled = true;
    try {
      const created = await apiRequest("/api/batches", {
        method: "POST",
        headers: { "Idempotency-Key": state.formKeys.batch },
        body: JSON.stringify(payload),
      });
      closeModal("modal-batch");
      showToast(`Партия #${created.id} (${created.product_name}, ${created.qty_received} шт.) добавлена, FIFO пересчитан.`, "success");
      await loadDashboard();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    } finally {
      submitBtn.disabled = false;
    }
  });

  // Open Sale Modal
  document.getElementById("btn-open-sale").addEventListener("click", () => {
    document.getElementById("sale-error").classList.add("hidden");
    document.getElementById("sale-date").value = defaultOpDate();
    document.getElementById("sale-qty").value = "1";
    document.getElementById("sale-price").value = "";
    document.getElementById("sale-commission").value = "0.00";
    document.getElementById("sale-logistics").value = "0.00";
    document.getElementById("sale-ads").value = "0.00";
    document.getElementById("sale-note").value = "";
    updateSalePreview();
    state.formKeys.sale = newIdempotencyKey();
    openModal("modal-sale");
  });

  ["sale-qty", "sale-price", "sale-commission", "sale-logistics", "sale-ads"].forEach((id) => {
    document.getElementById(id).addEventListener("input", updateSalePreview);
  });

  // Submit Sale
  document.getElementById("form-sale").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("sale-error");
    errEl.classList.add("hidden");

    const payload = {
      product_id: Number(document.getElementById("sale-product-id").value),
      sale_date: document.getElementById("sale-date").value,
      marketplace: document.getElementById("sale-marketplace").value,
      qty: Number(document.getElementById("sale-qty").value),
      unit_price: document.getElementById("sale-price").value.trim(),
      commission: document.getElementById("sale-commission").value.trim() || "0.00",
      logistics: document.getElementById("sale-logistics").value.trim() || "0.00",
      ads: document.getElementById("sale-ads").value.trim() || "0.00",
      note: document.getElementById("sale-note").value.trim(),
    };

    const submitBtn = document.getElementById("btn-submit-sale");
    submitBtn.disabled = true;
    try {
      const created = await apiRequest("/api/sales", {
        method: "POST",
        headers: { "Idempotency-Key": state.formKeys.sale },
        body: JSON.stringify(payload),
      });
      closeModal("modal-sale");
      state.expandedSales.add(created.id);
      showToast(
        `Продажа #${created.id} сохранена. FIFO себестоимость: ${formatMoney(created.cogs)}.`,
        "success"
      );
      await loadDashboard();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    } finally {
      submitBtn.disabled = false;
    }
  });

  // Reset to TZ
  document.getElementById("btn-reset-tz").addEventListener("click", () => {
    openConfirm(
      "Сбросить базу данных к ТЗ?",
      "Все текущие поступления и продажи будут удалены и заменены эталонным набором данных из ТЗ (01.12–07.12.2026).",
      async () => {
        const data = await apiRequest("/api/reset", {
          method: "POST",
          headers: { "X-Requested-With": "SellerFIFO" },
        });
        state.dashboard = data;
        state.dateFrom = "";
        state.dateTo = "";
        state.mpFilter = "";
        state.expandedSales.clear();
        fromInput.value = "";
        toInput.value = "";
        document.querySelectorAll("[data-preset]").forEach((c) => c.classList.toggle("chip-active", c.getAttribute("data-preset") === "all"));
        document.querySelectorAll("[data-mp-filter]").forEach((c) => c.classList.toggle("chip-active", c.getAttribute("data-mp-filter") === ""));
        renderAll();
        showToast("Данные сброшены к эталону из ТЗ.", "success");
      }
    );
  });

  // Confirm modal OK
  document.getElementById("btn-confirm-ok").addEventListener("click", async () => {
    const fn = state.confirmAction;
    state.confirmAction = null;
    closeModal("modal-confirm");
    if (!fn) return;
    try {
      await fn();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Close modal buttons & backdrop click
  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.getAttribute("data-close")));
  });
  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) backdrop.classList.add("hidden");
    });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      document.querySelectorAll(".modal-backdrop:not(.hidden)").forEach((m) => m.classList.add("hidden"));
    }
  });
}

/* ---------- Boot ---------- */

document.addEventListener("DOMContentLoaded", () => {
  initTheme();
  bindEvents();
  loadDashboard();
});
