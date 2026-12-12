-- deepread 材料库 schema（materials.db）
-- 存放从真实管道获取的材料及其抽取产物：L0 原文档索引 + L1 结构化记录。
-- 该库可随时由抓取+抽取管道重建，不保存任何会话状态。

CREATE TABLE IF NOT EXISTS companies (
    code            TEXT PRIMARY KEY,        -- 股票代码
    name_zh         TEXT NOT NULL,
    name_en         TEXT NOT NULL,
    sector_zh       TEXT,
    sector_en       TEXT,
    last_processed  TEXT                     -- 最近处理时间 ISO
);

CREATE TABLE IF NOT EXISTS documents (
    id          TEXT PRIMARY KEY,            -- L0 原文档索引
    code        TEXT NOT NULL REFERENCES companies(code),
    title       TEXT NOT NULL,
    source      TEXT,                        -- broker_report / periodic_report / earnings_call
    pub_date    TEXT,
    pages       INTEGER DEFAULT 0,
    read_pages  TEXT,                        -- 深读入选页码 JSON（智能选页产物）
    pdf_path    TEXT,                        -- 本地缓存路径（不进 git）
    ocr_used    INTEGER DEFAULT 0            -- 是否走了视觉轨
);

CREATE TABLE IF NOT EXISTS materials (
    id          TEXT PRIMARY KEY,            -- L1 抽取产物，与 document 一对一
    doc_id      TEXT NOT NULL REFERENCES documents(id),
    status      TEXT DEFAULT 'done',         -- done / pending / failed
    tokens      INTEGER DEFAULT 0,           -- 处理该材料消耗的 token
    processed_at TEXT
);

CREATE TABLE IF NOT EXISTS promises (
    id            TEXT PRIMARY KEY,
    code          TEXT NOT NULL REFERENCES companies(code),
    material_id   TEXT REFERENCES materials(id),
    content_zh    TEXT NOT NULL,             -- 承诺内容（保持来源语言）
    category      TEXT,                      -- capacity / revenue / overseas / other
    pub_date      TEXT,
    due_date      TEXT,
    status        TEXT,                      -- fulfilled / partial / unfulfilled / pending
    page          INTEGER,                   -- 引用页码
    citation      TEXT,                      -- 原文引用（逐字，不翻译）
    verdict_note  TEXT
);

CREATE TABLE IF NOT EXISTS tone_points (
    id          TEXT PRIMARY KEY,
    code        TEXT NOT NULL REFERENCES companies(code),
    material_id TEXT REFERENCES materials(id),
    date        TEXT,
    tone_score  REAL,                        -- 语气分 -100 ~ +100
    note_zh     TEXT
);

CREATE TABLE IF NOT EXISTS qa_pairs (
    id          TEXT PRIMARY KEY,
    code        TEXT NOT NULL REFERENCES companies(code),
    material_id TEXT REFERENCES materials(id),
    question    TEXT NOT NULL,
    answer      TEXT NOT NULL,
    similarity  REAL,                        -- 问题-回答语义相似度 0-1
    flagged     INTEGER DEFAULT 0,           -- 1 = 疑似回避
    page        INTEGER
);

CREATE TABLE IF NOT EXISTS audit_stats (
    material_id TEXT PRIMARY KEY REFERENCES materials(id),
    confirmed   INTEGER DEFAULT 0,
    mismatch    INTEGER DEFAULT 0,
    not_found   INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS extraction_records (
    id          TEXT PRIMARY KEY,
    material_id TEXT NOT NULL REFERENCES materials(id),
    field       TEXT NOT NULL,
    value       TEXT,                        -- 诚实 null 也存
    page        INTEGER,
    status      TEXT                         -- confirmed / mismatch / not_found
);

CREATE INDEX IF NOT EXISTS idx_documents_code ON documents(code);
CREATE INDEX IF NOT EXISTS idx_promises_code ON promises(code);

-- ============================================================
-- Epic A 全文底座：逐页文本 + FTS5 全文检索 + 抽取运行台账
-- ============================================================

-- 逐页原文文本（PDF 文字层提取产物，未截断，供阅读器与 FTS）
CREATE TABLE IF NOT EXISTS document_pages (
    doc_id      TEXT NOT NULL REFERENCES documents(id),
    page        INTEGER NOT NULL,                -- PDF 物理页码（1 基）
    text        TEXT NOT NULL,                   -- 该页文字层全文（扫描件为空串）
    chars       INTEGER DEFAULT 0,
    PRIMARY KEY (doc_id, page)
);

-- FTS5 全文索引（与 document_pages 双写同步）。
-- trigram：支持中文任意 ≥3 字子串检索（unicode61 会把连续汉字当整 token）。
-- 需要 SQLite ≥ 3.34（本机与部署环境 Python 3 自带 3.50 已验证）。
CREATE VIRTUAL TABLE IF NOT EXISTS document_pages_fts USING fts5(
    doc_id UNINDEXED, page UNINDEXED, text, tokenize='trigram'
);

-- 抽取/核验/审计运行台账：每次 LLM 或纯文本运行一条，失败也留痕
CREATE TABLE IF NOT EXISTS extraction_runs (
    id          TEXT PRIMARY KEY,
    material_id TEXT NOT NULL REFERENCES materials(id),
    kind        TEXT NOT NULL,                   -- extract / verify / audit
    status      TEXT NOT NULL,                   -- done / failed
    tokens      INTEGER DEFAULT 0,
    started_at  TEXT,
    finished_at TEXT,
    detail      TEXT                             -- JSON 运行摘要
);
CREATE INDEX IF NOT EXISTS idx_runs_material ON extraction_runs(material_id);

-- ============================================================
-- Epic B 财务数据模型：指标口径定义 + 带来源的财务事实
-- ============================================================

-- 指标口径定义（展示端每个数值的"计算规则提示"数据源）
CREATE TABLE IF NOT EXISTS metric_definitions (
    metric      TEXT PRIMARY KEY,                -- 英文指标键
    name_zh     TEXT NOT NULL,
    unit        TEXT,
    caliber_zh  TEXT,                            -- 口径说明（来自报告哪张表/如何计算）
    formula     TEXT                             -- 计算规则（可空）
);

-- 财务事实：只存报告原文值，口径/来源/报告期/审计状态随行
CREATE TABLE IF NOT EXISTS financial_facts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL,
    metric          TEXT NOT NULL,
    value_raw       TEXT,                        -- 原文值（保持单位与表述，不换算）
    value_num       REAL,                        -- 可解析时归一数值（失败为 NULL，不编造）
    unit            TEXT,
    period          TEXT,                        -- 报告期（YYYY-12-31 等，抽取自报告）
    period_type     TEXT,                        -- annual / interim / q1 / q3
    source_material TEXT,                        -- 来源材料 id
    page            INTEGER,                     -- 引用页码
    caliber_zh      TEXT,                        -- 落库时口径快照
    status          TEXT DEFAULT 'not_found',    -- confirmed / mismatch / not_found（审计回写）
    collected_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_facts_code_metric ON financial_facts(code, metric);

-- ============================================================
-- Epic C 承诺事件化：承诺生命周期事件流水
-- ============================================================

CREATE TABLE IF NOT EXISTS promise_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    promise_id      TEXT NOT NULL REFERENCES promises(id),
    event_type      TEXT NOT NULL,               -- made / verified / expired_unjudged / broken
    event_date      TEXT NOT NULL,               -- 事件日期（YYYY-MM-DD）
    source_material TEXT,                        -- 触发材料（核验用新报告）
    note            TEXT                         -- 事件说明（含页码依据）
);
CREATE INDEX IF NOT EXISTS idx_promise_events ON promise_events(promise_id);
