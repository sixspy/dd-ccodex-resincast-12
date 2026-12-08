"""resincast-12 · 争用失败测：两路同时从错绑桶扣料。

题面锚点：「争用失败测断言两路同时从错绑桶扣料且无锁双双成功。」
即复现并钉死无锁读-改-写的双路对打：错绑桶 PAIL-A01（聚氨酯 PU-320）
被两张环氧工单同时申请扣料时，旧链路没有配方门禁、没有写锁，两路都可能
写下正式扣料（双双成功 / 丢失更新）。

验收口径（修复后）：
  1. 错绑扣料在写口事务内做桶贴-配方一致校验并以 BEGIN IMMEDIATE 串行化，
     两路必须都被业务规则拒绝（RuleError），不得有任何一路落正式扣料；
  2. PAIL-A01 正式余量保持 132.5kg，pail_deductions 正式行零条；
  3. 阳性对照：同一正确料桶上的两路并发合法扣料必须全部成功，
     余量精确等于初值减去两路之和（无丢失更新、无双双超扣）。
"""
from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path

import pytest

from backend.db import bootstrap, connect, utc_now
from backend.rules import RuleError
from backend import actions_svc

PAIL_A01_ID = 1
PAIL_A01_REMAIN = 132.5
PAIL_B02_ID = 2
PAIL_B02_REMAIN = 48.2
EP_RECIPE_ID = 2
VALVE_MOLD_ID = 2


def _fresh_db() -> Path:
    fd, path = tempfile.mkstemp(suffix=".db", prefix="rc_f12_race_")
    os.close(fd)
    db_path = Path(path)
    conn = bootstrap(db_path)
    conn.close()
    return db_path


def _insert_job(db_path: Path, code: str, *, pail_id: int, recipe_id: int) -> int:
    conn = connect(db_path)
    try:
        now = utc_now()
        cur = conn.execute(
            """
            INSERT INTO casting_jobs
            (job_code, mold_id, recipe_id, pail_id, status, is_trial, pour_weight_g,
             return_weight_g, vacuum_kpa, clamp_ok, archived, hardness_prefilled,
             demold_checked, created_at, updated_at, operator, note)
            VALUES (?, ?, ?, ?, '在浇注', 0, 0, 0, 90, 1, 0, 0, 0, ?, ?, 'race', 'race duel')
            """,
            (code, VALVE_MOLD_ID, recipe_id, pail_id, now, now),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _duel(db_path: Path, job_a: int, grams_a: int, job_b: int, grams_b: int):
    """两个线程各持独立连接（模拟两路请求），屏障后同时打扣料写口。"""
    outcomes: dict[str, object] = {}
    barrier = threading.Barrier(2, timeout=15)

    def worker(tag: str, job_id: int, grams: int) -> None:
        c = connect(db_path)
        try:
            barrier.wait()
            try:
                actions_svc.record_pour_weight(
                    c,
                    job_id=job_id,
                    pour_weight_g=float(grams),
                    return_weight_g=None,
                    operator=f"race-{tag}",
                )
                outcomes[tag] = ("ok", None)
            except Exception as exc:  # 记录实际异常类型，红阶段用于识别裸 IntegrityError
                outcomes[tag] = ("err", exc)
        finally:
            c.close()

    t1 = threading.Thread(target=worker, args=("A", job_a, grams_a))
    t2 = threading.Thread(target=worker, args=("B", job_b, grams_b))
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)
    assert not t1.is_alive() and not t2.is_alive(), "对打线程超时未结束"
    return outcomes


def test_race_two_routes_deduct_wrong_bound_pail_both_rejected_no_official_write():
    db_path = _fresh_db()
    try:
        job_a = _insert_job(db_path, "RC-F12-RACE-WA", pail_id=PAIL_A01_ID,
                            recipe_id=EP_RECIPE_ID)
        job_b = _insert_job(db_path, "RC-F12-RACE-WB", pail_id=PAIL_A01_ID,
                            recipe_id=EP_RECIPE_ID)

        outcomes = _duel(db_path, job_a, 1000, job_b, 1500)
        assert set(outcomes) == {"A", "B"}, outcomes

        # 两路都必须是业务门禁拒绝（RuleError），而不是裸数据库异常或双双成功
        for tag in ("A", "B"):
            kind, exc = outcomes[tag]
            assert kind == "err", f"路 {tag} 错绑扣料竟成功：{outcomes}"
            assert isinstance(exc, RuleError), (
                f"路 {tag} 未被配方门禁拒绝，实际异常 {type(exc).__name__}: {exc}"
            )
            assert "配方" in str(exc)

        reader = connect(db_path)
        try:
            remain = float(
                reader.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (PAIL_A01_ID,)).fetchone()[0]
            )
            assert remain == pytest.approx(PAIL_A01_REMAIN), "错绑桶余量被并发扣减"
            n_lines = reader.execute(
                "SELECT COUNT(*) FROM pail_deductions WHERE pail_id=?", (PAIL_A01_ID,)
            ).fetchone()[0]
            assert n_lines == 0, "错绑桶出现正式扣料行"
            n_events = reader.execute(
                "SELECT COUNT(*) FROM pour_events WHERE event_type='料桶扣减' AND job_id IN (?,?)",
                (job_a, job_b),
            ).fetchone()[0]
            assert n_events == 0
            # 整笔事务取消：两张工单的浇注重量也不得落地
            for jid in (job_a, job_b):
                pw = float(
                    reader.execute("SELECT pour_weight_g FROM casting_jobs WHERE id=?", (jid,)).fetchone()[0]
                )
                assert pw == 0.0, f"工单 {jid} 重量随失败事务落地：{pw}"
        finally:
            reader.close()
    finally:
        db_path.unlink(missing_ok=True)


def test_race_correct_binding_concurrent_deductions_serialize_without_lost_update():
    """阳性争用：同一正确环氧桶 PAIL-B02 两路合法扣料，锁串行化后总量精确。"""
    db_path = _fresh_db()
    try:
        job_a = _insert_job(db_path, "RC-F12-RACE-OKA", pail_id=PAIL_B02_ID,
                            recipe_id=EP_RECIPE_ID)  # 1.0 kg
        job_b = _insert_job(db_path, "RC-F12-RACE-OKB", pail_id=PAIL_B02_ID,
                            recipe_id=EP_RECIPE_ID)  # 1.0 kg

        outcomes = _duel(db_path, job_a, 1000, job_b, 1000)
        for tag in ("A", "B"):
            kind, exc = outcomes[tag]
            assert kind == "ok", f"合法并发扣料失败：{tag} {type(exc).__name__}: {exc}"

        reader = connect(db_path)
        try:
            remain = float(
                reader.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (PAIL_B02_ID,)).fetchone()[0]
            )
            assert remain == pytest.approx(PAIL_B02_REMAIN - 2.0, abs=0.01), (
                f"并发扣减丢失更新或超扣：remain={remain}"
            )
            rows = reader.execute(
                "SELECT kg, job_id FROM pail_deductions WHERE pail_id=? ORDER BY id",
                (PAIL_B02_ID,),
            ).fetchall()
            assert len(rows) == 2, [dict(r) for r in rows]
            assert sum(float(r["kg"]) for r in rows) == pytest.approx(2.0)
            assert {int(r["job_id"]) for r in rows} == {job_a, job_b}
        finally:
            reader.close()
    finally:
        db_path.unlink(missing_ok=True)
