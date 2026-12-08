"""动作向 API：开浇注、占模具、状态推进。"""
from __future__ import annotations

import sqlite3
import threading
from typing import Any

from backend.casting import jobs as job_svc
from backend.config import (
    JOB_STATUS_CURING,
    JOB_STATUS_DEMOLD,
    JOB_STATUS_DRAFT,
    JOB_STATUS_POURING,
    JOB_STATUS_SCRAP,
    JOB_STATUS_SHADOW,
)
from backend.cure import bays as bay_svc
from backend.db import immediate_transaction, utc_now
from backend.inventory import pails as pail_svc
from backend.rules import RuleError, require_non_empty, require_positive
from backend import validators as vld

# 扣料写口进程内串行锁：FastAPI 同步端点跑在 threadpool，而应用层共用一个
# sqlite 连接；该锁保证同一扣料事务块在进程内不交叉。跨进程/多连接的并发
# 安全仍由事务内 BEGIN IMMEDIATE 写锁 + busy_timeout 兜底（见 rc_f12_lot_race）。
_POUR_TX_LOCK = threading.Lock()


def claim_mold(
    conn: sqlite3.Connection,
    *,
    mold_id: int,
    job_id: int,
    lane: str,
    operator: str,
) -> dict[str, Any]:
    lane_val = vld.lint_lane(require_non_empty(lane, "车道不能为空"))
    mold = conn.execute("SELECT * FROM molds WHERE id = ?", (mold_id,)).fetchone()
    if not mold:
        raise RuleError("模具不存在")
    job = job_svc.get_job(conn, job_id)
    if int(job["mold_id"]) != int(mold_id):
        raise RuleError("工单与模具不匹配")
    active = conn.execute(
        """
        SELECT * FROM mold_claims
        WHERE mold_id = ? AND active = 1 AND job_id <> ?
        """,
        (mold_id, job_id),
    ).fetchone()
    if active:
        raise RuleError("同模具双路抢占用：已有活动占用")
    own = conn.execute(
        """
        SELECT * FROM mold_claims
        WHERE mold_id = ? AND job_id = ? AND active = 1
        """,
        (mold_id, job_id),
    ).fetchone()
    if own:
        return {"ok": True, "claim_id": own["id"], "message": "已占用"}
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO mold_claims (mold_id, job_id, lane, claimed_by, claimed_at, active)
        VALUES (?,?,?,?,?,1)
        """,
        (mold_id, job_id, lane_val, operator, now),
    )
    conn.execute(
        "UPDATE molds SET status = '占用', last_job_id = ? WHERE id = ?",
        (job_id, mold_id),
    )
    job_svc.append_timeline(conn, job_id, "占模", f"模具 {mold['mold_code']} 车道 {lane_val}")
    conn.commit()
    return {"ok": True, "claim_id": cur.lastrowid}


def release_mold_claim(conn: sqlite3.Connection, job_id: int, operator: str) -> None:
    rows = conn.execute(
        "SELECT * FROM mold_claims WHERE job_id = ? AND active = 1", (job_id,)
    ).fetchall()
    if not rows:
        return
    now = utc_now()
    for row in rows:
        conn.execute(
            """
            UPDATE mold_claims SET active = 0, released_at = ? WHERE id = ?
            """,
            (now, row["id"]),
        )
        conn.execute(
            "UPDATE molds SET status = '空闲' WHERE id = ?", (row["mold_id"],)
        )
    job_svc.append_timeline(conn, job_id, "释模", "模具占用已释放")
    conn.commit()


def start_pour(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    vacuum_kpa: float,
    clamp_ok: bool,
    operator: str,
) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] not in (JOB_STATUS_DRAFT, JOB_STATUS_POURING):
        raise RuleError("当前状态不允许开浇注")
    mold = conn.execute("SELECT * FROM molds WHERE id = ?", (job["mold_id"],)).fetchone()
    if not mold:
        raise RuleError("模具不存在")
    if not int(mold["vacuum_line_ok"]):
        raise RuleError("真空未达线禁开浇注")
    vac = vld.check_vacuum_reading(require_positive(vacuum_kpa, "真空度读数无效"))
    claim = conn.execute(
        "SELECT id FROM mold_claims WHERE job_id = ? AND active = 1", (job_id,)
    ).fetchone()
    if not claim:
        raise RuleError("须先占模具再开浇注")
    if not clamp_ok or not int(mold["clamp_sensor_ok"]):
        raise RuleError("模具未合模到位禁开浇注")
    # resincast-12：开浇注即校验桶贴-配方一致；错绑时模腔不得进料
    if job.get("pail_id"):
        pail_svc.assert_label_matches_recipe(
            conn,
            int(job["pail_id"]),
            int(job["recipe_id"]),
            job_code=job["job_code"],
        )
    now = utc_now()
    conn.execute(
        """
        UPDATE casting_jobs
        SET status = ?, vacuum_kpa = ?, clamp_ok = 1, updated_at = ?, operator = ?
        WHERE id = ?
        """,
        (JOB_STATUS_POURING, vac, now, operator, job_id),
    )
    job_svc.append_timeline(conn, job_id, "开浇注", f"真空 {vac} kPa")
    conn.commit()
    return job_svc.get_job(conn, job_id)


def record_pour_weight(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    pour_weight_g: float,
    return_weight_g: float | None,
    operator: str,
    same_pen: bool = True,
) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] != JOB_STATUS_POURING:
        raise RuleError("仅浇注中可记重量")
    if not int(job["clamp_ok"]):
        raise RuleError("模具未合模到位禁记浇注重量")
    pw = vld.check_pour_weight(require_positive(pour_weight_g, "浇注重量须为正"))
    rw = 0.0
    if return_weight_g is not None:
        rw = require_positive(return_weight_g, "回称重量须为正")
        if not same_pen:
            raise RuleError("浇注重量与余料回称须同笔对齐")
    if int(job["archived"]):
        raise RuleError("浇注归档后禁改配比点")

    used_kg = pw / 1000.0
    pail_id = job.get("pail_id")

    # 甲写法主事务：桶贴-配方一致校验、浇注重量落账、料桶正式扣减、时间线
    # 全部在同一个 BEGIN IMMEDIATE 事务内；任一门禁失败整笔回滚——
    # 错绑时扣料正式行零改、料桶正式余量不动、工单重量不落地。
    # _POUR_TX_LOCK 串行化本进程内共用连接上的写事务（HTTP 双路对打场景）。
    with _POUR_TX_LOCK, immediate_transaction(conn):
        if pail_id:
            pail_svc.assert_label_matches_recipe(
                conn,
                int(pail_id),
                int(job["recipe_id"]),
                job_code=job["job_code"],
            )
            # 流痕双色交界仍在（已有未升正影子错源条）时，动作写口不得补记正常消耗
            from backend.inventory import wrong_source as ws_svc

            if ws_svc.has_open_shadow(conn, job_id):
                raise RuleError(
                    "该工单仍挂着未升正的影子错源条（浇口双色交界/流痕异常未处置），"
                    "动作写口不得补记一笔正常消耗；请先整模报废/影子隔离或改对绑定后原子升正"
                )
        now = utc_now()
        conn.execute(
            """
            UPDATE casting_jobs
            SET pour_weight_g = ?, return_weight_g = ?, updated_at = ?, operator = ?
            WHERE id = ?
            """,
            (pw, rw, now, operator, job_id),
        )
        if pail_id:
            pail_svc.apply_official_deduction(
                conn,
                job_id=job_id,
                pail_id=int(pail_id),
                recipe_id=int(job["recipe_id"]),
                used_kg=used_kg,
                operator=operator,
            )
        job_svc.append_timeline(
            conn,
            job_id,
            "称重",
            f"浇注 {pw}g 回称 {rw}g；正式扣料 {round(used_kg, 3)}kg",
        )
    return job_svc.get_job(conn, job_id)


def enter_curing(
    conn: sqlite3.Connection, job_id: int, bay_id: int, operator: str
) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] != JOB_STATUS_POURING:
        raise RuleError("须先完成浇注段")
    if float(job["pour_weight_g"]) <= 0:
        raise RuleError("缺少浇注重量")
    now = utc_now()
    conn.execute(
        """
        UPDATE casting_jobs SET status = ?, updated_at = ?, operator = ? WHERE id = ?
        """,
        (JOB_STATUS_CURING, now, operator, job_id),
    )
    job_svc.append_timeline(conn, job_id, "固化", "进入固化计时")
    conn.commit()
    bay_svc.assign_job_to_bay(conn, bay_id=bay_id, job_id=job_id, operator=operator)
    return job_svc.get_job(conn, job_id)


def enter_demold(conn: sqlite3.Connection, job_id: int, operator: str) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] != JOB_STATUS_CURING:
        raise RuleError("须固化完成后方可待脱模")
    now = utc_now()
    if job.get("bay_id"):
        bay_svc.release_bay(conn, int(job["bay_id"]), operator)
    conn.execute(
        """
        UPDATE casting_jobs SET status = ?, updated_at = ?, operator = ? WHERE id = ?
        """,
        (JOB_STATUS_DEMOLD, now, operator, job_id),
    )
    job_svc.append_timeline(conn, job_id, "待脱模", "固化结束等待脱模")
    conn.commit()
    return job_svc.get_job(conn, job_id)


def handle_wrong_pour(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    mode: str,
    operator: str,
) -> dict[str, Any]:
    """错浇处置：整模报废或影子隔离择一。"""
    job = job_svc.get_job(conn, job_id)
    if job["status"] not in (JOB_STATUS_POURING, JOB_STATUS_CURING):
        raise RuleError("错浇处置仅适用于浇注或固化段")
    if mode not in ("scrap", "shadow"):
        raise RuleError("须选择整模报废或影子隔离")
    now = utc_now()
    st = JOB_STATUS_SCRAP if mode == "scrap" else JOB_STATUS_SHADOW
    # 保留既有错源备注（桶贴/批次/交界证据），处置结论只追加，不得改写成正常浇注
    old_note = (job.get("note") or "").strip()
    disposition = f"错浇处置:{mode}@{now[:16]}"
    if "错浇处置:" in old_note:
        note = old_note
    else:
        note = f"{old_note} | {disposition}" if old_note else disposition
    conn.execute(
        """
        UPDATE casting_jobs SET status = ?, updated_at = ?, operator = ?, note = ?
        WHERE id = ?
        """,
        (st, now, operator, note, job_id),
    )
    release_mold_claim(conn, job_id, operator)
    job_svc.append_timeline(conn, job_id, "错浇", f"{st}（{disposition}）；错源备注保留")
    conn.commit()
    return job_svc.get_job(conn, job_id)


def pre_demold_gate_for_next(
    conn: sqlite3.Connection, mold_id: int, operator: str
) -> None:
    """脱模未点检禁开下一模：检查同模具上一工单。"""
    mold = conn.execute("SELECT last_job_id FROM molds WHERE id = ?", (mold_id,)).fetchone()
    if not mold or not mold["last_job_id"]:
        return
    prev = conn.execute(
        "SELECT demold_checked, status FROM casting_jobs WHERE id = ?",
        (mold["last_job_id"],),
    ).fetchone()
    if not prev:
        return
    if prev["status"] == JOB_STATUS_DEMOLD and not int(prev["demold_checked"]):
        raise RuleError("脱模未点检禁开下一模")