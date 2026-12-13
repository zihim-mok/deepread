// pages/overview.js：研究总览 —— V2.2 重构。
// 信息架构：顶部真实 KPI → 8:4 主区（财务趋势 + 履约分布）→
// 下部列表（公司研究、最新披露、任务、覆盖矩阵）。
// 所有模块独立加载（单个接口失败不拖垮整页）；数字全部来自真实状态。
import { api } from "../api.js";
import { t } from "../i18n.js";
import { esc, icons, fmtDate, fmtPct, emptyState, skeletonCards } from "../ui.js";
import { store } from "../store.js";
import { drawChart, donutOption, baseOption, chartColors, toneOption } from "../charts.js";
import { navigate } from "../router.js";
import { buildFinModel, chartValue, metricLabel } from "../fin.js";

export async function renderOverview(view, ctx) {
  ctx.setCrumb([{ label: t("nav_overview"), hash: "#/" }]);
  view.innerHTML = `
    <div class="dash-hero"><h1>${esc(t("heroTitle"))}</h1><span class="sub">${esc(t("heroSub"))}</span></div>
    <div id="ovKpis">${skeletonCards(4)}</div>
    <div class="grid cols-2" style="grid-template-columns:2fr 1fr;margin-bottom:14px">
      <section class="card">
        <div class="card-h"><h3><i data-lucide="chart-line"></i> 自选公司财务趋势</h3>
          <select id="ovFinCo" style="padding:5px 8px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text);font-size:.78rem"></select>
          <select id="ovFinMetric" style="padding:5px 8px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text);font-size:.78rem">
            <option value="revenue">营业收入</option><option value="net_profit">归母净利润</option>
            <option value="net_profit_deducted">扣非归母净利润</option><option value="ocf">经营现金流</option>
            <option value="roe">ROE</option><option value="gross_margin">毛利率</option>
          </select>
        </div>
        <div id="ovFinChart" class="chart-box"><div class="skeleton" style="height:240px"></div></div>
      </section>
      <section class="card">
        <div class="card-h"><h3><i data-lucide="shield-check"></i> 承诺履约分布</h3></div>
        <div id="ovPromiseDist" class="chart-box"><div class="skeleton" style="height:240px"></div></div>
      </section>
    </div>
    <div class="grid cols-2" style="margin-bottom:14px">
      <section class="card">
        <div class="card-h"><h3><i data-lucide="building-2"></i> 公司研究覆盖</h3>
          <div class="spacer"><button class="btn ghost sm" id="goCompanies">${esc(t("nav_companies"))} →</button></div></div>
        <div class="card-b" id="ovCompanies" style="padding-top:6px"></div>
      </section>
      <section class="card">
        <div class="card-h"><h3><i data-lucide="activity"></i> ${esc(t("recentFeed"))}</h3></div>
        <div class="card-b" id="ovFeed" style="padding-top:6px"></div>
      </section>
    </div>
    <div class="grid cols-2">
      <section class="card">
        <div class="card-h"><h3><i data-lucide="list-checks"></i> ${esc(t("taskCenter"))}</h3>
          <div class="spacer"><button class="btn ghost sm" id="goTasks">${esc(t("nav_tasks"))} →</button></div></div>
        <div class="card-b" id="ovJobs" style="padding-top:6px"></div>
      </section>
      <section class="card">
        <div class="card-h"><h3><i data-lucide="grid-3x3"></i> 数据覆盖矩阵</h3>
          <div class="spacer"><button class="btn ghost sm" id="goData">数据管理 →</button></div></div>
        <div class="card-b" id="ovCoverage" style="padding-top:6px"></div>
      </section>
    </div>`;
  icons();
  document.getElementById("goCompanies").onclick = () => navigate("#/companies");
  document.getElementById("goTasks").onclick = () => navigate("#/tasks");
  document.getElementById("goData").onclick = () => navigate("#/settings");

  // ---- 模块 1：KPI（companies + data_stats 独立加载） ----
  loadKpis();
  // ---- 模块 2：财务趋势（选中公司 + 指标） ----
  loadFinChart();
  // ---- 模块 3：履约分布 ----
  loadPromiseDist();
  // ---- 模块 4-7：列表们各自加载 ----
  loadCompaniesCard();
  loadFeedCard();
  loadJobsCard();
  loadCoverageCard();

  ctx.setCleanup(() => {});
}

// KPI：真实状态（可读文档 = doc_status 可读集合，不再用 materials 总数凑）
async function loadKpis() {
  const box = document.getElementById("ovKpis");
  try {
    const [companies, stats] = await Promise.all([
      api.get("/api/companies").catch(() => []),
      api.get("/api/data_stats").catch(() => null),
    ]);
    store.companiesCache = companies;
    const pending = companies.reduce((s, c) => s + (c.promises_pending || 0), 0);
    const kpis = [
      { v: companies.length, k: t("kCompanies"), icon: "building-2" },
      { v: stats ? stats.documents : 0, k: "研究文档", icon: "file-text" },
      stats ? { v: `${stats.indexed_docs}<span class="unit">/${stats.documents}</span>`,
                k: "全文索引覆盖", icon: "search" } : null,
      { v: pending, k: t("kPendingPromises"), icon: "shield-question" },
    ].filter(Boolean);
    box.innerHTML = `<div class="kpi-grid">${kpis.map((x) => `
      <div class="kpi"><div class="v num">${x.v}</div><div class="k"><i data-lucide="${x.icon}" style="width:12px;height:12px"></i> ${esc(x.k)}</div></div>`).join("")}</div>`;
    icons(box);
  } catch {
    box.innerHTML = `<div class="card"><div class="empty">${esc(t("loadFail"))}</div></div>`;
  }
}

// 财务趋势：公司 + 指标可切换；数据不足 2 个点时如实提示
let finCo = null, finMetric = "revenue";
async function loadFinChart() {
  const chartBox = document.getElementById("ovFinChart");
  const coSel = document.getElementById("ovFinCo");
  const mSel = document.getElementById("ovFinMetric");
  try {
    const companies = store.companiesCache || await api.get("/api/companies");
    store.companiesCache = companies;
    coSel.innerHTML = companies.map((c) =>
      `<option value="${esc(c.code)}">${esc(c.name_zh)}</option>`).join("");
    if (!finCo && companies.length) finCo = companies[0].code;
    if (finCo) coSel.value = finCo;
  } catch { /* KPI 已提示加载失败 */ }
  coSel.onchange = () => { finCo = coSel.value; draw(); };
  mSel.onchange = () => { finMetric = mSel.value; draw(); };

  async function draw() {
    if (!finCo) return;
    chartBox.innerHTML = `<div class="skeleton" style="height:240px"></div>`;
    try {
      const facts = await api.get(`/api/company/${finCo}/facts`);
      const model = buildFinModel(facts);
      const rows = (model.metrics[finMetric] || []).filter((r) => !r.ambiguous);
      const pts = model.periods
        .map((p) => ({ p, v: chartValue(model.metrics[finMetric] || [], p) }))
        .filter((x) => x.v !== null && x.v !== undefined);
      if (pts.length < 2) {
        chartBox.innerHTML = `<div class="empty" style="padding:40px 16px"><i data-lucide="chart-spline"></i>
          <div>该指标可用数据点不足（${pts.length} 个）</div>
          <div style="font-size:.74rem;color:var(--text-3)">扩展材料库后自动补全 · 数据经页码核验才入图</div></div>`;
        icons();
        return;
      }
      const pct = ["roe", "gross_margin", "net_margin"].includes(finMetric);
      drawChart(chartBox, {
        ...baseOption(),
        tooltip: { trigger: "axis" },
        xAxis: { type: "category", data: pts.map((x) => x.p.slice(0, 7)),
                 axisLine: { lineStyle: { color: chartColors().axis } } },
        yAxis: { type: "value",
                 axisLabel: { formatter: pct ? "{value}%" : "{value}" } },
        series: [{
          type: pts.length > 8 ? "line" : "bar",
          barMaxWidth: 28, borderRadius: 6, smooth: true,
          data: pts.map((x) => x.v),
          itemStyle: { color: chartColors().teal },
          lineStyle: { width: 2.5, color: chartColors().teal },
          areaStyle: pts.length > 8 ? { opacity: 0.08 } : undefined,
        }],
        grid: { left: 56, right: 20, top: 20, bottom: 30 },
      });
    } catch (err) {
      chartBox.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
    }
  }
  draw();
}

// 履约分布：全部公司的承诺状态聚合（环形图）
async function loadPromiseDist() {
  const box = document.getElementById("ovPromiseDist");
  try {
    const companies = store.companiesCache || await api.get("/api/companies");
    const ful = companies.reduce((s, c) => s + (c.promises_count ? Math.round(((c.fulfilled_rate || 0) / 100) * c.promises_judged) : 0), 0);
    const judged = companies.reduce((s, c) => s + (c.promises_judged || 0), 0);
    const pending = companies.reduce((s, c) => s + (c.promises_pending || 0), 0);
    const broken = companies.reduce((s, c) => s + (c.promise_broken || 0), 0);
    if (!judged && !pending) {
      box.innerHTML = `<div class="empty" style="padding:40px 16px"><i data-lucide="shield-off"></i>
        <div>暂无可判定承诺</div></div>`;
      icons();
      return;
    }
    const part = judged - ful - broken;
    drawChart(box, {
      ...donutOption(),
      series: [{
        type: "pie", radius: ["44%", "64%"], center: ["50%", "44%"],
        label: { show: false },
        data: [
          { value: Math.max(0, ful), name: "已兑现", itemStyle: { color: chartColors().teal } },
          { value: Math.max(0, part), name: "部分兑现", itemStyle: { color: chartColors().gold } },
          { value: Math.max(0, broken), name: "未兑现", itemStyle: { color: chartColors().up } },
          { value: pending, name: "待核验", itemStyle: { color: chartColors().axis } },
        ],
      }],
    });
  } catch (err) {
    box.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

// 公司研究卡：点击进工作台；履约率样本不足不显示排名数字
async function loadCompaniesCard() {
  const box = document.getElementById("ovCompanies");
  try {
    const companies = store.companiesCache || await api.get("/api/companies");
    box.innerHTML = (companies || []).slice(0, 8).map((c) => {
      const rate = (c.promises_judged || 0) >= 3 ? c.fulfilled_rate : null; // 样本<3 不给数
      return `<div class="feed-item" data-code="${esc(c.code)}">
        <i data-lucide="building-2" class="ic"></i>
        <div style="min-width:0;flex:1">
          <div><b>${esc(c.name_zh)}</b> <span class="mono" style="font-size:.72rem;color:var(--text-3)">${esc(c.code)}</span></div>
          <div style="color:var(--text-3);font-size:.74rem">${esc(c.sector_zh || "—")} · 材料 ${c.materials_count || 0} 份</div>
        </div>
        ${rate !== null ? `<span class="tag ${rate >= 70 ? "ok" : rate >= 40 ? "" : "bad"}">${rate}%</span>`
          : `<span class="tag" style="opacity:.6">样本不足</span>`}
      </div>`;
    }).join("") || emptyState("building-2", "empty");
    box.querySelectorAll("[data-code]").forEach((el) =>
      el.addEventListener("click", () => navigate(`#/company/${el.dataset.code}/overview`)));
    icons(box);
  } catch (err) {
    box.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

async function loadFeedCard() {
  const box = document.getElementById("ovFeed");
  try {
    const feed = await api.get("/api/recent_activity?limit=8");
    box.innerHTML = feed.length ? feed.map((f) => {
      const icon = f.type === "question" ? "message-circle-question" : "file-text";
      const when = esc(String(f.ts || "").replace("T", " ").slice(0, 16));
      return `<div class="feed-item" data-code="${esc(f.code || "")}">
        <i data-lucide="${icon}" class="ic"></i>
        <div style="min-width:0"><div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(f.title || "")}</div>
        <div style="color:var(--text-3);font-size:.74rem">${esc(f.company || "")}${f.broker ? " · " + esc(f.broker) : ""}</div></div>
        <span class="t">${when}</span></div>`;
    }).join("") : emptyState("activity", "noFeed");
    box.querySelectorAll("[data-code]").forEach((el) =>
      el.addEventListener("click", () => navigate(`#/company/${el.dataset.code}/overview`)));
    icons(box);
  } catch (err) {
    box.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

async function loadJobsCard() {
  const box = document.getElementById("ovJobs");
  try {
    const jobs = await api.get("/api/jobs?limit=6");
    box.innerHTML = jobs.length ? jobs.map((j) => {
      const st = j.status || (j.done ? "done" : "running");
      const icon = st === "running" ? "loader" : st === "queued" ? "clock"
        : st === "failed" || st === "interrupted" ? "x-circle" : "check-circle-2";
      const color = st === "running" || st === "queued" ? "var(--teal)"
        : st === "failed" || st === "interrupted" ? "var(--bad)" : "var(--ok)";
      return `<div class="feed-item">
        <i data-lucide="${icon}" class="ic" style="color:${color}"></i>
        <div style="min-width:0"><div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(j.kind)}</div>
        <div style="color:var(--text-3);font-size:.74rem">${esc((j.last_line || "").slice(0, 46))}</div></div>
        <span class="t mono" style="font-size:.7rem">${j.started ? new Date(j.started * 1000).toLocaleTimeString() : ""}</span>
      </div>`;
    }).join("") : emptyState("list-checks", "noTasks");
    icons(box);
  } catch (err) {
    box.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

// 覆盖矩阵摘要：按年份一行的迷你视图（完整矩阵在公司页）
async function loadCoverageCard() {
  const box = document.getElementById("ovCoverage");
  try {
    const stats = await api.get("/api/data_stats");
    const bySrc = (stats.by_source || []).map((x) =>
      `<span class="tag" style="margin:2px">${esc(x.source)} ${x.n}</span>`).join("");
    const cov = stats.documents ? Math.round(stats.indexed_docs * 100 / stats.documents) : 0;
    box.innerHTML = `
      <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:10px">${bySrc}</div>
      <div style="display:flex;align-items:center;gap:10px">
        <div style="flex:1;height:8px;background:var(--surface-2);border-radius:6px;overflow:hidden">
          <div style="width:${cov}%;height:100%;background:var(--teal);border-radius:6px"></div>
        </div>
        <span class="mono" style="font-size:.78rem;color:var(--text-2)">${cov}%</span>
      </div>
      <div style="font-size:.74rem;color:var(--text-3);margin-top:6px">
        ${stats.indexed_docs}/${stats.documents} 份文档已建全文索引 · 待下载 ${stats.pending_download} · 待深读 ${stats.pending_deepread}
      </div>`;
  } catch (err) {
    box.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}
