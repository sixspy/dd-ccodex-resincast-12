"""resincast-12 · 失败测乙：工单页对账不得把「影子错源条」误标成扣料已完成。

乙写法（本文件验收口径）：
  错绑的出料先落影子错源条（wrong_source_records，状态「影子错源」），
  桶与配方改对之后在同一事务内原子升正；升正前正式扣料栏（pail_deductions /
  resin_pails.remain_kg）不动。工单页对账必须把影子条显示为「影子错源·未升正」，
  绝不能标成「扣料已完成」。

连带五页口径：
  - 须知领料口诀必须把 PAIL-A01/批次 L2025-1101 正确说成聚氨酯 PU-320，
    把 PAIL-B02/L2025-1108 说成环氧 EP-110，不得把聚氨酯桶说成环氧；
  - 硬度页：错源件测出的硬度不得回写为该工单的合格样；
  - 指标台/报表：错绑、错源件不得计入在浇注与合格产量；
  - 已吃进错料的阀体模，工单备注必须留下错源，不得改写成正常浇注。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.db import bootstrap, connect, utc_now
from backend.rules import RuleError
from backend.qa import hardness as qa_svc
from backend import reports_svc
from backend.casting import jobs as job_svc
from backend.inventory import wrong_source as ws_svc
from backend import ref_catalog

PAIL_A01_ID = 1
PAIL_A01_CODE = "PAIL-A01"
PAIL_A01_LOT = "L2025-1101"
PAIL_A01_REMAIN = 132.5
PAIL_B02_ID = 2
PAIL_B02_REMAIN = 48.2
EP_RECIPE_ID = 2
PU_RECIPE_ID = 1
VALVE_MOLD_ID = 2


def _fresh_db() -> tuple[object, Path]:
    fd, path = tempfile.mkstemp(suffix=".db", prefix="rc_f12_yi_")
    os.close(fd)
    db_path = Path(path)
    return bootstrap(db_path), db_path


def _make_wrong_ep_job(conn, code: str = "RC-F12-YI-WRONG", *, status: str = "在浇注"):
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO casting_jobs
        (job_code, mold_id, recipe_id, pail_id, status, is_trial, pour_weight_g,
         return_weight_g, vacuum_kpa, clamp_ok, archived, hardness_prefilled,
         demold_checked, created_at, updated_at, operator, note)
        VALUES (?, ?, ?, ?, ?, 0, 1200, 0, 90, 1, 0, 0, 0, ?, ?, 'cast01',
                '阀体已见浇口双色交界（聚氨酯/环氧），疑错源')
        """,
        (code, VALVE_MOLD_ID, EP_RECIPE_ID, PAIL_A01_ID, status, now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


@pytest.fixture()
def api_stack(tmp_path: Path):
    db_path = tmp_path / "rc_f12_yi_api.db"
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


def test_yi_shadow_strip_holds_wrong_source_but_official_ledger_untouched():
    conn, db_path = _fresh_db()
    try:
        job_id = _make_wrong_ep_job(conn)
        rec = ws_svc.create_shadow_record(
            conn,
            job_id=job_id,
            amount_g=1200,
            evidence="浇口可见聚氨酯/环氧两种色泽交界，模腔流痕非一种料",
            operator="cast01",
        )
        assert rec["status"] == ws_svc.STATUS_OPEN
        assert rec["record_code"].startswith("WS-")
        assert int(rec["pail_id"]) == PAIL_A01_ID
        assert int(rec["recipe_id"]) == EP_RECIPE_ID          # 工单配方卡：环氧
        assert int(rec["pail_recipe_id"]) == PU_RECIPE_ID     # 桶贴：聚氨酯
        assert rec["batch_lot"] == PAIL_A01_LOT
        assert "双色" in rec["evidence"] or "交界" in rec["evidence"]

        # 升正前：正式扣料栏不动、A区聚氨酯桶余量与桶贴批次一致
        assert float(
            conn.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (PAIL_A01_ID,)).fetchone()[0]
        ) == pytest.approx(PAIL_A01_REMAIN)
        assert conn.execute(
            "SELECT COUNT(*) FROM pail_deductions WHERE pail_id=?", (PAIL_A01_ID,)
        ).fetchone()[0] == 0

        # 工单备注必须留下错源锚点，而不是被改写成正常浇注
        note = conn.execute("SELECT note FROM casting_jobs WHERE id=?", (job_id,)).fetchone()["note"]
        assert "错源" in note and PAIL_A01_CODE in note and PAIL_A01_LOT in note
        tl = [r["message"] for r in job_svc.timeline(conn, job_id)]
        assert any("错源" in m or "影子" in m for m in tl)
    finally:
        conn.close()
        db_path.unlink(missing_ok=True)


def test_yi_jobs_reconciliation_must_not_label_shadow_as_deduction_completed():
    conn, db_path = _fresh_db()
    try:
        job_id = _make_wrong_ep_job(conn, code="RC-F12-YI-RECON")
        rec = ws_svc.create_shadow_record(
            conn, job_id=job_id, amount_g=1200, evidence="流痕双色交界", operator="cast01"
        )
        recon = job_svc.reconcile_job(conn, job_id)
        # 核心红测口径：影子条不得被对账误标成「扣料已完成」
        assert recon["deduction_status"] == "影子错源·未升正"
        assert "扣料已完成" not in recon["deduction_status"]
        assert recon["official_deducted"] is False
        assert float(recon["official_kg"]) == 0.0
        assert recon["binding_mismatch"] is True
        assert recon["shadow"] is not None and int(recon["shadow"]["id"]) == int(rec["id"])

        # 指标台在浇注数不得把错绑/影子单算进去（种子一致在浇注仅 1 单）
        buckets = job_svc.metrics_buckets(conn)
        assert buckets["pouring"] == 1
        assert buckets.get("wrong_source_active", 0) >= 1
    finally:
        conn.close()
        db_path.unlink(missing_ok=True)


def test_yi_api_jobs_page_and_shadow_endpoint_show_shadow_not_completed(api_stack):
    client, headers, conn, db_path = api_stack
    job_id = _make_wrong_ep_job(conn, code="RC-F12-YI-API")
    r = client.post(
        "/api/actions/wrong-source",
        headers=headers,
        json={
            "job_id": job_id,
            "amount_g": 1200,
            "evidence": "浇口双色交界，模腔流痕两种料",
        },
    )
    assert r.status_code == 200, r.text
    rid = r.json()["record"]["id"]

    rj = client.get("/api/jobs", headers=headers)
    item = next(j for j in rj.json()["items"] if j["id"] == job_id)
    assert item["reconciliation"]["deduction_status"] == "影子错源·未升正"

    rd = client.get(f"/api/jobs/{job_id}", headers=headers)
    assert rd.status_code == 200, rd.text
    assert rd.json()["job"]["reconciliation"]["deduction_status"] == "影子错源·未升正"

    rs = client.get("/api/wrong-source", headers=headers)
    assert rs.status_code == 200, rs.text
    rows = rs.json()["items"]
    assert any(int(x["id"]) == rid and x["status"] == "影子错源" for x in rows)

    # 工单页对账口径下，正式余量仍未动
    rp = client.get("/api/inventory/pails", headers=headers)
    a01 = next(p for p in rp.json()["items"] if p["pail_code"] == PAIL_A01_CODE)
    assert float(a01["remain_kg"]) == pytest.approx(PAIL_A01_REMAIN)


def test_yi_handbook_mnemonic_correctly_maps_pu_pail_to_polyurethane():
    # 结构化口诀映射本身必须正确（防文本改写时偷偷换绑）
    mnemonic = ref_catalog.PICKUP_MNEMONIC
    by_pail = {m["pail_code"]: m for m in mnemonic["mappings"]}
    assert by_pail["PAIL-A01"]["recipe_code"] == "PU-320"
    assert "聚氨酯" in by_pail["PAIL-A01"]["resin_type"]
    assert by_pail["PAIL-A01"]["batch_lot"] == PAIL_A01_LOT
    assert by_pail["PAIL-B02"]["recipe_code"] == "EP-110"
    assert "环氧" in by_pail["PAIL-B02"]["resin_type"]
    assert by_pail["PAIL-B02"]["batch_lot"] == "L2025-1108"
    # 不得存在把聚氨酯桶映射到环氧配方的口诀行
    assert not any(
        m["pail_code"] == "PAIL-A01" and m["recipe_code"] == "EP-110"
        for m in mnemonic["mappings"]
    )

    # API 须知页原文：口诀要能被页面读到，且 A01 与聚氨酯同句正确绑定
    conn, db_path = _fresh_db()
    try:
        import backend.main as main_mod
        from fastapi.testclient import TestClient as _TC

        old = main_mod._conn
        main_mod._conn = conn
        with _TC(main_mod.app) as client:
            tok = client.post(
                "/api/login", json={"username": "cast01", "password": "cast01"}
            ).json()["token"]
            r = client.get("/api/handbook", headers={"X-Token": tok})
            assert r.status_code == 200, r.text
            sections = r.json()["sections"]
            mn = next(s for s in sections if s["id"] == ref_catalog.MNEMONIC_SECTION_ID)
            body = mn["body"]
            assert "PAIL-A01" in body and "聚氨酯" in body and "PU-320" in body
            assert "PAIL-B02" in body and "环氧" in body and "EP-110" in body
            # 禁止性表述可以出现，但不得出现“A01 是环氧/配 EP-110”式错口诀
            assert "PAIL-A01 是环氧" not in body
            assert "PAIL-A01 配 EP-110" not in body
        main_mod._conn = old
    finally:
        conn.close()
        db_path.unlink(missing_ok=True)


def test_yi_hardness_from_wrong_source_piece_cannot_become_qualified_sample():
    conn, db_path = _fresh_db()
    try:
        job_id = _make_wrong_ep_job(conn, code="RC-F12-YI-HB")
        ws_svc.create_shadow_record(
            conn, job_id=job_id, amount_g=1200, evidence="错源件随模硬度样", operator="cast01"
        )
        sample = qa_svc.take_sample(
            conn, sample_code="HB-F12-YI-WRONG", job_id=job_id, operator="qa02"
        )
        # 错源件测到硬度（哪怕数值在工艺窗口内），也不得回写为该工单合格样
        with pytest.raises(RuleError):
            qa_svc.record_result(
                conn,
                sample_id=int(sample["id"]),
                shored_hb=82.0,
                passed=True,
                operator="qa02",
            )
        row = conn.execute(
            "SELECT result, shored_hb FROM hardness_samples WHERE id=?", (sample["id"],)
        ).fetchone()
        assert row["result"] != "合格"

        # 阳性对照：一致配对工单的硬度样可以正常判合格
        ok_job = _make_wrong_ep_job(conn, code="RC-F12-YI-OKHB")
        conn.execute("UPDATE casting_jobs SET pail_id=2 WHERE id=?", (ok_job,))
        conn.commit()
        ok_sample = qa_svc.take_sample(
            conn, sample_code="HB-F12-YI-OK", job_id=ok_job, operator="qa02"
        )
        res = qa_svc.record_result(
            conn, sample_id=int(ok_sample["id"]), shored_hb=78.0, passed=True, operator="qa02"
        )
        assert res["result"] == "合格"
    finally:
        conn.close()
        db_path.unlink(missing_ok=True)


def test_yi_reports_and_metrics_exclude_wrong_source_from_qualified_output():
    conn, db_path = _fresh_db()
    try:
        job_id = _make_wrong_ep_job(conn, code="RC-F12-YI-RPT")
        ws_svc.create_shadow_record(
            conn, job_id=job_id, amount_g=1200, evidence="双色交界", operator="cast01"
        )
        # 处置为影子隔离：工单备注保留错源（handle_wrong_pour 不得覆盖抹掉）
        from backend import actions_svc

        acted = actions_svc.handle_wrong_pour(
            conn, job_id=job_id, mode="shadow", operator="cast01"
        )
        assert acted["status"] == "影子隔离"
        assert "错源" in acted["note"] and PAIL_A01_CODE in acted["note"]

        summary = reports_svc.daily_summary(conn)
        # 种子合格待出 job4（EP + PAIL-B02 一致）计 1；错源单不得计入合格产量
        assert summary["qualified_output"] == 1
        assert summary["scrap_or_shadow"] >= 1
        shift = reports_svc.compose_shift_report(conn)
        assert shift["summary"]["qualified_output"] == 1
        assert any(int(w["job_id"]) == job_id for w in shift["wrong_source_records"])
    finally:
        conn.close()
        db_path.unlink(missing_ok=True)


def test_yi_open_shadow_blocks_backfill_normal_consumption():
    """流痕交界还在（影子条未处置）时，动作写口不得补记一笔正常消耗。"""
    from backend import actions_svc

    conn, db_path = _fresh_db()
    try:
        job_id = _make_wrong_ep_job(conn, code="RC-F12-YI-BACKFILL")
        ws_svc.create_shadow_record(
            conn, job_id=job_id, amount_g=1200, evidence="浇口双色交界仍在", operator="cast01"
        )

        # 错绑未改：第一道配方门禁即拒绝
        with pytest.raises(RuleError) as ei:
            actions_svc.record_pour_weight(
                conn, job_id=job_id, pour_weight_g=800, return_weight_g=None, operator="cast01"
            )
        assert "配方" in str(ei.value)
        conn.rollback()

        # 改对绑定（工单改绑 EP 桶 B02）但影子条尚未升正/报废：
        # 此时配方一致，必须被「未处置影子条」门禁拦下，不得补记正常消耗
        job_svc.rebind_job_pail(conn, job_id=job_id, pail_id=PAIL_B02_ID, operator="cast01")
        with pytest.raises(RuleError) as ei2:
            actions_svc.record_pour_weight(
                conn, job_id=job_id, pour_weight_g=800, return_weight_g=None, operator="cast01"
            )
        assert "影子" in str(ei2.value) or "错源" in str(ei2.value), str(ei2.value)
        conn.rollback()

        # 两个桶的正式余量都不得因补记而变化，正式台账零新增
        assert float(
            conn.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (PAIL_A01_ID,)).fetchone()[0]
        ) == pytest.approx(PAIL_A01_REMAIN)
        assert float(
            conn.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (PAIL_B02_ID,)).fetchone()[0]
        ) == pytest.approx(PAIL_B02_REMAIN)
        assert conn.execute(
            "SELECT COUNT(*) FROM pail_deductions WHERE job_id=?", (job_id,)
        ).fetchone()[0] == 0
        assert float(
            conn.execute("SELECT pour_weight_g FROM casting_jobs WHERE id=?", (job_id,)).fetchone()[0]
        ) == 1200.0  # 建单时的现场称重值保留，失败的补记事务未改写
    finally:
        conn.close()
        db_path.unlink(missing_ok=True)


def test_yi_promotion_atomic_only_after_binding_corrected():
    conn, db_path = _fresh_db()
    try:
        job_id = _make_wrong_ep_job(conn, code="RC-F12-YI-PROMO")
        rec = ws_svc.create_shadow_record(
            conn, job_id=job_id, amount_g=1200, evidence="双色交界", operator="cast01"
        )
        rid = int(rec["id"])

        # 绑定未改对：禁止升正，正式栏继续不动
        with pytest.raises(RuleError):
            ws_svc.promote_shadow(conn, record_id=rid, operator="cast01")
        conn.rollback()
        assert float(
            conn.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (PAIL_A01_ID,)).fetchone()[0]
        ) == pytest.approx(PAIL_A01_REMAIN)
        assert ws_svc.get_shadow_record(conn, rid)["status"] == ws_svc.STATUS_OPEN

        # 改对绑定：环氧工单改领环氧桶 PAIL-B02（桶贴 EP-110/L2025-1108）
        job_svc.rebind_job_pail(conn, job_id=job_id, pail_id=PAIL_B02_ID, operator="cast01")
        job = job_svc.get_job(conn, job_id)
        assert int(job["pail_id"]) == PAIL_B02_ID

        # 原子升正：正式扣料行落到改对后的桶，原聚氨酯桶一分不扣
        promoted = ws_svc.promote_shadow(conn, record_id=rid, operator="cast01")
        assert promoted["status"] == ws_svc.STATUS_PROMOTED
        assert int(promoted["promoted_pail_id"]) == PAIL_B02_ID

        b02 = conn.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (PAIL_B02_ID,)).fetchone()
        assert float(b02["remain_kg"]) == pytest.approx(PAIL_B02_REMAIN - 1.2)
        a01 = conn.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (PAIL_A01_ID,)).fetchone()
        assert float(a01["remain_kg"]) == pytest.approx(PAIL_A01_REMAIN)

        lines = conn.execute(
            "SELECT * FROM pail_deductions WHERE job_id=? ORDER BY id", (job_id,)
        ).fetchall()
        assert len(lines) == 1
        assert float(lines[0]["kg"]) == pytest.approx(1.2)
        assert lines[0]["pail_id"] == PAIL_B02_ID
        assert lines[0]["kind"] == "影子升正"

        # 不得重复升正（库里只存在一种结果）
        with pytest.raises(RuleError):
            ws_svc.promote_shadow(conn, record_id=rid, operator="cast01")
    finally:
        conn.close()
        db_path.unlink(missing_ok=True)
