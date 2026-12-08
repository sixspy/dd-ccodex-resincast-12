#!/usr/bin/env python3
"""race_rc_f12_pail_duel.py — resincast-12「料桶号绑错配方致错源」双路对打脚本。

场景：PAIL-A01（桶贴聚氨酯 PU-320，批次 L2025-1101，A区架1，基线余量 132.5kg）
被错绑到两张要环氧 EP-110 的阀体工单上。两个请求/线程在同一屏障后同时打
「动作写口」的扣料链路，验证：

  * 错绑扣料必须被配方一致性门禁在同一事务内整笔取消（甲写法）；
  * 两路都不得成功、不得落下正式扣料行；
  * PAIL-A01 正式余量必须保持 132.5kg，不得被任一路偷偷扣掉一截；
  * 合法配对（PAIL-B02 / EP-110）的并发扣料则必须串行化、无丢失更新。

用法：
  python scripts/race_rc_f12_pail_duel.py                 # 服务层双连接对打（默认，自建临时库）
  python scripts/race_rc_f12_pail_duel.py --keep-db /tmp/rc_f12_duel.db
  python scripts/race_rc_f12_pail_duel.py --http http://127.0.0.1:13711 \
      --token <X-Token> --job-a <id> --job-b <id>         # 对已起栈发真实并发 HTTP 请求

退出码：0 = 错绑对打被正确拦截且合法争用串行正确；1 = 复现错扣/双成功/丢失更新（红）。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PAIL_A01_ID = 1
PAIL_A01_CODE = "PAIL-A01"
PAIL_A01_LOT = "L2025-1101"
PAIL_A01_BASE_REMAIN = 132.5
PAIL_B02_ID = 2
PAIL_B02_BASE_REMAIN = 48.2
EP_RECIPE_ID = 2
VALVE_MOLD_ID = 2


def _build_scenario_db(db_path: Path) -> dict[str, int]:
    """建库 + 种子 + 两张错绑环氧工单 + 两张合法环氧工单。"""
    from backend.db import bootstrap, utc_now

    conn = bootstrap(db_path)
    now = utc_now()

    def insert(code: str, pail_id: int) -> int:
        cur = conn.execute(
            """
            INSERT INTO casting_jobs
            (job_code, mold_id, recipe_id, pail_id, status, is_trial, pour_weight_g,
             return_weight_g, vacuum_kpa, clamp_ok, archived, hardness_prefilled,
             demold_checked, created_at, updated_at, operator, note)
            VALUES (?, ?, ?, ?, '在浇注', 0, 0, 0, 90, 1, 0, 0, 0, ?, ?, 'race-duel',
                    'race_rc_f12_pail_duel 对打场景')
            """,
            (code, VALVE_MOLD_ID, EP_RECIPE_ID, pail_id, now, now),
        )
        conn.commit()
        return int(cur.lastrowid)

    ids = {
        "wrong_a": insert("RC-F12-DUEL-WA", PAIL_A01_ID),
        "wrong_b": insert("RC-F12-DUEL-WB", PAIL_A01_ID),
        "ok_a": insert("RC-F12-DUEL-OKA", PAIL_B02_ID),
        "ok_b": insert("RC-F12-DUEL-OKB", PAIL_B02_ID),
    }
    conn.close()
    return ids


def _remain(db_path: Path, pail_id: int) -> float:
    c = sqlite3.connect(str(db_path))
    try:
        return float(c.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (pail_id,)).fetchone()[0])
    finally:
        c.close()


def _count_official_lines(db_path: Path, pail_id: int) -> int | None:
    c = sqlite3.connect(str(db_path))
    try:
        exists = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pail_deductions'"
        ).fetchone()
        if not exists:
            return None
        return int(c.execute("SELECT COUNT(*) FROM pail_deductions WHERE pail_id=?", (pail_id,)).fetchone()[0])
    finally:
        c.close()


def _duel_service(db_path: Path, job_a: int, grams_a: int, job_b: int, grams_b: int) -> list[dict]:
    """两个线程各持独立连接 + Barrier，同时调用动作写口。"""
    from backend.db import connect
    from backend.actions_svc import record_pour_weight
    from backend.rules import RuleError

    barrier = threading.Barrier(2, timeout=20)
    results: list[dict] = []
    lock = threading.Lock()

    def worker(tag: str, job_id: int, grams: int) -> None:
        c = connect(db_path)
        rec: dict = {"route": tag, "job_id": job_id, "grams": grams}
        try:
            barrier.wait()
            try:
                record_pour_weight(
                    c, job_id=job_id, pour_weight_g=float(grams),
                    return_weight_g=None, operator=f"duel-{tag}",
                )
                rec["outcome"] = "success"
            except RuleError as exc:
                rec["outcome"] = "rejected_rule"
                rec["error"] = str(exc)
            except Exception as exc:  # noqa: BLE001 - 对打脚本要如实记录裸异常（红态证据）
                rec["outcome"] = "raw_error"
                rec["error_type"] = type(exc).__name__
                rec["error"] = str(exc)[:200]
            try:
                rec["remain_visible_on_conn"] = float(
                    c.execute("SELECT remain_kg FROM resin_pails WHERE id=?", (PAIL_A01_ID,)).fetchone()[0]
                )
            except Exception:  # noqa: BLE001
                rec["remain_visible_on_conn"] = None
        finally:
            c.close()
        with lock:
            results.append(rec)

    threads = [
        threading.Thread(target=worker, args=("A", job_a, grams_a)),
        threading.Thread(target=worker, args=("B", job_b, grams_b)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=40)
    return sorted(results, key=lambda r: r["route"])


def _duel_http(base_url: str, token: str, job_a: int, job_b: int, grams_a: int, grams_b: int) -> list[dict]:
    barrier = threading.Barrier(2, timeout=20)
    results: list[dict] = []
    lock = threading.Lock()

    def post(tag: str, job_id: int, grams: int) -> None:
        body = json.dumps({"job_id": job_id, "pour_weight_g": grams, "return_weight_g": None}).encode()
        req = urllib.request.Request(
            base_url.rstrip("/") + "/api/actions/pour-weight",
            data=body,
            headers={"Content-Type": "application/json", "X-Token": token},
            method="POST",
        )
        rec: dict = {"route": tag, "job_id": job_id, "grams": grams}
        try:
            barrier.wait()
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    rec["status"] = resp.status
                    rec["outcome"] = "success" if resp.status == 200 else "http_error"
                    rec["body"] = resp.read().decode()[:300]
            except urllib.error.HTTPError as exc:
                body_text = exc.read().decode()[:300]
                rec["status"] = exc.code
                if exc.code == 400 and "配方" in body_text:
                    rec["outcome"] = "rejected_rule"
                elif exc.code == 400:
                    rec["outcome"] = "http_error"  # 400 但不是配方门禁（参数/其他校验）
                else:
                    rec["outcome"] = "http_error"
                rec["body"] = body_text
        except Exception as exc:  # noqa: BLE001
            rec["outcome"] = "transport_error"
            rec["error_type"] = type(exc).__name__
            rec["error"] = str(exc)[:200]
        with lock:
            results.append(rec)

    threads = [
        threading.Thread(target=post, args=("A", job_a, grams_a)),
        threading.Thread(target=post, args=("B", job_b, grams_b)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=40)
    return sorted(results, key=lambda r: r["route"])


def _report_service(db_path: Path, ids: dict[str, int], keep: bool) -> bool:
    print("=" * 72)
    print("resincast-12 错绑扣料双路对打（服务层 / 独立连接 / Barrier 同发）")
    print(f"数据库: {db_path}")
    print(f"错绑桶: {PAIL_A01_CODE} {PAIL_A01_LOT} 基线余量 {PAIL_A01_BASE_REMAIN} kg")
    print(f"错绑工单: WA={ids['wrong_a']} / WB={ids['wrong_b']}（配方卡 EP-110 环氧）")
    print("-" * 72)

    wrong = _duel_service(db_path, ids["wrong_a"], 1200, ids["wrong_b"], 1500)
    wrong_ok = True
    for r in wrong:
        print(
            f"  路{r['route']} job={r['job_id']} 扣 {r['grams']}g -> "
            f"{r['outcome']}"
            + (f" [{r.get('error_type', 'RuleError')}: {r.get('error', '')}]" if r.get("error") else "")
            + f" | 本连接内 A01 余量读数={r.get('remain_visible_on_conn')}"
        )
        if r["outcome"] != "rejected_rule":
            wrong_ok = False

    remain_a01 = _remain(db_path, PAIL_A01_ID)
    lines_a01 = _count_official_lines(db_path, PAIL_A01_ID)
    print(f"  对打后新连接视角 PAIL-A01 余量 = {remain_a01} kg（应={PAIL_A01_BASE_REMAIN}）")
    print(f"  PAIL-A01 正式扣料台账行数 = {lines_a01}（应=0；None 表示台账表尚未建立）")
    if abs(remain_a01 - PAIL_A01_BASE_REMAIN) > 0.001:
        wrong_ok = False
        print("  [RED] 错绑桶正式余量被减少 —— 复现了题面错源！")
    if lines_a01 is not None and lines_a01 != 0:
        wrong_ok = False
        print("  [RED] 错绑桶落下正式扣料行 —— 错绑被当成正常扣料！")
    if not wrong_ok:
        print("  [RED] 两路错绑扣料未被同一事务门禁整笔取消（无锁/无校验/裸异常）。")

    # 阳性争用：合法配对 PAIL-B02 两路各 1.0kg，必须全部成功且精确串行
    print("-" * 72)
    print(f"阳性争用：合法桶 PAIL-B02（EP-110）基线 {PAIL_B02_BASE_REMAIN}kg，两路各扣 1000g")
    ok_res = _duel_service(db_path, ids["ok_a"], 1000, ids["ok_b"], 1000)
    ok_good = True
    for r in ok_res:
        print(f"  路{r['route']} job={r['job_id']} -> {r['outcome']} {r.get('error', '')}")
        if r["outcome"] != "success":
            ok_good = False
    remain_b02 = _remain(db_path, PAIL_B02_ID)
    expect_b02 = round(PAIL_B02_BASE_REMAIN - 2.0, 3)
    print(f"  对打后 PAIL-B02 余量 = {remain_b02} kg（应={expect_b02}）")
    if ok_good and abs(remain_b02 - expect_b02) > 0.01:
        ok_good = False
        print("  [RED] 合法并发扣料出现丢失更新/超扣（缺写锁串行化）。")

    print("=" * 72)
    verdict = wrong_ok and ok_good
    print("结论:", "[GREEN] 错绑双路全部被拦且正式账零改；合法争用串行精确。" if verdict
          else "[RED] 对打未通过——错源扣料链路仍有缺口。")
    if keep:
        print(f"场景库保留在: {db_path}")
    else:
        try:
            db_path.unlink(missing_ok=True)
        except OSError:
            pass
    return verdict


def _report_http(base_url: str, token: str, job_a: int, job_b: int) -> bool:
    print("=" * 72)
    print(f"HTTP 双路对打: {base_url} jobs={job_a}/{job_b}（各扣 1200g / 1500g）")
    res = _duel_http(base_url, token, job_a, job_b, 1200, 1500)
    good = True
    for r in res:
        print(f"  路{r['route']} -> status={r.get('status')} outcome={r['outcome']} body={r.get('body', r.get('error', ''))}")
        if r["outcome"] != "rejected_rule":
            good = False
    print("结论:", "[GREEN] 两路错绑 HTTP 扣料均被配方门禁 400 拒绝。" if good
          else "[RED] HTTP 对打存在未被配方门禁拒绝的错绑扣料。")
    print("=" * 72)
    return good


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="resincast-12 错绑扣料双路对打")
    ap.add_argument("--keep-db", type=str, default="", help="保留并使用指定场景库路径")
    ap.add_argument("--http", type=str, default="", help="对已运行栈发 HTTP 对打，如 http://127.0.0.1:13711")
    ap.add_argument("--token", type=str, default=os.environ.get("RC_TOKEN", ""), help="X-Token")
    ap.add_argument("--job-a", type=int, default=0)
    ap.add_argument("--job-b", type=int, default=0)
    args = ap.parse_args(argv)

    if args.http:
        if not args.token or not args.job_a or not args.job_b:
            print("HTTP 模式需要 --token、--job-a、--job-b（或 RC_TOKEN 环境变量）。", file=sys.stderr)
            return 2
        return 0 if _report_http(args.http, args.token, args.job_a, args.job_b) else 1

    if args.keep_db:
        db_path = Path(args.keep_db)
        if not db_path.exists():
            ids = _build_scenario_db(db_path)
        else:
            # 已存在的库：直接查两张对打工单（按固定工单号）
            c = sqlite3.connect(str(db_path))
            try:
                ids = {
                    k: int(c.execute("SELECT id FROM casting_jobs WHERE job_code=?", (code,)).fetchone()[0])
                    for k, code in {
                        "wrong_a": "RC-F12-DUEL-WA", "wrong_b": "RC-F12-DUEL-WB",
                        "ok_a": "RC-F12-DUEL-OKA", "ok_b": "RC-F12-DUEL-OKB",
                    }.items()
                }
            finally:
                c.close()
        keep = True
    else:
        fd, name = tempfile.mkstemp(suffix=".db", prefix="rc_f12_duel_")
        os.close(fd)
        db_path = Path(name)
        ids = _build_scenario_db(db_path)
        keep = False

    return 0 if _report_service(db_path, ids, keep) else 1


if __name__ == "__main__":
    raise SystemExit(main())
