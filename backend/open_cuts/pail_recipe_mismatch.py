"""开切空桩：料桶号绑错配方致错源（resincast-12 主链路）。

规则落地：桶贴（料桶库存服务绑定 resin_pails.recipe_id + 批次）与
浇注工单服务上的配方卡（casting_jobs.recipe_id）必须一致；不一致时
扣料写口在同一事务内整笔取消（甲），或先落影子错源条、改对后原子升正（乙）。
本注册处理器是规则的可调用锚点，主链路实际门禁在
``backend.inventory.pails.assert_label_matches_recipe`` 与
``backend.inventory.wrong_source``。
"""
from __future__ import annotations

from typing import Any

from backend.open_cuts import register


@register("pail_recipe_mismatch")
def enforce_stub(ctx: dict[str, Any]) -> None:
    """ctx: {conn, pail_id, recipe_id, job_code?}；不符抛 RuleError。"""
    conn = ctx["conn"]
    from backend.inventory import pails as pail_svc

    pail_svc.assert_label_matches_recipe(
        conn,
        int(ctx["pail_id"]),
        int(ctx["recipe_id"]),
        job_code=str(ctx.get("job_code", "")),
    )


def describe() -> str:
    return "料桶号绑错配方致错源"
