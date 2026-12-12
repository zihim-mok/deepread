"""演示数据播种（固定内容，结果可复现）。

注意：本库数据为演示占位数据，用于跑通界面与接口；
真实数据由抓取 + 抽取管道写入后替换，接口与表结构不变。
"""
from __future__ import annotations

import pathlib
import sqlite3

from app.db.connection import DATA_DIR, MATERIALS_DB, MEMORY_DB

HERE = pathlib.Path(__file__).resolve().parent


def _apply_schema(conn: sqlite3.Connection, schema_name: str) -> None:
    schema = (HERE / schema_name).read_text(encoding="utf-8")
    conn.executescript(schema)


def seed_materials(conn: sqlite3.Connection) -> None:
    companies = [
        ("000338", "潍柴动力", "Weichai Power", "动力机械", "Machinery", "2026-11-20"),
        ("300750", "宁德时代", "CATL", "电池制造", "Battery", "2026-11-25"),
        ("600519", "贵州茅台", "Kweichow Moutai", "白酒", "Liquor", "2026-11-28"),
    ]
    conn.executemany(
        "INSERT INTO companies VALUES (?,?,?,?,?,?)", companies
    )

    docs = [
        ("d1", "000338", "2025年年度报告", "periodic_report", "2026-03-28", 240),
        ("d2", "000338", "国金证券-潍柴动力深度报告", "broker_report", "2026-11-23", 32),
        ("d3", "300750", "2025年年度报告", "periodic_report", "2026-04-10", 260),
        ("d4", "300750", "2026年半年度业绩说明会纪要", "earnings_call", "2026-09-05", 18),
        ("d5", "600519", "2026年三季报", "periodic_report", "2026-10-28", 120),
    ]
    conn.executemany("INSERT INTO documents VALUES (?,?,?,?,?,?,NULL,0)", docs)

    mats = [
        ("m1", "d1", "done", 8200),
        ("m2", "d2", "done", 3100),
        ("m3", "d3", "done", 9100),
        ("m4", "d4", "done", 2600),
        ("m5", "d5", "done", 4800),
    ]
    conn.executemany("INSERT INTO materials VALUES (?,?,?,?,'2026-12-01T10:00:00')", mats)

    promises = [
        ("p1", "000338", "m1", "2026年海外收入占比提升至 15%", "overseas", "2026-03-28", "2026-12-31", "pending", 47,
         "公司计划持续深耕海外市场，目标 2026 年海外收入占比达到 15%", None),
        ("p2", "000338", "m1", "大缸径发动机产能扩张 30%", "capacity", "2026-03-28", "2026-06-30", "fulfilled", 52,
         "公司将于上半年内完成大缸径发动机产线扩建，产能提升约 30%", "半年报产能数据显示扩建已完成"),
        ("p3", "300750", "m3", "2026 年营业收入目标 4,500 亿元", "revenue", "2026-04-10", "2026-12-31", "pending", 33,
         "管理层维持全年营业收入 4,500 亿元的经营目标", None),
        ("p4", "300750", "m3", "毛利率回升至 25% 以上", "revenue", "2026-04-10", "2026-12-31", "partial", 35,
         "随着原材料价格回落，毛利率有望回升至 25% 以上", "三季报毛利率 24.2%，接近但未达标"),
        ("p5", "600519", "m5", "全年营业收入较上年增长 9%", "revenue", "2026-10-28", "2026-12-31", "pending", 8,
         "公司预计实现营业总收入较上年度增长 9% 左右", None),
    ]
    conn.executemany(
        "INSERT INTO promises VALUES (?,?,?,?,?,?,?,?,?,?,?)", promises
    )

    tone = [
        ("t1", "000338", "m1", "2026-03-28", 42, "年报展望乐观"),
        ("t2", "000338", "m2", "2026-11-23", 55, "研报观点积极"),
        ("t3", "300750", "m3", "2026-04-10", 30, "年报口径谨慎乐观"),
        ("t4", "300750", "m4", "2026-09-05", 12, "业绩会问答偏保守"),
        ("t5", "600519", "m5", "2026-10-28", 48, "三季报表述平稳"),
    ]
    conn.executemany("INSERT INTO tone_points VALUES (?,?,?,?,?,?)", tone)

    qa = [
        ("q1", "300750", "m4", "碳酸锂价格回升对下半年毛利率的影响有多大？",
         "公司始终坚持技术降本，持续推动供应链协同与工艺优化。", 0.31, 1, 6),
        ("q2", "300750", "m4", "海外产能建设进展如何？匈牙利工厂何时投产？",
         "匈牙利项目按计划推进中，预计 2027 年一季度逐步投产。", 0.82, 0, 9),
        ("q3", "000338", "m2", "重卡行业周期下行对公司现金流的真实压力有多大？",
         "公司经营质量稳健，现金流管理一贯保持审慎。", 0.38, 1, 14),
    ]
    conn.executemany("INSERT INTO qa_pairs VALUES (?,?,?,?,?,?,?,?)", qa)

    audit = [
        ("m1", 34, 1, 2),
        ("m2", 18, 0, 1),
        ("m3", 41, 2, 3),
        ("m4", 9, 0, 0),
        ("m5", 22, 0, 1),
    ]
    conn.executemany("INSERT INTO audit_stats VALUES (?,?,?,?)", audit)

    ext = [
        ("e1", "m2", "target_price", "21.50", 18, "confirmed"),
        ("e2", "m2", "eps_forecast_2026", "1.28", 18, "confirmed"),
        ("e3", "m2", "wacc", None, None, "not_found"),
        ("e4", "m1", "revenue_2025", "1_858亿元", 12, "confirmed"),
        ("e5", "m3", "net_profit_q1", "105.1亿元", 15, "confirmed"),
    ]
    conn.executemany("INSERT INTO extraction_records VALUES (?,?,?,?,?,?)", ext)


def seed_memory(conn: sqlite3.Connection) -> None:
    """记忆库：档案事实（含一条 supersedes 链）、信用分历史、错题本。"""
    facts = [
        # 当前有效：海外占比目标 15%
        ("000338", "company", "overseas_target", "海外收入占比 15%（2026 年）", "m1", "2026-03-28", None),
        # 旧版本：曾被 12% 目标取代
        ("000338", "company", "overseas_target", "海外收入占比 12%（2026 年）", "d0", "2025-08-01", 1),
        ("300750", "management", "risk_attitude", "业绩会口径偏保守，多次以技术降本回应成本追问", "m4", "2026-09-05", None),
        ("600519", "company", "revenue_target", "营收年增速目标 9%", "m5", "2026-10-28", None),
    ]
    conn.executemany(
        "INSERT INTO company_facts (code,entity,fact_key,fact_value,source_material,valid_from,superseded_by)"
        " VALUES (?,?,?,?,?,?,?)",
        facts,
    )
    # 把第一条事实标记为被 p1 行（id=1）之后的最新版本取代——演示 supersedes 链
    conn.execute(
        "UPDATE company_facts SET superseded_by = 1 WHERE id = 2"
    )

    credit = [
        ("000338", 78, "2026-06-30", "产能扩张承诺按期兑现"),
        ("300750", 65, "2026-10-28", "毛利率目标部分兑现，扣 5 分"),
        ("600519", 82, "2026-10-28", "近年承诺全部兑现"),
    ]
    conn.executemany(
        "INSERT INTO credit_history (code,score,as_of,reason) VALUES (?,?,?,?)", credit
    )

    lessons = [
        ("extract", "页码引用需对 PDF 封面偏移做 ±1 容忍，否则 confirmed 率虚低", "audit#18"),
        ("audit", "单位换算类字段（亿元/万元）由代码归一，模型只抽原文数值", "audit#07"),
    ]
    conn.executemany(
        "INSERT INTO lessons (scope,lesson,source) VALUES (?,?,?)", lessons
    )


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="seed demo data (destructive)")
    parser.add_argument("--force", action="store_true",
                        help="重建已存在的演示库（会删除库内现有数据）")
    args = parser.parse_args()
    DATA_DIR.mkdir(exist_ok=True)
    mats = _apply_and_open(MATERIALS_DB, "materials_schema.sql", force=args.force)
    seed_materials(mats)
    mats.commit()
    mats.close()

    mem = _apply_and_open(MEMORY_DB, "memory_schema.sql", force=args.force)
    seed_memory(mem)
    mem.commit()
    mem.close()
    print(f"seeded: {MATERIALS_DB}")
    print(f"seeded: {MEMORY_DB}")


def _apply_and_open(db_path: pathlib.Path, schema_name: str,
                    force: bool = False) -> sqlite3.Connection:
    """打开库并套用 schema。DR-16 止损：库文件已存在且有数据时默认拒绝
    播种（防止一条命令清空真实管道数据），仅显式 force=True 才重建。"""
    if db_path.exists() and not force:
        existing = sqlite3.connect(db_path)
        try:
            tables = {r[0] for r in existing.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            has_data = False
            for t in ("documents", "materials", "promises"):
                if t in tables:
                    n = existing.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    if n:
                        has_data = True
                        break
        finally:
            existing.close()
        if has_data:
            raise SystemExit(
                f"refusing to seed: {db_path} already contains data "
                f"(pass --force to rebuild the demo database)")
    elif db_path.exists():
        db_path.unlink()  # 显式 force：演示库重建
    conn = sqlite3.connect(db_path)
    _apply_schema(conn, schema_name)
    return conn


if __name__ == "__main__":
    main()
