"""硬度样采集、结果回填与放行戳。"""
from __future__ import annotations

import sqlite3
from typing import Any

from backend.config import (
    JOB_STATUS_DEMOLD,
    JOB_STATUS_RELEASE,
    JOB_STATUS_SCRAP,
    JOB_STATUS_SHADOW,
)
from backend.db import row_to_dict, utc_now
from backend.rules import RuleError, require_non_empty, require_positive
from backend import validators as vld


def list_samples(
    conn: sqlite3.Connection, job_id: int | None = None
) -> list[dict[str, Any]]:
    if job_id:
        rows = conn.execute(
            """
            SELECT s.*, j.job_code, j.status AS job_status,
                   CASE WHEN EXISTS (
                       SELECT 1 FROM wrong_source_records w
                       WHERE w.job_id = j.id AND w.status = '影子错源'
                   ) THEN 1 ELSE 0 END AS wrong_source_active,
                   CASE WHEN EXISTS (
                       SELECT 1 FROM casting_jobs cj
                       JOIN resin_pails p ON p.id = cj.pail_id
                       WHERE cj.id = j.id AND cj.pail_id IS NOT NULL
                         AND p.recipe_id <> cj.recipe_id
                   ) THEN 1 ELSE 0 END AS binding_mismatch
            FROM hardness_samples s
            JOIN casting_jobs j ON j.id = s.job_id
            WHERE s.job_id = ?
            ORDER BY s.id DESC
            """,
            (job_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT s.*, j.job_code, j.status AS job_status,
                   CASE WHEN EXISTS (
                       SELECT 1 FROM wrong_source_records w
                       WHERE w.job_id = j.id AND w.status = '影子错源'
                   ) THEN 1 ELSE 0 END AS wrong_source_active,
                   CASE WHEN EXISTS (
                       SELECT 1 FROM casting_jobs cj
                       JOIN resin_pails p ON p.id = cj.pail_id
                       WHERE cj.id = j.id AND cj.pail_id IS NOT NULL
                         AND p.recipe_id <> cj.recipe_id
                   ) THEN 1 ELSE 0 END AS binding_mismatch
            FROM hardness_samples s
            JOIN casting_jobs j ON j.id = s.job_id
            ORDER BY s.id DESC
            LIMIT 120
            """
        ).fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore[misc]


def take_sample(
    conn: sqlite3.Connection,
    *,
    sample_code: str,
    job_id: int,
    operator: str,
) -> dict[str, Any]:
    code = vld.lint_sample_code(require_non_empty(sample_code, "样号不能为空"))
    job = conn.execute(
        "SELECT * FROM casting_jobs WHERE id = ?", (job_id,)
    ).fetchone()
    if not job:
        raise RuleError("工单不存在")
    dup = conn.execute(
        "SELECT id FROM hardness_samples WHERE sample_code = ?", (code,)
    ).fetchone()
    if dup:
        raise RuleError("样号重复")
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO hardness_samples
        (sample_code, job_id, taken_at, operator, result)
        VALUES (?,?,?,?, '待检')
        """,
        (code, job_id, now, operator),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM hardness_samples WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return row_to_dict(row)  # type: ignore[return-value]


def record_result(
    conn: sqlite3.Connection,
    *,
    sample_id: int,
    shored_hb: float,
    passed: bool,
    operator: str,
) -> dict[str, Any]:
    hb = vld.check_hardness(require_positive(shored_hb, "硬度读数须为正"))
    row = conn.execute(
        "SELECT * FROM hardness_samples WHERE id = ?", (sample_id,)
    ).fetchone()
    if not row:
        raise RuleError("硬度样不存在")
    job = conn.execute("SELECT * FROM casting_jobs WHERE id = ?", (row["job_id"],)).fetchone()
    if job and passed:
        # resincast-12：硬度数若来自错源件（错绑/未升正影子条/已错浇处置），
        # 不得回写为这张工单的合格样。
        open_shadow = conn.execute(
            "SELECT COUNT(*) FROM wrong_source_records WHERE job_id = ? AND status = '影子错源'",
            (row["job_id"],),
        ).fetchone()[0]
        mismatch = 0
        if job["pail_id"]:
            mismatch = conn.execute(
                """
                SELECT COUNT(*) FROM resin_pails p
                WHERE p.id = ? AND p.recipe_id <> ?
                """,
                (job["pail_id"], job["recipe_id"]),
            ).fetchone()[0]
        if open_shadow or mismatch or job["status"] in (JOB_STATUS_SCRAP, JOB_STATUS_SHADOW):
            raise RuleError(
                "该硬度样来自错源件（桶贴与配方卡不符/影子错源未处置/已错浇隔离），"
                "读数不得回写为本工单合格样；请按错浇流程整模报废或影子隔离"
            )
    result = "合格" if passed else "不合格"
    now = utc_now()
    conn.execute(
        """
        UPDATE hardness_samples
        SET shored_hb = ?, result = ?, resulted_at = ?, operator = ?
        WHERE id = ?
        """,
        (hb, result, now, operator, sample_id),
    )
    conn.commit()
    return row_to_dict(
        conn.execute(
            "SELECT * FROM hardness_samples WHERE id = ?", (sample_id,)
        ).fetchone()
    )  # type: ignore[return-value]


def try_mark_release(
    conn: sqlite3.Connection, job_id: int, operator: str
) -> dict[str, Any]:
    job = conn.execute(
        "SELECT * FROM casting_jobs WHERE id = ?", (job_id,)
    ).fetchone()
    if not job:
        raise RuleError("工单不存在")
    if job["status"] != JOB_STATUS_DEMOLD:
        raise RuleError("须先进入待脱模才可盖脱模合格")
    # resincast-12：错源件禁止盖脱模合格、进入合格产量
    ws_block = conn.execute(
        "SELECT COUNT(*) FROM wrong_source_records WHERE job_id = ? AND status = '影子错源'",
        (job_id,),
    ).fetchone()[0]
    mismatch_block = 0
    if job["pail_id"]:
        mismatch_block = conn.execute(
            "SELECT COUNT(*) FROM resin_pails p WHERE p.id = ? AND p.recipe_id <> ?",
            (job["pail_id"], job["recipe_id"]),
        ).fetchone()[0]
    if ws_block or mismatch_block or job["status"] in (JOB_STATUS_SCRAP, JOB_STATUS_SHADOW):
        raise RuleError("错源工单不得盖脱模合格；须先整模报废或影子隔离处置")
    pending = conn.execute(
        """
        SELECT COUNT(*) FROM hardness_samples
        WHERE job_id = ? AND result = '待检'
        """,
        (job_id,),
    ).fetchone()[0]
    if pending:
        raise RuleError("硬度样未全部回传，禁止盖脱模合格")
    if int(job["hardness_prefilled"]):
        raise RuleError("存在未盖章的硬度预填")
    stamp = conn.execute(
        "SELECT * FROM release_stamps WHERE job_id = ?", (job_id,)
    ).fetchone()
    if not stamp:
        conn.execute(
            "INSERT INTO release_stamps (job_id) VALUES (?)", (job_id,)
        )
        stamp = conn.execute(
            "SELECT * FROM release_stamps WHERE job_id = ?", (job_id,)
        ).fetchone()
    if not int(stamp["vacuum_stamp"]) or not int(stamp["hardness_stamp"]):
        raise RuleError("出库戳记不完整：须同时具备真空与硬度双戳")
    now = utc_now()
    conn.execute(
        """
        UPDATE casting_jobs
        SET status = ?, updated_at = ?, operator = ?
        WHERE id = ?
        """,
        (JOB_STATUS_RELEASE, now, operator, job_id),
    )
    conn.commit()
    from backend.casting import jobs as job_svc

    job_svc.append_timeline(conn, job_id, "合格待出", "脱模合格并进入待出库")
    conn.commit()
    return job_svc.get_job(conn, job_id)


def stamp_release(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    vacuum: bool,
    hardness: bool,
    operator: str,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM release_stamps WHERE job_id = ?", (job_id,)
    ).fetchone()
    if not row:
        conn.execute("INSERT INTO release_stamps (job_id) VALUES (?)", (job_id,))
        row = conn.execute(
            "SELECT * FROM release_stamps WHERE job_id = ?", (job_id,)
        ).fetchone()
    now = utc_now()
    conn.execute(
        """
        UPDATE release_stamps
        SET vacuum_stamp = ?, hardness_stamp = ?, stamped_at = ?, operator = ?
        WHERE job_id = ?
        """,
        (
            1 if vacuum else int(row["vacuum_stamp"]),
            1 if hardness else int(row["hardness_stamp"]),
            now,
            operator,
            job_id,
        ),
    )
    conn.commit()
    return row_to_dict(
        conn.execute(
            "SELECT * FROM release_stamps WHERE job_id = ?", (job_id,)
        ).fetchone()
    )  # type: ignore[return-value]