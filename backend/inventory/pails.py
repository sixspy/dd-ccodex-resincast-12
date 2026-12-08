"""树脂料桶库存、桶贴-配方绑定与扣减写口（resincast-12 主链路）。

正确性口径（甲写法）：
  桶贴配方（resin_pails.recipe_id，桶肩标签）与浇注工单配方卡
  （casting_jobs.recipe_id）的一致校验，必须和料桶扣减录入同一数据库事务；
  桶贴对不上配方则整笔取消——正式余量不动、pail_deductions 正式行零改、
  工单重量不落地。错绑不得当成正常扣料。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from backend.db import row_to_dict, utc_now
from backend.rules import RuleError, require_positive

PAIL_DEDUCT_EVENT = "料桶扣减"


def list_pails(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT p.*, r.recipe_code, r.resin_type,
               (SELECT COUNT(*) FROM casting_jobs j
                 WHERE j.pail_id = p.id AND j.recipe_id <> p.recipe_id) AS mismatch_job_count,
               (SELECT GROUP_CONCAT(j.job_code, '、') FROM casting_jobs j
                 WHERE j.pail_id = p.id AND j.recipe_id <> p.recipe_id) AS mismatch_job_codes
        FROM resin_pails p
        JOIN resin_recipes r ON r.id = p.recipe_id
        ORDER BY p.pail_code
        """
    ).fetchall()
    items = [row_to_dict(r) for r in rows]  # type: ignore[misc]
    for p in items:
        _attach_binding_state(p)
    return items


def _attach_binding_state(pail: dict[str, Any]) -> None:
    """料桶页/指标台共用的绑定口径：错绑即联锁关龙头。"""
    mismatch = int(pail.get("mismatch_job_count") or 0) > 0
    pail["binding_ok"] = not mismatch
    if mismatch:
        pail["valve"] = "关闭·配方联锁（桶贴与配方卡不符）"
    elif float(pail.get("remain_kg") or 0) <= 0.05:
        pail["valve"] = "关闭·桶已用尽"
    else:
        pail["valve"] = "开启·可按桶贴配方领用"


def get_pail(conn: sqlite3.Connection, pail_id: int) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT p.*, r.recipe_code, r.resin_type
        FROM resin_pails p
        JOIN resin_recipes r ON r.id = p.recipe_id
        WHERE p.id = ?
        """,
        (pail_id,),
    ).fetchone()
    if not row:
        raise RuleError("料桶不存在")
    pail = row_to_dict(row)  # type: ignore[return-value]
    _attach_binding_state(pail)
    return pail


def get_pail_for_update(conn: sqlite3.Connection, pail_id: int) -> dict[str, Any]:
    """事务内对料桶行加读（配合 BEGIN IMMEDIATE 已是写锁；这里重读最新值）。"""
    row = conn.execute(
        """
        SELECT p.*, r.recipe_code, r.resin_type
        FROM resin_pails p
        JOIN resin_recipes r ON r.id = p.recipe_id
        WHERE p.id = ?
        """,
        (pail_id,),
    ).fetchone()
    if not row:
        raise RuleError("料桶不存在")
    return row_to_dict(row)  # type: ignore[return-value]


def assert_label_matches_recipe(
    conn: sqlite3.Connection,
    pail_id: int,
    recipe_id: int,
    *,
    job_code: str = "",
) -> dict[str, Any]:
    """桶贴 vs 配方卡一致性门禁。不符即 RuleError（调用方事务随后回滚）。

    通读料桶库存服务的桶贴绑定（resin_pails.recipe_id + batch_lot）
    与浇注工单服务上的配方（recipe_id），给出可定位的错源文案。
    """
    pail = get_pail_for_update(conn, pail_id)
    recipe = conn.execute(
        "SELECT * FROM resin_recipes WHERE id = ?", (recipe_id,)
    ).fetchone()
    if not recipe:
        raise RuleError(f"配方卡不存在：recipe_id={recipe_id}")
    if int(pail["recipe_id"]) != int(recipe_id):
        raise RuleError(
            "桶贴配方与工单配方不一致，整笔扣料取消、模腔不得进料："
            f"桶 {pail['pail_code']} 桶贴为{pail['resin_type']} {pail['recipe_code']}"
            f"（批次 {pail['batch_lot']}，{pail.get('location') or 'A区'}），"
            f"工单 {job_code or '?'} 配方卡为{recipe['resin_type']} {recipe['recipe_code']}；"
            "错绑不得当成正常扣料"
        )
    return pail


def apply_official_deduction(
    conn: sqlite3.Connection,
    *,
    job_id: int | None,
    pail_id: int,
    recipe_id: int,
    used_kg: float,
    operator: str,
    kind: str = "正式扣料",
    ref_type: str = "pour_weight",
    ref_id: int | None = None,
) -> dict[str, Any]:
    """甲写法扣料写口：调用方须已在事务中（本函数不 commit）。

    同一事务内完成：桶贴-配方一致校验 → 余量校验 → 正式台账行 →
    料桶余量原子扣减 → 扣料事件。任一失败由外层事务整笔回滚，
    保证「扣料正式行零改、正式余量不动」。
    """
    used = require_positive(used_kg, "扣减量须为正")
    pail = assert_label_matches_recipe(conn, pail_id, recipe_id)
    remain = float(pail["remain_kg"])
    if used > remain + 0.001:
        raise RuleError(f"料桶 {pail['pail_code']} 余量不足：余 {round(remain, 3)}kg，申请扣 {used}kg")
    new_remain = round(remain - used, 3)
    status = "用尽" if new_remain <= 0.05 else pail["status"]
    now = utc_now()

    conn.execute(
        "UPDATE resin_pails SET remain_kg = ?, status = ? WHERE id = ?",
        (new_remain, status, pail_id),
    )
    cur = conn.execute(
        """
        INSERT INTO pail_deductions
        (job_id, pail_id, recipe_id, kg, kind, ref_type, ref_id, created_at, operator)
        VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (job_id, pail_id, recipe_id, used, kind, ref_type, ref_id, now, operator),
    )
    line_id = int(cur.lastrowid)
    if job_id is not None:
        conn.execute(
            """
            INSERT INTO pour_events (job_id, event_type, detail, recorded_at, operator)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                job_id,
                PAIL_DEDUCT_EVENT,
                f"桶 {pail['pail_code']}（批次 {pail['batch_lot']}）正式扣 {used}kg，台账行 #{line_id}",
                now,
                operator,
            ),
        )
    return {
        "line_id": line_id,
        "pail_code": pail["pail_code"],
        "batch_lot": pail["batch_lot"],
        "used_kg": used,
        "remain_kg": new_remain,
        "kind": kind,
    }


def deduct_remain(
    conn: sqlite3.Connection, pail_id: int, used_kg: float, operator: str
) -> dict[str, Any]:
    """兼容旧调用的直接扣减（无工单/配方上下文）：原子落正式台账并提交。

    主链路（浇注称重）已改走 actions_svc.record_pour_weight 的同事务门禁，
    不会经过这里；此函数保留给库存页手工扣减等旁路，且修复旧版
    pour_events.job_id=0 的外键崩溃。
    """
    used = require_positive(used_kg, "扣减量须为正")
    pail = get_pail(conn, pail_id)
    remain = float(pail["remain_kg"])
    if used > remain + 0.001:
        raise RuleError("料桶余量不足")
    new_remain = round(remain - used, 3)
    status = "用尽" if new_remain <= 0.05 else pail["status"]
    now = utc_now()
    conn.execute(
        "UPDATE resin_pails SET remain_kg = ?, status = ? WHERE id = ?",
        (new_remain, status, pail_id),
    )
    conn.execute(
        """
        INSERT INTO pail_deductions
        (job_id, pail_id, recipe_id, kg, kind, ref_type, ref_id, created_at, operator)
        VALUES (NULL, ?, ?, ?, '直接扣料', 'manual', NULL, ?, ?)
        """,
        (pail_id, int(pail["recipe_id"]), used, now, operator),
    )
    conn.commit()
    return get_pail(conn, pail_id)


def bind_pail_recipe(
    conn: sqlite3.Connection, pail_id: int, recipe_id: int
) -> dict[str, Any]:
    """绑定校验：桶贴已有配方必须与目标配方一致（历史占位，保留语义）。"""
    recipe = conn.execute(
        "SELECT id FROM resin_recipes WHERE id = ?", (recipe_id,)
    ).fetchone()
    if not recipe:
        raise RuleError("配方不存在")
    pail = get_pail(conn, pail_id)
    if int(pail["recipe_id"]) != int(recipe_id):
        raise RuleError("料桶号与配方绑定不符，禁止错源领用")
    return pail


def list_recipes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM resin_recipes ORDER BY recipe_code").fetchall()
    return [row_to_dict(r) for r in rows]  # type: ignore[misc]
