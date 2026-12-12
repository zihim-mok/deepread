"""L2 公司档案层访问：跨会话事实（supersedes 治理）与信用分历史。"""
from __future__ import annotations

import datetime
import sqlite3

from app.db.connection import get_memory_conn


def get_valid_facts(code: str, entity: str | None = None) -> list[sqlite3.Row]:
    """当前有效事实：superseded_by 为空即最新版本，历史版本可顺链追溯。"""
    conn = get_memory_conn()
    try:
        sql = "SELECT * FROM company_facts WHERE code = ? AND superseded_by IS NULL"
        params: list = [code]
        if entity:
            sql += " AND entity = ?"
            params.append(entity)
        return conn.execute(sql + " ORDER BY valid_from", params).fetchall()
    finally:
        conn.close()


def add_fact(code: str, entity: str, fact_key: str, fact_value: str,
             source_material: str | None) -> int:
    """写入新事实并自动 supersedes 同 key 的旧事实，保留版本链。"""
    conn = get_memory_conn()
    try:
        cur = conn.execute(
            "INSERT INTO company_facts (code,entity,fact_key,fact_value,source_material,"
            "valid_from,created_at) VALUES (?,?,?,?,?,?,?)",
            (code, entity, fact_key, fact_value, source_material,
             datetime.date.today().isoformat(), datetime.datetime.now().isoformat()),
        )
        new_id = cur.lastrowid
        conn.execute(
            "UPDATE company_facts SET superseded_by = ? "
            "WHERE code = ? AND fact_key = ? AND superseded_by IS NULL AND id != ?",
            (new_id, code, fact_key, new_id),
        )
        conn.commit()
        return int(new_id)
    finally:
        conn.close()


def get_credit_history(code: str) -> list[sqlite3.Row]:
    conn = get_memory_conn()
    try:
        return conn.execute(
            "SELECT * FROM credit_history WHERE code = ? ORDER BY as_of", (code,)
        ).fetchall()
    finally:
        conn.close()


def record_credit(code: str, score: float, reason: str) -> None:
    """记信用分。同一天重复记分只更新当天那条，避免历史被刷屏。"""
    conn = get_memory_conn()
    try:
        today = datetime.date.today().isoformat()
        row = conn.execute(
            "SELECT id FROM credit_history WHERE code = ? AND as_of = ?",
            (code, today)).fetchone()
        if row:
            conn.execute(
                "UPDATE credit_history SET score = ?, reason = ? WHERE id = ?",
                (score, reason, row["id"]))
        else:
            conn.execute(
                "INSERT INTO credit_history (code,score,as_of,reason) VALUES (?,?,?,?)",
                (code, score, today, reason))
        conn.commit()
    finally:
        conn.close()
