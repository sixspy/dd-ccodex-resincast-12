"""resincast-12 · 失败测甲：料桶库存服务在桶贴配方与工单配方不符时，
仍写下正式扣料（正式余量减少、正式扣料行落账）——本测试盯死该假绿。

甲写法（本文件验收口径）：
  料桶扣减与配方卡一致校验录入同一数据库事务；桶贴对不上配方则整笔取消，
  扣料正式行零改、料桶正式余量不动、工单浇注重量不落地。

场景锚点：
  PAIL-A01（桶贴聚氨酯 PU-320，批次 L2025-1101，A区架1，余量 132.5kg）
  被错绑到阀体工单 RC-F12-JIA-WRONG（模具 MOLD-B-02 三通阀体，配方卡 EP-110 环氧）。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.db import bootstrap, connect, utc_now
from backend.rules import RuleError
from backend import actions_svc
from backend.inventory import pails as pail_svc

PAIL_A01_ID = 1
PAIL_A01_CODE = "PAIL-A01"
PAIL_A01_LOT = "L2025-1101"
PAIL_A01_REMAIN = 132.5

EP_RECIPE_ID = 2  # EP-110 环氧树脂（阀体）
PU_RECIPE_ID = 1  # PU-320 聚氨酯（叶轮）
VALVE_MOLD_ID = 2  # MOLD-B-02 三通阀体


def _fresh_db() -> tuple[object, Path]:
    fd, path = tempfile.mkstemp(suffix=".db", prefix="rc_f12_jia_")
    os.close(fd)
    db_path = Path(path)
    conn = bootstrap(db_path)
    return conn, db_path


def _make_wrong_ep_job(conn, code: str = "RC-F12-JIA-WRONG", *, pail_id: int = PAIL_A01_ID):
    """构造既成错绑：环氧配方工单绑上聚氨酯桶，且处于可记重量的浇注态。"""
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO casting_jobs
        (job_code, mold_id, recipe_id, pail_id, status, is_trial, pour_weight_g,
         return_weight_g, vacuum_kpa, clamp_ok, archived, hardness_prefilled,
         demold_checked, created_at, updated_at, operator, note)
        VALUES (?,?,?,?, '在浇注', 0, 0, 0, 90, 1, 0, 0, 0, ?, ?, 'cast01',
                'resincast-12 错绑复现：环氧阀体工单绑到聚氨酯桶 PAIL-A01')
        """,
        (code, VALVE_MOLD_ID, EP_RECIPE_ID, pail_id, now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def _reader(db_path: Path):
    return connect(db_path)


def test_jia_reproduce_wrong_binding_must_not_reduce_official_remain():
    """先复现错绑链路：PU 桶被挂到环氧工单；正确系统必须整笔取消。"""
    conn, db_path = _fresh_db()
    try:
        job_id = _make_wrong_ep_job(conn)
        before = float(
            conn.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (PAIL_A01_ID,)).fetchone()[0]
        )
        assert before == pytest.approx(PAIL_A01_REMAIN)

        # 动作写口：记浇注重量 -> 扣料写口。配方不符必须以业务规则错误整笔拒绝。
        with pytest.raises(RuleError) as exc:
            actions_svc.record_pour_weight(
                conn,
                job_id=job_id,
                pour_weight_g=1200,
                return_weight_g=None,
                operator="cast01",
            )
        msg = str(exc.value)
        assert "配方" in msg and "不一致" in msg, msg
        assert PAIL_A01_CODE in msg or "桶贴" in msg, msg

        # 同一连接：事务回滚后正式余量一分不动
        conn.rollback()
        same_conn_remain = float(
            conn.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (PAIL_A01_ID,)).fetchone()[0]
        )
        assert same_conn_remain == pytest.approx(PAIL_A01_REMAIN)

        # 新连接（已提交视角）：正式余量仍与桶贴批次基线一致
        reader = _reader(db_path)
        try:
            row = reader.execute(
                "SELECT remain_kg, batch_lot, recipe_id FROM resin_pails WHERE id=?",
                (PAIL_A01_ID,),
            ).fetchone()
            assert float(row["remain_kg"]) == pytest.approx(PAIL_A01_REMAIN)
            assert row["batch_lot"] == PAIL_A01_LOT
            assert int(row["recipe_id"]) == PU_RECIPE_ID  # 桶贴仍是聚氨酯
            # 扣料正式行零改：不得有任何正式扣料台账行
            n_lines = reader.execute(
                "SELECT COUNT(*) FROM pail_deductions WHERE pail_id=? AND job_id=?",
                (PAIL_A01_ID, job_id),
            ).fetchone()[0]
            assert n_lines == 0
            n_events = reader.execute(
                "SELECT COUNT(*) FROM pour_events WHERE job_id=? AND event_type='料桶扣减'",
                (job_id,),
            ).fetchone()[0]
            assert n_events == 0
            job = reader.execute(
                "SELECT pour_weight_g, status FROM casting_jobs WHERE id=?", (job_id,)
            ).fetchone()
            assert float(job["pour_weight_g"]) == 0.0  # 整笔取消，重量也不落地
        finally:
            reader.close()
    finally:
        conn.close()
        db_path.unlink(missing_ok=True)


def test_jia_pail_service_transactional_port_refuses_and_has_positive_control():
    """料桶库存服务自己的扣料写口：不符即回滚；一致配对则正常落一行正式扣料。"""
    conn, db_path = _fresh_db()
    try:
        wrong_job = _make_wrong_ep_job(conn, code="RC-F12-JIA-PORT")
        with pytest.raises(RuleError):
            pail_svc.apply_official_deduction(
                conn,
                job_id=wrong_job,
                pail_id=PAIL_A01_ID,
                recipe_id=EP_RECIPE_ID,
                used_kg=1.2,
                operator="cast01",
            )
        conn.rollback()
        assert float(
            conn.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (PAIL_A01_ID,)).fetchone()[0]
        ) == pytest.approx(PAIL_A01_REMAIN)
        assert conn.execute(
            "SELECT COUNT(*) FROM pail_deductions WHERE pail_id=?", (PAIL_A01_ID,)
        ).fetchone()[0] == 0

        # 阳性对照：环氧工单配环氧桶 PAIL-B02（id=2, EP-110, 余量 48.2）必须成功
        ok_job = _make_wrong_ep_job(
            conn, code="RC-F12-JIA-OK", pail_id=2  # 同函数建的是 recipe_id=2 的环氧工单
        )
        # 把该阳性工单显式绑到 B02（上面 helper 默认 pail_id 可覆盖）
        out = pail_svc.apply_official_deduction(
            conn,
            job_id=ok_job,
            pail_id=2,
            recipe_id=EP_RECIPE_ID,
            used_kg=0.5,
            operator="cast01",
        )
        assert float(out["remain_kg"]) == pytest.approx(47.7)
        line = conn.execute(
            "SELECT * FROM pail_deductions WHERE job_id=? ORDER BY id DESC LIMIT 1", (ok_job,)
        ).fetchone()
        assert line is not None and float(line["kg"]) == pytest.approx(0.5)
        assert line["kind"] == "正式扣料"
    finally:
        conn.close()
        db_path.unlink(missing_ok=True)


@pytest.fixture()
def api_stack(tmp_path: Path):
    db_path = tmp_path / "rc_f12_jia_api.db"
    conn = bootstrap(db_path)
    import backend.main as main_mod

    old_conn = main_mod._conn
    main_mod._conn = conn
    with TestClient(main_mod.app) as client:
        r = client.post("/api/login", json={"username": "cast01", "password": "cast01"})
        assert r.status_code == 200, r.text
        headers = {"X-Token": r.json()["token"]}
        yield client, headers, conn, db_path
    main_mod._conn = old_conn
    conn.close()


def test_jia_api_pour_weight_400_and_five_pages_see_no_deduction(api_stack):
    """API 写口 + 料桶页 + 指标台 + 工单页 同时被看穿：错绑不得扣料、不得计入在浇注。"""
    client, headers, conn, db_path = api_stack
    job_id = _make_wrong_ep_job(conn, code="RC-F12-JIA-API")

    r = client.post(
        "/api/actions/pour-weight",
        headers=headers,
        json={"job_id": job_id, "pour_weight_g": 1200, "return_weight_g": None},
    )
    assert r.status_code == 400, r.text
    assert "配方" in r.json()["error"]

    # 料桶页口径：PAIL-A01 实账余量没少，且页面拿到错绑联锁标记/龙头关闭
    rp = client.get("/api/inventory/pails", headers=headers)
    assert rp.status_code == 200, rp.text
    a01 = next(p for p in rp.json()["items"] if p["pail_code"] == PAIL_A01_CODE)
    assert float(a01["remain_kg"]) == pytest.approx(PAIL_A01_REMAIN)
    assert a01.get("binding_ok") is False
    assert int(a01.get("mismatch_job_count", 0)) >= 1
    assert "关闭" in str(a01.get("valve", ""))

    # 指标台：在浇注瓦片不得把错绑工单算进去（种子里只有 RC-251201-01 一单一致在浇注）
    rm = client.get("/api/metrics/summary", headers=headers)
    assert rm.status_code == 200, rm.text
    assert rm.json()["tiles"]["在浇注"] == 1

    # 工单页：该单对账信息标明绑定不符，且没有正式扣料完成
    rj = client.get("/api/jobs", headers=headers)
    item = next(j for j in rj.json()["items"] if j["id"] == job_id)
    recon = item["reconciliation"]
    assert recon["binding_mismatch"] is True
    assert recon["official_deducted"] is False
    assert recon["deduction_status"] != "扣料已完成"

    # 落库复核：正式台账零行
    reader = connect(db_path)
    try:
        assert reader.execute(
            "SELECT COUNT(*) FROM pail_deductions WHERE pail_id=? AND job_id=?",
            (PAIL_A01_ID, job_id),
        ).fetchone()[0] == 0
    finally:
        reader.close()
