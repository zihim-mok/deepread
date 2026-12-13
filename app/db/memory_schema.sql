-- deepread 记忆库 schema（memory.db）
-- 存放跨会话长期状态：L2 公司档案、L3 会话、L4 错题本。
-- 该库是积累型状态，不随材料重建而清空；修订走 supersedes 保留版本链。

CREATE TABLE IF NOT EXISTS company_facts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL,           -- 股票代码（跨库引用，不设外键）
    entity          TEXT NOT NULL,           -- 实体：company / management / product ...
    fact_key        TEXT NOT NULL,
    fact_value      TEXT NOT NULL,
    source_material TEXT,                    -- 来源材料 id
    valid_from      TEXT,                    -- 事实生效时间
    superseded_by   INTEGER,                 -- 被新事实取代时指向新事实 id，NULL = 当前有效
    created_at      TEXT
);

CREATE TABLE IF NOT EXISTS credit_history (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    code    TEXT NOT NULL,
    score   REAL NOT NULL,                   -- 信用分快照 0-100
    as_of   TEXT NOT NULL,
    reason  TEXT                             -- 变动原因（哪条承诺兑现/失信）
);

CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT,
    started_at  TEXT,
    last_active TEXT,
    compressed  INTEGER DEFAULT 0,           -- 1 = 已蒸馏进档案层
    username    TEXT,                        -- V2.2: 会话归属用户（隔离）
    title       TEXT,                        -- V2.2: 会话标题
    pinned      INTEGER DEFAULT 0,
    archived    INTEGER DEFAULT 0,
    doc_id      TEXT                         -- V2.2: 文档范围会话（Reader）
);

CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    role       TEXT NOT NULL,                -- user / assistant
    content    TEXT NOT NULL,
    tokens     INTEGER DEFAULT 0,
    created_at TEXT,
    citations  TEXT,                         -- V2.2: 结构化引用 JSON
    meta       TEXT,
    model      TEXT
);

CREATE TABLE IF NOT EXISTS lessons (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    scope      TEXT NOT NULL,                -- extract / audit / crawl
    lesson     TEXT NOT NULL,                -- few-shot 教训文本
    source     TEXT,                         -- 来自哪次审计失败
    created_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_facts_code ON company_facts(code);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id);
