"""resincast-12 · 乙写法：错绑出料先落影子错源条。

边界（两边不得混用）：
  * 影子条是隔离/待对账记录，不是正式扣料：创建时绝不写 pail_deductions、
    绝不改 resin_pails.remain_kg；
  * 工单页对账只能把它显示为「影子错源·未升正」，不得标成「扣料已完成」；
  * 桶与配方改对（工单改绑到与配方卡一致的料桶）之后，promote_shadow
    在同一个 BEGIN IMMEDIATE 事务内原子升正：正式台账行落到改对后的桶、
    余量扣减、影子条置「已升正」；升正幂等（已升正/已报废不得重复）。
"""
from __future__ import annotations

import sqlite3
import uuid
from typing import Any

from backend.db import immediate_transaction, row_to_dict, utc_now
from backend.rules import RuleError

STATUS_OPEN = "影子错源"
STATUS_PROMOTED = "已升正"
STATUS_SCRAPPED = "已报废"

RECON_STATUS_SHADOW = "影子错源·未升正"
RECON_STATUS_OFFICIAL = "正式扣料已完成"


def _fetch_job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    job = conn.execute("SELECT * FROM casting_jobs WHERE id = ?", (job_id,)).fetchone()
    if not job:
        raise RuleError("工单不存在")
    return job


def _fetch_pail(conn: sqlite3.Connection, pail_id: int) -> sqlite3.Row:
    pail = conn.execute(
        """
        SELECT p.*, r.recipe_code, r.resin_type
        FROM resin_pails p JOIN resin_recipes r ON r.id = p.recipe_id
        WHERE p.id = ?
        """,
        (pail_id,),
    ).fetchone()
    if not pail:
        raise RuleError("料桶不存在")
    return pail


def create_shadow_record(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    amount_g: float = 0.0,
    evidence: str = "",
    operator: str = "",
    pail_id: int | None = None,
) -> dict[str, Any]:
    """登记一条影子错源条。仅当桶贴配方与工单配方卡确实不符时允许。"""
    job = _fetch_job(conn, job_id)
    target_pail_id = int(pail_id or job["pail_id"] or 0)
    if not target_pail_id:
        raise RuleError("工单未绑定料桶，无法登记错源条")
    pail = _fetch_pail(conn, target_pail_id)
    job_recipe = conn.execute(
        "SELECT * FROM resin_recipes WHERE id = ?", (job["recipe_id"],)
    ).fetchone()
    if not job_recipe:
        raise RuleError("工单配方卡不存在")

    if int(pail["recipe_id"]) == int(job["recipe_id"]):
        raise RuleError("桶贴与配方卡一致，应走正式扣料写口，不得落影子错源条")

    now = utc_now()
    record_code = f"WS-RC12-{uuid.uuid4().hex[:10].upper()}"
    cur = conn.execute(
        """
        INSERT INTO wrong_source_records
        (record_code, job_id, pail_id, recipe_id, pail_recipe_id, batch_lot,
         amount_g, status, evidence, created_at, updated_at, operator)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            record_code,
            job_id,
            target_pail_id,
            int(job["recipe_id"]),
            int(pail["recipe_id"]),
            pail["batch_lot"],
            float(amount_g or 0.0),
            STATUS_OPEN,
            evidence or "现场发现桶贴与配方卡不一致",
            now,
            now,
            operator,
        ),
    )
    record_id = int(cur.lastrowid)

    # 工单备注留下错源锚点（追加，绝不改写成正常浇注）
    anchor = (
        f"[错源 resincast-12] 桶 {pail['pail_code']} 桶贴为{pail['resin_type']} {pail['recipe_code']}"
        f"（批次 {pail['batch_lot']}）被错绑到配方卡 {job_recipe['recipe_code']}"
        f"（{job_recipe['resin_type']}）工单；影子条 {record_code} 已隔离待对账"
    )
    old_note = (job["note"] or "").strip()
    merged = f"{old_note} | {anchor}" if old_note and anchor not in old_note else (old_note or anchor)
    conn.execute(
        "UPDATE casting_jobs SET note = ?, updated_at = ?, operator = ? WHERE id = ?",
        (merged, now, operator or job["operator"], job_id),
    )
    conn.execute(
        "INSERT INTO job_timeline (job_id, phase, message, at) VALUES (?,?,?,?)",
        (job_id, "影子错源", anchor, now),
    )
    conn.commit()
    return get_shadow_record(conn, record_id)  # type: ignore[return-value]


def get_shadow_record(conn: sqlite3.Connection, record_id: int) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT w.*, j.job_code, p.pail_code,
               rr.recipe_code AS job_recipe_code,
               pr.recipe_code AS pail_recipe_code,
               pp.pail_code AS promoted_pail_code
        FROM wrong_source_records w
        JOIN casting_jobs j ON j.id = w.job_id
        JOIN resin_pails p ON p.id = w.pail_id
        JOIN resin_recipes rr ON rr.id = w.recipe_id
        JOIN resin_recipes pr ON pr.id = w.pail_recipe_id
        LEFT JOIN resin_pails pp ON pp.id = w.promoted_pail_id
        WHERE w.id = ?
        """,
        (record_id,),
    ).fetchone()
    if not row:
        raise RuleError("影子错源条不存在")
    return row_to_dict(row)  # type: ignore[return-value]


def list_shadow_records(
    conn: sqlite3.Connection, *, status: str | None = None, job_id: int | None = None
) -> list[dict[str, Any]]:
    sql = """
        SELECT w.*, j.job_code, p.pail_code,
               rr.recipe_code AS job_recipe_code,
               pr.recipe_code AS pail_recipe_code,
               pp.pail_code AS promoted_pail_code
        FROM wrong_source_records w
        JOIN casting_jobs j ON j.id = w.job_id
        JOIN resin_pails p ON p.id = w.pail_id
        JOIN resin_recipes rr ON rr.id = w.recipe_id
        JOIN resin_recipes pr ON pr.id = w.pail_recipe_id
        LEFT JOIN resin_pails pp ON pp.id = w.promoted_pail_id
        WHERE 1=1
    """
    args: list[Any] = []
    if status:
        sql += " AND w.status = ?"
        args.append(status)
    if job_id:
        sql += " AND w.job_id = ?"
        args.append(job_id)
    sql += " ORDER BY w.id DESC LIMIT 200"
    return [row_to_dict(r) for r in conn.execute(sql, args).fetchall()]  # type: ignore[misc]


def has_open_shadow(conn: sqlite3.Connection, job_id: int) -> bool:
    return (
        conn.execute(
            "SELECT COUNT(*) FROM wrong_source_records WHERE job_id = ? AND status = ?",
            (job_id, STATUS_OPEN),
        ).fetchone()[0]
        > 0
    )


def open_shadow_job_ids(conn: sqlite3.Connection) -> set[int]:
    return {
        int(r[0])
        for r in conn.execute(
            "SELECT DISTINCT job_id FROM wrong_source_records WHERE status = ?", (STATUS_OPEN,)
        ).fetchall()
    }


def mismatch_job_ids(conn: sqlite3.Connection) -> set[int]:
    """桶贴配方与工单配方卡不一致的工单集合（通读两侧绑定）。"""
    return {
        int(r[0])
        for r in conn.execute(
            """
            SELECT j.id FROM casting_jobs j
            JOIN resin_pails p ON p.id = j.pail_id
            WHERE j.pail_id IS NOT NULL AND p.recipe_id <> j.recipe_id
            """
        ).fetchall()
    }


def promote_shadow(
    conn: sqlite3.Connection,
    *,
    record_id: int,
    operator: str,
    corrected_pail_id: int | None = None,
) -> dict[str, Any]:
    """桶与配方改对之后，把影子条原子升正为正式扣料。"""
    from backend.inventory import pails as pail_svc

    with immediate_transaction(conn):
        rec = conn.execute(
            "SELECT * FROM wrong_source_records WHERE id = ?", (record_id,)
        ).fetchone()
        if not rec:
            raise RuleError("影子错源条不存在")
        if rec["status"] != STATUS_OPEN:
            raise RuleError(f"影子错源条已处置（{rec['status']}），不得重复升正")

        job = _fetch_job(conn, int(rec["job_id"]))
        target_pail_id = int(corrected_pail_id or job["pail_id"] or 0)
        if not target_pail_id:
            raise RuleError("改对绑定前必须指定/重绑正确料桶")
        target_pail = _fetch_pail(conn, target_pail_id)
        if int(target_pail["recipe_id"]) != int(job["recipe_id"]):
            raise RuleError(
                "桶与配方尚未改对，禁止原子升正："
                f"目标桶 {target_pail['pail_code']} 桶贴为 {target_pail['recipe_code']}，"
                f"工单 {job['job_code']} 配方卡要求 recipe_id={job['recipe_id']}"
            )

        amount_g = float(rec["amount_g"] or 0.0)
        if amount_g <= 0:
            raise RuleError("影子错源条缺少出料量，无法升正为正式扣料")
        used_kg = round(amount_g / 1000.0, 6)

        # 正式扣料写口（同一事务；kind=影子升正，台账可追溯回影子条）
        pail_svc.apply_official_deduction(
            conn,
            job_id=int(job["id"]),
            pail_id=target_pail_id,
            recipe_id=int(job["recipe_id"]),
            used_kg=used_kg,
            operator=operator,
            kind="影子升正",
            ref_type="wrong_source",
            ref_id=record_id,
        )

        now = utc_now()
        conn.execute(
            """
            UPDATE wrong_source_records
            SET status = ?, promoted_pail_id = ?, promoted_at = ?, resolved_at = ?,
                updated_at = ?, operator = ?
            WHERE id = ?
            """,
            (STATUS_PROMOTED, target_pail_id, now, now, now, operator, record_id),
        )
        conn.execute(
            "INSERT INTO job_timeline (job_id, phase, message, at) VALUES (?,?,?,?)",
            (
                int(job["id"]),
                "影子升正",
                f"错源条 {rec['record_code']} 绑定改对后原子升正："
                f"正式扣 {used_kg}kg 落 {target_pail['pail_code']}（批次 {target_pail['batch_lot']}）",
                now,
            ),
        )
    return get_shadow_record(conn, record_id)


def scrap_shadow(conn: sqlite3.Connection, *, record_id: int, operator: str) -> dict[str, Any]:
    """错模整模报废时把影子条置已报废（不产生正式扣料）。"""
    with immediate_transaction(conn):
        rec = conn.execute("SELECT * FROM wrong_source_records WHERE id = ?", (record_id,)).fetchone()
        if not rec:
            raise RuleError("影子错源条不存在")
        if rec["status"] != STATUS_OPEN:
            raise RuleError(f"影子错源条已处置（{rec['status']}）")
        now = utc_now()
        conn.execute(
            "UPDATE wrong_source_records SET status=?, resolved_at=?, updated_at=?, operator=? WHERE id=?",
            (STATUS_SCRAPPED, now, now, operator, record_id),
        )
    return get_shadow_record(conn, record_id)
