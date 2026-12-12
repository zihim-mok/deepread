# deepread —— 业绩会与年报深读平台

课程项目（SPPM 2026 Dec）：LLM 驱动的 A 股财报与研报深读系统。

进门即对话：输入股票名/代码 → 自动抓取真实研报与定期报告 → DeepSeek 深读抽取 →
承诺台账跨期核验 → 档案页追问，回答带材料页码引用。

- **公网演示站**：`https://deepread-annual-report.app.workbuddy.host/?sharecode=VJONUTFMMJ`（账号 `demo`）
- **设计文档**：见工作区《业绩会年报深读平台_设计文档_v0.1.md》

---

## 1. 功能总览

### 1.1 研究管道（真实数据，零播种）

| 环节 | 实现 |
|------|------|
| 股票解析 | 东财 suggest 接口，支持"贵州茅台"或"600519" |
| 研报抓取 | 东财 reportapi，最近 8 份券商研报元数据 |
| 定期报告 | 巨潮资讯网（cninfo）年报/中报/季报列表 |
| PDF 下载 | pdf.dfcfw.com / static.cninfo.com.cn，本地缓存 |
| 深读抽取 | pypdf 抽文字层 → 智能选页（按预算挑信息密度最高的页）→ DeepSeek 结构化抽取 |
| 抽取产物 | 评级、目标价、盈利预测等字段（诚实 null）、语气分（-100~+100）、承诺事项 |
| 审计核验 | 抽取记录逐条回原文比对（纯文本，不花 token），三态判定 |

### 1.2 承诺兑现追踪（E2 核心）

- 定期报告深读时自动抽取**承诺事项**（分红、产能、海外扩张等）入台账，状态 `pending`
- 更新的定期报告发布后，**用新报告原文核验旧承诺**：`fulfilled` / `partial` / `unfulfilled`
- 深读顺序与时序错位（新报告先读）由**反向核验**兜底：旧报告后读时，用库中更新报告文本回核
- 核验后记**信用分快照**：`base 50 + 兑现×12 + 部分×6 − 未兑现×15`，封顶 100；全部 pending 不记分（不编造）

### 1.3 对话 Agent（带引用、可降级）

- 上下文：抽取记录 + 材料清单 + 语气时序 + 回避 Q&A + 档案事实 + 信用分历史
- 回答内嵌 `[m_xxx]` 材料引用，前端解析后只展示实际引用的材料
- 会话持久化到记忆库 L3，支持多轮追问
- **双模式**：LLM 配置时走 LLM；网络失败或未配 key 自动降级规则模式（本地数据直查），对话永不中断

### 1.4 主界面与档案页

- 落地页：研究输入框 + 实时进度日志 + 全库 KPI + 最近提问
- 总表：12 列可排序（材料数/承诺数/兑现率/信用分/语气/回避数/审计率/token），搜索过滤
- 档案页：KPI 卡片、语气折线图、信用分历史、评级分布、承诺环形图、目标价对比、token 消耗、
  承诺台账（可展开看逐字引用）、回避 Q&A 表、材料清单、右侧对话面板
- 每个指标带悬停口径说明（① 徽标，讲清分子分母怎么算）

### 1.5 通用体验

- **三语言**：简体 / 繁體 / English（分析内容保持来源语言不翻译）
- **暗色 / 浅色主题**：金融终端风深色主题，localStorage 记忆
- **三档字号**：A− / A / A+（长者模式），全站 rem 随根字号缩放
- **登录鉴权**：部署版全 API 保护，HMAC 无状态 token（见 §5）

---

## 2. 系统架构

```
┌─────────────────────────── 前端（单页 app.html，无框架） ───────────────────────────┐
│  落地页 / 主界面总表 / 档案页 / 对话面板     三语言 · 主题切换 · 字号 · 登录层        │
└──────────────────────────────────────┬───────────────────────────────────────────┘
                                       │ fetch /api/*（Bearer token / cookie）
┌──────────────────────────────────────▼───────────────────────────────────────────┐
│  FastAPI（app/main.py，553 行）                                                   │
│  ├─ auth 中间件：候选 token 逐一验证（Authorization / X-Auth-Token /               │
│  │                cookie / query 参数），任一通过即放行；豁免 /healthz /ui /auth   │
│  ├─ 用量限额中间件（部署版）：研究/对话/深读/核验类 POST 每日限额                   │
│  └─ 20 个 REST 端点（见 §4）                                                       │
├──────────────────────┬───────────────────────────┬────────────────────────────────┤
│  研究编排 research.py │  深读抽取 extract.py       │  对话 Agent agent.py           │
│  解析→建档→抓列表→   │  智能选页→LLM 抽取→落库   │  组装上下文→LLM/规则→          │
│  预算分配→深读       │  →审计→承诺核验→信用分    │  引用解析→会话持久化            │
├──────────────────────┴───────────────────────────┴────────────────────────────────┤
│  数据源抓取 eastmoney.py（研报+WAF 解题） · cninfo.py（定期报告）                   │
├───────────────────────────────────────────────────────────────────────────────────┤
│  LLM 接入 llm.py：OpenAI 兼容协议（DeepSeek / GLM），未配 key 全链路降级            │
├───────────────────────────────────────────────────────────────────────────────────┤
│  SQLite 双库                        │  后台任务 jobs.py（线程池 + 实时日志轮询）    │
│  materials.db（L0+L1，可重建）      │  记忆库 memory.db（L2 档案/L3 会话/L4 错题本）│
└─────────────────────────────────────┴─────────────────────────────────────────────┘
```

### 2.1 目录结构

```
deepread/
├─ app/
│  ├─ main.py               # FastAPI：20 个端点 + 认证/限额中间件 + 静态页
│  ├─ llm.py                # OpenAI 兼容对话入口（DeepSeek/GLM），返回 {content, tokens}
│  ├─ core/
│  │  ├─ config.py          # 零依赖 .env 加载器
│  │  ├─ auth.py            # 登录鉴权：HMAC 无状态 token + 多路候选验证 + 登录限流
│  │  ├─ agent.py           # 对话 Agent：上下文组装 / 规则模式 / LLM 模式 / 引用解析
│  │  └─ memory.py          # 记忆库访问：档案事实 / 信用分历史
│  ├─ db/
│  │  ├─ connection.py      # 双库 SQLite 连接
│  │  ├─ materials_schema.sql  # L0+L1 七张表
│  │  ├─ memory_schema.sql     # L2+L3+L4 五张表
│  │  └─ seed.py            # schema 建表（演示播种数据已移除，全真实管道）
│  └─ pipeline/
│     ├─ research.py        # 研究编排：解析→建档→抓取→预算分配→深读
│     ├─ extract.py         # 深读抽取 / 审计 Agent / 承诺核验 / 信用分
│     ├─ eastmoney.py       # 东财接口：suggest / 研报列表 / PDF 下载（WAF 解题+重试）
│     ├─ cninfo.py          # 巨潮：定期报告列表 / PDF 下载 / 附件缓存
│     └─ jobs.py            # 后台任务：线程执行 + 实时日志 + 前端轮询
├─ frontend/web/app.html    # 单页前端（1234 行，无框架无构建）
├─ data/                    # materials.db + memory.db（运行时生成，不进 git）
├─ downloads/               # PDF 本地缓存（不进 git）
└─ requirements.txt         # fastapi / uvicorn / pypdf（仅 3 个直接依赖）
```

---

## 3. 数据模型（SQLite 双库）

### 3.1 materials.db —— 材料库（L0 + L1，可由管道重建）

| 表 | 层级 | 内容 |
|----|------|------|
| `companies` | — | 股票代码、中英名、行业（东财自动回填） |
| `documents` | L0 | 原文档索引：标题、来源（broker_report / periodic_report）、页码、深读入选页、PDF 缓存路径 |
| `materials` | L1 | 处理状态（done/pending/failed）+ token 消耗，与 document 一对一 |
| `extraction_records` | L1 | 结构化字段：字段名 / 值（诚实 null）/ 页码 / 审计三态 |
| `promises` | L1 | 承诺台账：内容、分类（capacity/revenue/overseas/other）、期限、逐字引用、核验状态 |
| `tone_points` | L1 | 语气时序：每份材料一个语气分（-100~+100） |
| `qa_pairs` | L1 | 业绩会问答对：相似度、疑似回避标记 |
| `audit_stats` | L1 | 审计聚合：confirmed / mismatch / not_found |

### 3.2 memory.db —— 记忆库（L2 + L3 + L4，积累型）

| 表 | 层级 | 内容 |
|----|------|------|
| `company_facts` | L2 | 公司档案事实，`supersedes` 版本链（修订保留历史，不覆盖） |
| `credit_history` | L2 | 信用分快照 + 变动原因（哪条承诺兑现/失信） |
| `sessions` / `messages` | L3 | 对话会话与消息（含 token 计量） |
| `lessons` | L4 | 错题本：审计失败沉淀的 few-shot 教训 |

**划分原则**：材料库可随时删掉重建（一切来自真实抓取管道）；记忆库是积累型状态，
修订走 supersedes 保留版本链，不随材料重建清空。

---

## 4. API 一览（20 个端点）

| 方法 | 路径 | 功能 |
|------|------|------|
| POST | `/api/auth/login` | 登录（返回 token + Set-Cookie） |
| POST | `/api/auth/logout` | 登出 |
| GET | `/api/auth/check` | 会话有效性检查 |
| GET | `/api/auth/debug` | 临时诊断：回显收到的认证信号（部署排查用） |
| GET | `/api/search` | 股票搜索建议（东财 suggest） |
| POST | `/api/research` | 启动研究任务（后台线程，返回 job_id） |
| GET | `/api/job/{job_id}` | 任务状态 + 实时日志 |
| GET | `/api/companies` | 全库公司聚合（KPI 总表数据源） |
| GET | `/api/company/{code}/overview` | 档案页总览（审计三态、各表计数、token） |
| GET | `/api/company/{code}/promises` | 承诺台账 |
| GET | `/api/company/{code}/tone` | 语气时序 |
| GET | `/api/company/{code}/evasion` | 疑似回避 Q&A |
| GET | `/api/company/{code}/materials` | 材料清单（含 token 消耗） |
| GET | `/api/company/{code}/extractions` | 抽取记录 |
| POST | `/api/company/{code}/verify_promises` | 手动触发承诺核验 |
| POST | `/api/company/{code}/process_all` | 清该公司 pending 积压（批量深读） |
| POST | `/api/company/{code}/audit_all` | 全量审计核验 |
| POST | `/api/company/{code}/chat` | 档案页对话（会话持久化） |
| POST | `/api/research/chat` | 落地页全局对话（跨公司） |
| GET | `/api/material/{material_id}` | 材料详情 |

另有 `GET /` 与 `GET /ui`（单页前端）、`GET /healthz`（健康检查，含 LLM 配置状态）。

---

## 5. 工程难点与解法（踩坑实录）

### 5.1 东财 WAF JS 挑战

`pdf.dfcfw.com` 对无 cookie 的请求返回 ~1KB 的混淆 JS 挑战页（EO_Pay 盾），
伪造浏览器 UA 头也无法绕过。解法：`eastmoney._solve_waf_challenge` 用 **Node 执行挑战脚本**
（stub 掉 `document.cookie` / `location` / `setTimeout`），解出 `EO_Bot_Ssid` cookie 后带 cookie 重试，
成功后缓存 cookie。叠加**全局下载锁 + 串行节流 + 指数退避重试**，并发研究任务不再触发限流。

### 5.2 深读预算分配

只深读研报会导致看板"承诺"列恒为 0（承诺只写在定期报告里）。
`research.run_research` 在预算 ≥2 时**强制为定期报告保留至少 1 席**。

### 5.3 核验时序错位

深读按发布日期 DESC：新报告（三季报）先读、旧报告（中报）后读 →
中报承诺入库时已错过三季报的核验窗口。解法：**反向核验**——旧报告深读完后，
用库中更新的已深读报告文本回核其新承诺（`extract._backfill_verify`）。

### 5.4 公网网关覆盖 Authorization 头

部署平台的反向代理会把请求的 `Authorization` 头**替换成它自己的内部令牌**。
解法：中间件不再"第一个非空就用"，而是收集全部候选
（Authorization / X-Auth-Token / cookie / query 参数）**逐一验证，任一通过即放行**。
登录同时下发 `Set-Cookie`（httponly），浏览器场景由 cookie 承载会话。

### 5.5 多副本部署下的会话共享

有状态 token（存内存 + sqlite）在多副本/多 worker 下不共享，登录后下一个请求可能打到另一副本。
解法：token 改为**自包含 HMAC 签名**（`exp.user.signature`），密钥来自 .env，
任何副本无状态即可验签，两周过期，无需服务端存储。

### 5.6 审计不花 token

审计 Agent 是**纯文本比对**（归一化 + 数值逐 token 宽容匹配）而非再调一次 LLM：
三态判定 confirmed / mismatch / not_found，零 token 成本，可无限次重跑。

---

## 6. 快速开始

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows
pip install -r requirements.txt

python -m uvicorn app.main:app --port 8000
```

- 界面：http://127.0.0.1:8000/（或 `/ui`）
- 健康检查：http://127.0.0.1:8000/healthz
- 默认账号：`demo` / `deepread2026`（可用 .env 的 `AUTH_USER` / `AUTH_PASS` 覆盖）

首次使用：落地页输入股票名称/代码 → 实时日志显示研究进度 → 完成后自动进入档案页。

### 环境变量（复制 `.env.example` 为 `.env`）

| 变量 | 说明 |
|------|------|
| `LLM_PROVIDER` | `deepseek`（默认）或 `glm` |
| `LLM_API_KEY` | 模型 key；未配置时对话降级规则模式，抽取管道不可用 |
| `LLM_MODEL` | 默认 `deepseek-chat` |
| `LLM_API_BASE` | 覆盖默认 API 地址 |
| `AUTH_USER` / `AUTH_PASS` | 登录账号（默认 demo / deepread2026） |

### 公网部署（deepread_deploy/）

`deepread_deploy/` 是部署副本：代码同源 + 额外的用量限额中间件
（研究/对话/深读/核验类 POST 每日 60 次）+ 强口令 + `start.py`（读取平台注入的 `PORT`）。
发布走 WorkBuddy「发布为应用」，单端口 HTTP 服务。

---

## 7. 当前状态与已知边界

**已实现**：真实数据管道全链路（研报 + 定期报告）、承诺台账与跨期核验、信用分、
审计三态、语气时序、回避检测（研报 Q&A）、带引用对话、双模式降级、三语言、
暗色主题、公网部署 + 鉴权 + 限额。

**当前数据规模**：10 家公司、每家约 10 份材料、54 条承诺（跨行业测试集：
白酒/汽车/电池/家电/半导体/银行/元件/出版）。

**已知边界**：

- 兑现率偏低是**真实状态**：多数承诺为 2026 年 8-10 月新发布，尚在履约期内，如实 pending
- 业绩会纪要（earnings_call）来源已预留，互动易/交易所 Q&A 管道未接入
- 引用回跳 PDF 原文页（前端定位到页）未实现，页码已在数据层备好
- 无状态 token 无法服务端吊销：登出仅清客户端，两周自然过期 + 每日限额兜底
