"""班组报表与汇总导出（只读）。"""
from __future__ import annotations

import sqlite3
from typing import Any

from backend.casting import jobs as job_svc
from backend.config import JOB_STATUS_RELEASE


def _qualified_output(conn: sqlite3.Connection) -> int:
    """合格产量：状态为合格待出，且不含错绑/未升正影子错源件。"""
    row = conn.execute(
        """
        SELECT COUNT(*) FROM casting_jobs j
        WHERE j.status = ?
          AND NOT EXISTS (
              SELECT 1 FROM wrong_source_records w
              WHERE w.job_id = j.id AND w.status = '影子错源'
          )
          AND NOT EXISTS (
              SELECT 1 FROM resin_pails p
              WHERE p.id = j.pail_id AND j.pail_id IS NOT NULL
                AND p.recipe_id <> j.recipe_id
          )
        """,
        (JOB_STATUS_RELEASE,),
    ).fetchone()
    return int(row[0])


def daily_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    buckets = job_svc.metrics_buckets(conn)
    trials = conn.execute(
        "SELECT COUNT(*) FROM casting_jobs WHERE is_trial = 1"
    ).fetchone()[0]
    scrap = conn.execute(
        "SELECT COUNT(*) FROM casting_jobs WHERE status IN ('整模报废','影子隔离')"
    ).fetchone()[0]
    wrong_source_open = conn.execute(
        "SELECT COUNT(*) FROM wrong_source_records WHERE status = '影子错源'"
    ).fetchone()[0]
    return {
        "buckets": buckets,
        "trial_jobs": int(trials),
        "scrap_or_shadow": int(scrap),
        "qualified_output": _qualified_output(conn),
        "wrong_source_open": int(wrong_source_open),
    }


def mold_utilization(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT m.mold_code, m.status, COUNT(c.id) AS claim_count
        FROM molds m
        LEFT JOIN mold_claims c ON c.mold_id = m.id
        GROUP BY m.id
        ORDER BY claim_count DESC
        """
    ).fetchall()
    return [{k: r[k] for k in r.keys()} for r in rows]


def pail_turnover(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT pail_code, gross_kg, remain_kg,
               ROUND(100.0 * remain_kg / gross_kg, 1) AS remain_pct
        FROM resin_pails
        ORDER BY remain_pct ASC
        """
    ).fetchall()
    return [{k: r[k] for k in r.keys()} for r in rows]


def bay_heatmap(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT bay_code, zone, status, probe_ok, target_c
        FROM cure_bays ORDER BY zone, bay_code
        """
    ).fetchall()
    out = []
    for r in rows:
        row = {k: r[k] for k in r.keys()}
        row["heat"] = 1.0 if r["status"] == "固化中" else 0.2
        if not int(r["probe_ok"]):
            row["heat"] = 0.0
        out.append(row)
    return out


def compose_shift_report(conn: sqlite3.Connection) -> dict[str, Any]:
    from backend.inventory import wrong_source as ws_svc

    return {
        "summary": daily_summary(conn),
        "molds": mold_utilization(conn),
        "pails": pail_turnover(conn),
        "bays": bay_heatmap(conn),
        "wrong_source_records": ws_svc.list_shadow_records(conn),
    }
