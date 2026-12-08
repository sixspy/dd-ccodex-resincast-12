"""浇注工单查询、建档与时间线。"""
from __future__ import annotations

import sqlite3
from typing import Any

from backend.config import (
    JOB_STATUS_CURING,
    JOB_STATUS_DEMOLD,
    JOB_STATUS_DRAFT,
    JOB_STATUS_POURING,
    JOB_STATUS_RELEASE,
)
from backend.db import row_to_dict, utc_now
from backend.rules import RuleError, require_non_empty
from backend import validators as vld


def _job_row(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT j.*, m.mold_code, m.cavity_name, r.recipe_code, p.pail_code, b.bay_code
        FROM casting_jobs j
        JOIN molds m ON m.id = j.mold_id
        JOIN resin_recipes r ON r.id = j.recipe_id
        LEFT JOIN resin_pails p ON p.id = j.pail_id
        LEFT JOIN cure_bays b ON b.id = j.bay_id
        WHERE j.id = ?
        """,
        (job_id,),
    ).fetchone()
    if not row:
        raise RuleError("工单不存在")
    return row_to_dict(row)  # type: ignore[return-value]


def list_jobs(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    limit: int = 80,
) -> list[dict[str, Any]]:
    limit = max(1, min(limit, 200))
    if status:
        rows = conn.execute(
            """
            SELECT j.*, m.mold_code, r.recipe_code
            FROM casting_jobs j
            JOIN molds m ON m.id = j.mold_id
            JOIN resin_recipes r ON r.id = j.recipe_id
            WHERE j.status = ?
            ORDER BY j.updated_at DESC
            LIMIT ?
            """,
            (status, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT j.*, m.mold_code, r.recipe_code
            FROM casting_jobs j
            JOIN molds m ON m.id = j.mold_id
            JOIN resin_recipes r ON r.id = j.recipe_id
            ORDER BY j.updated_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore[misc]


def get_job(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    return _job_row(conn, job_id)


def timeline(conn: sqlite3.Connection, job_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM job_timeline WHERE job_id = ? ORDER BY id ASC",
        (job_id,),
    ).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore[misc]


def append_timeline(
    conn: sqlite3.Connection, job_id: int, phase: str, message: str
) -> None:
    conn.execute(
        "INSERT INTO job_timeline (job_id, phase, message, at) VALUES (?,?,?,?)",
        (job_id, phase, message, utc_now()),
    )


def create_draft_job(
    conn: sqlite3.Connection,
    *,
    job_code: str,
    mold_id: int,
    recipe_id: int,
    pail_id: int | None,
    is_trial: bool,
    operator: str,
    note: str = "",
) -> dict[str, Any]:
    code = vld.lint_job_code(require_non_empty(job_code, "工单号不能为空"))
    mold = conn.execute("SELECT * FROM molds WHERE id = ?", (mold_id,)).fetchone()
    if not mold:
        raise RuleError("模具不存在")
    recipe = conn.execute(
        "SELECT * FROM resin_recipes WHERE id = ?", (recipe_id,)
    ).fetchone()
    if not recipe:
        raise RuleError("配方不存在")
    if pail_id:
        pail = conn.execute(
            "SELECT * FROM resin_pails WHERE id = ?", (pail_id,)
        ).fetchone()
        if not pail:
            raise RuleError("料桶不存在")
        if int(pail["recipe_id"]) != int(recipe_id):
            raise RuleError("料桶配方与工单配方不一致")
    dup = conn.execute(
        "SELECT id FROM casting_jobs WHERE job_code = ?", (code,)
    ).fetchone()
    if dup:
        raise RuleError("工单号已存在")
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO casting_jobs
        (job_code, mold_id, recipe_id, pail_id, status, is_trial,
         created_at, updated_at, operator, note)
        VALUES (?,?,?,?,?,?,?,?,?,?)
        """,
        (
            code,
            mold_id,
            recipe_id,
            pail_id,
            JOB_STATUS_DRAFT,
            1 if is_trial else 0,
            now,
            now,
            operator,
            note,
        ),
    )
    job_id = int(cur.lastrowid)
    append_timeline(conn, job_id, "建档", f"冷铸工单 {code} 已登记")
    conn.commit()
    return get_job(conn, job_id)


def metrics_buckets(conn: sqlite3.Connection) -> dict[str, int]:
    """仪表盘 KPI 分桶。

    resincast-12：在浇注瓦片不得把错绑工单/未升正影子错源单算进去
    （桶贴与配方卡不一致的工单、挂着「影子错源」条的工单一律剔除）。
    """
    mapping = {
        "pouring": JOB_STATUS_POURING,
        "curing": JOB_STATUS_CURING,
        "demold_pending": JOB_STATUS_DEMOLD,
        "release_ready": JOB_STATUS_RELEASE,
    }
    quarantine_ids = _quarantine_job_ids(conn)
    out: dict[str, int] = {}
    for key, st in mapping.items():
        if key == "pouring" and quarantine_ids:
            marks = ",".join("?" for _ in quarantine_ids)
            n = conn.execute(
                f"SELECT COUNT(*) FROM casting_jobs WHERE status = ? AND id NOT IN ({marks})",
                (st, *sorted(quarantine_ids)),
            ).fetchone()[0]
        else:
            n = conn.execute(
                "SELECT COUNT(*) FROM casting_jobs WHERE status = ?", (st,)
            ).fetchone()[0]
        out[key] = int(n)
    out["draft"] = conn.execute(
        "SELECT COUNT(*) FROM casting_jobs WHERE status = ?", (JOB_STATUS_DRAFT,)
    ).fetchone()[0]
    out["total_active"] = sum(
        out[k] for k in ("pouring", "curing", "demold_pending", "release_ready")
    )
    out["wrong_source_active"] = int(
        conn.execute(
            "SELECT COUNT(*) FROM wrong_source_records WHERE status = '影子错源'"
        ).fetchone()[0]
    )
    out["binding_mismatch"] = len(_mismatch_job_ids(conn))
    return out


def _mismatch_job_ids(conn: sqlite3.Connection) -> set[int]:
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


def _quarantine_job_ids(conn: sqlite3.Connection) -> set[int]:
    """错绑 + 未升正影子条涉及的工单（指标台/报表剔除口径）。"""
    ids = _mismatch_job_ids(conn)
    ids |= {
        int(r[0])
        for r in conn.execute(
            "SELECT DISTINCT job_id FROM wrong_source_records WHERE status = '影子错源'"
        ).fetchall()
    }
    return ids


def reconcile_job(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    """工单页对账口径：正式扣料 vs 影子错源严格分开，影子绝不标成扣料已完成。"""
    job = _job_row(conn, job_id)
    pail_recipe_id = None
    pail_code = job.get("pail_code")
    batch_lot = None
    label_recipe_code = None
    if job.get("pail_id"):
        prow = conn.execute(
            """
            SELECT p.recipe_id, p.batch_lot, r.recipe_code, r.resin_type
            FROM resin_pails p JOIN resin_recipes r ON r.id = p.recipe_id
            WHERE p.id = ?
            """,
            (job["pail_id"],),
        ).fetchone()
        if prow:
            pail_recipe_id = int(prow["recipe_id"])
            batch_lot = prow["batch_lot"]
            label_recipe_code = prow["recipe_code"]
    binding_mismatch = bool(
        job.get("pail_id") and pail_recipe_id is not None and pail_recipe_id != int(job["recipe_id"])
    )

    agg = conn.execute(
        "SELECT COALESCE(SUM(kg), 0) AS kg, COUNT(*) AS n FROM pail_deductions WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    official_kg = round(float(agg["kg"] or 0.0), 3)
    official_lines = [
        row_to_dict(r)
        for r in conn.execute(
            "SELECT * FROM pail_deductions WHERE job_id = ? ORDER BY id", (job_id,)
        ).fetchall()
    ]

    shadow_row = conn.execute(
        """
        SELECT w.*, p.pail_code, pr.recipe_code AS pail_recipe_code,
               rr.recipe_code AS job_recipe_code
        FROM wrong_source_records w
        JOIN resin_pails p ON p.id = w.pail_id
        JOIN resin_recipes pr ON pr.id = w.pail_recipe_id
        JOIN resin_recipes rr ON rr.id = w.recipe_id
        WHERE w.job_id = ? AND w.status = '影子错源'
        ORDER BY w.id DESC LIMIT 1
        """,
        (job_id,),
    ).fetchone()
    shadow = row_to_dict(shadow_row) if shadow_row else None

    if shadow is not None:
        deduction_status = "影子错源·未升正"
    elif official_kg > 0:
        deduction_status = "正式扣料已完成"
    elif float(job.get("pour_weight_g") or 0) > 0:
        deduction_status = "已称重·扣料未入正式账"
    else:
        deduction_status = "未扣料"

    return {
        "job_id": job_id,
        "job_code": job["job_code"],
        "status": job["status"],
        "recipe_id": int(job["recipe_id"]),
        "recipe_code": job.get("recipe_code"),
        "pail_id": job.get("pail_id"),
        "pail_code": pail_code,
        "batch_lot": batch_lot,
        "label_recipe_code": label_recipe_code,
        "binding_mismatch": binding_mismatch,
        "official_deducted": official_kg > 0,
        "official_kg": official_kg,
        "official_line_count": int(agg["n"] or 0),
        "official_lines": official_lines,
        "shadow": shadow,
        "wrong_source_active": shadow is not None,
        "deduction_status": deduction_status,
    }


def rebind_job_pail(
    conn: sqlite3.Connection, *, job_id: int, pail_id: int, operator: str
) -> dict[str, Any]:
    """改对绑定：把工单改绑到桶贴配方与工单配方卡一致的料桶（乙写法升正前置）。"""
    job = _job_row(conn, job_id)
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
    if int(pail["recipe_id"]) != int(job["recipe_id"]):
        raise RuleError(
            "改绑被拒：目标桶桶贴配方与工单配方卡仍不一致——"
            f"桶 {pail['pail_code']} 是 {pail['recipe_code']}，工单 {job['job_code']} 要 "
            f"{job['recipe_code']}"
        )
    now = utc_now()
    conn.execute(
        "UPDATE casting_jobs SET pail_id = ?, updated_at = ?, operator = ? WHERE id = ?",
        (pail_id, now, operator, job_id),
    )
    append_timeline(
        conn,
        job_id,
        "改对绑定",
        f"工单改绑 {pail['pail_code']}（桶贴 {pail['recipe_code']}，批次 {pail['batch_lot']}），"
        "桶贴与配方卡一致",
    )
    conn.commit()
    return get_job(conn, job_id)


def mark_demold_checked(conn: sqlite3.Connection, job_id: int, operator: str) -> dict[str, Any]:
    job = _job_row(conn, job_id)
    if job["status"] != JOB_STATUS_DEMOLD:
        raise RuleError("仅待脱模工单可点检")
    conn.execute(
        "UPDATE casting_jobs SET demold_checked = 1, updated_at = ?, operator = ? WHERE id = ?",
        (utc_now(), operator, job_id),
    )
    append_timeline(conn, job_id, "脱模点检", "脱模点检已完成")
    conn.commit()
    return get_job(conn, job_id)


def archive_job(conn: sqlite3.Connection, job_id: int, operator: str) -> dict[str, Any]:
    job = _job_row(conn, job_id)
    if job["status"] not in (JOB_STATUS_POURING, JOB_STATUS_CURING):
        raise RuleError("仅浇注或固化中的工单可归档浇注段")
    conn.execute(
        "UPDATE casting_jobs SET archived = 1, updated_at = ?, operator = ? WHERE id = ?",
        (utc_now(), operator, job_id),
    )
    append_timeline(conn, job_id, "浇注归档", "浇注段已归档，配比点锁定")
    conn.commit()
    return get_job(conn, job_id)