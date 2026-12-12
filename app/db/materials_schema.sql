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
