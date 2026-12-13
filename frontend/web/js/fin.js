// fin.js：财务事实的确定性处理 —— 单位换算、期间口径、同比。
// 原则：只信 value_raw + unit；口径不明/单位未知的数据不进图表、不参与同比。
// V2.2 修复：EPS 等每股指标单位是"元/股"，不做亿元换算（原逻辑把它当
// 普通金额指标会错误除以 1e8）；parseRawNum 已按万/亿展开为基础数值，
// toYi 不再重复乘单位词（双换算风险）。
import { t } from "./i18n.js";

// 每股/比率类指标：金额轴换算不适用，保留原值（元/股、%等）
const PER_SHARE_METRICS = new Set(["eps", "bps", "dps"]);
const RATIO_METRICS = new Set(["roe", "gross_margin", "net_margin",
  "debt_ratio", "pe", "pb", "ps", "dividend_yield"]);

// 从 value_raw 提取数值（支持 "1,234.56"、"1234万元"、"12.3亿" 等）
// 返回基础数值（元），已含万/亿倍数展开。
export function parseRawNum(raw) {
  if (raw === null || raw === undefined) return null;
  let s = String(raw).replace(/[,，\s]/g, "");
  let mult = 1;
  if (/亿/.test(s)) { mult = 1e8; s = s.replace(/亿/g, ""); }
  else if (/万/.test(s)) { mult = 1e4; s = s.replace(/万/g, ""); }
  else if (/千/.test(s)) { mult = 1e3; s = s.replace(/千/g, ""); }
  s = s.replace(/[元人民币]/g, "");
  const m = s.match(/-?\d+(\.\d+)?/);
  return m ? parseFloat(m[0]) * mult : null;
}

// 单位换算到亿元；单位未知返回 null（不猜）。
// V2.2：valueNum 语义是"基础数值（元）"——unit 与倍数词冲突时以
// 显式 unit 为准做纯换算，不再叠加倍数（parseRawNum 已展开）。
export function toYi(valueNum, unit) {
  if (valueNum === null || valueNum === undefined) return null;
  const u = String(unit || "").trim();
  if (!u) return null;
  if (u === "亿元" || u === "亿") return valueNum;
  if (u === "万元" || u === "万") return valueNum / 1e4;
  if (u === "元") return valueNum / 1e8;
  if (u === "千元") return valueNum / 1e5;
  if (u === "百万元") return valueNum / 100;
  if (u === "%" || u === "元/股" || u.includes("股")) return null; // 非金额轴指标
  return null;                          // 未知单位：如实排除
}

const METRIC_META = {
  revenue: { key: "kRevenue", pct: false },
  net_profit: { key: "kNetProfit", pct: false },
  net_profit_deducted: { key: "扣非归母净利润", pct: false },
  ocf: { key: "kOCF", pct: false },
  roe: { key: "kROE", pct: true },
  gross_margin: { key: "毛利率", pct: true },
  net_margin: { key: "净利率", pct: true },
  total_assets: { key: "总资产", pct: false },
  net_assets: { key: "归母净资产", pct: false },
  eps: { key: "每股收益", pct: false, perShare: true },
};

export function metricLabel(metric) {
  const m = METRIC_META[metric];
  return m ? (m.key.startsWith("k") ? t(m.key) : m.key) : metric;
}
export function metricIsPct(metric) { return !!(METRIC_META[metric] || {}).pct; }

/**
 * 把 facts（API 行）整理成结构：
 * {
 *   periods: ["2023-12-31", ...] 升序,
 *   metrics: { revenue: {rows: [{period, value_num, unit, yi, status, source_material, page, period_type}], ...} }
 *   latest: 每个指标最新年报值
 * }
 * 只收录 status !== "mismatch" 且能定位期间的行；缺失就是缺失。
 */
export function buildFinModel(facts) {
  const periods = new Set();
  const metrics = {};
  for (const f of facts || []) {
    if (f.status === "mismatch") continue;        // 审计不符的不当已确认数据
    if (!f.period) continue;                       // 无报告期不进期间序列
    const num = f.value_num !== null ? f.value_num : parseRawNum(f.value_raw);
    // V2.2：每股/比率指标保留原值（元/股、%），金额指标才做亿元换算；
    // 未经确认的数据不视作可靠（not_found 状态标注保留但不入图表）
    let yi;
    if (metricIsPct(f.metric) || isPerShare(f.metric)) {
      yi = num;
    } else {
      yi = toYi(num, f.unit);
    }
    if (f.status === "not_found") { yi = null; }  // 无法核对：不进图表
    periods.add(f.period);
    (metrics[f.metric] ||= []).push({
      period: f.period, period_type: f.period_type || guessType(f.period),
      value_num: num, unit: f.unit, yi,
      raw: f.value_raw, status: f.status, page: f.page,
      source_material: f.source_material, source_title: f.source_title,
      source_pub_date: f.source_pub_date, caliber: f.caliber_zh,
    });
  }
  // 口径歧义守卫：同一指标同一报告期出现多个不同数值（单季 vs 累计、归母 vs 扣非
  // 等，文本判不了），标 ambiguous —— 不进图表、不参与同比；表格如实并列展示
  for (const k of Object.keys(metrics)) {
    metrics[k].sort((a, b) => a.period.localeCompare(b.period));
    const byPeriod = {};
    for (const r of metrics[k]) (byPeriod[r.period] ||= []).push(r);
    for (const [p, group] of Object.entries(byPeriod)) {
      if (group.length > 1 && new Set(group.map((r) => r.raw)).size > 1) {
        for (const r of group) r.ambiguous = true;
      }
    }
  }
  const periodList = [...periods].sort();
  return { periods: periodList, metrics };
}

export function isPerShare(metric) {
  return PER_SHARE_METRICS.has(metric) || !!(METRIC_META[metric] || {}).perShare;
}

/** 图表/同比取值：同期间歧义时返回 null（宁缺毋错） */
export function chartValue(rows, period) {
  const group = rows.filter((r) => r.period === period);
  const usable = group.filter((r) => !r.ambiguous && r.yi !== null && r.yi !== undefined);
  return usable.length ? usable[0].yi : null;
}

function guessType(period) {
  const md = period.slice(5);
  return { "12-31": "annual", "06-30": "interim", "03-31": "q1", "09-30": "q3" }[md] || "other";
}

// 同比（可比期间）：年对年、中报对中报……缺失或口径歧义返回 null
export function yoyOf(rows) {
  const byPeriod = new Map(rows.filter((r) => r.yi !== null && !r.ambiguous)
    .map((r) => [r.period, r]));
  return rows.map((r) => {
    if (r.yi === null || r.ambiguous) return null;
    const [y, md] = [r.period.slice(0, 4), r.period.slice(4)];
    const prev = byPeriod.get(`${+y - 1}${md}`);
    if (!prev || !prev.yi) return null;
    return +(((r.yi - prev.yi) / Math.abs(prev.yi)) * 100).toFixed(1);
  });
}

// 指标行 × 期间列 的表格模型（显示原始值+单位，不混算）
export function pivotTable(model, metricKeys) {
  return metricKeys.filter((k) => model.metrics[k]).map((k) => ({
    metric: k,
    label: metricLabel(k),
    pct: metricIsPct(k),
    cells: model.periods.map((p) => {
      const row = model.metrics[k].find((r) => r.period === p);
      return row || null;
    }),
  }));
}
