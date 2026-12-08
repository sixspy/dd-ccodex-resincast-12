"""模具型谱、行业旁路与只读手册片段（加厚母仓）。"""
from __future__ import annotations

from typing import Any

MNEMONIC_SECTION_ID = "pickup-mnemonic-resincast-12"

# resincast-12 领料口诀：桶贴批次 ↔ 配方卡的唯一正确映射。
# 口诀不得把聚氨酯桶说成环氧；桶贴与配方卡对不上时龙头关闭、整笔取消。
PICKUP_MNEMONIC: dict[str, Any] = {
    "section_id": MNEMONIC_SECTION_ID,
    "title": "领料口诀 · 桶贴对配方（resincast-12）",
    "rule": "桶贴先行、对卡再领；桶贴与配方卡一致才准开龙头，对不上整笔取消、模腔不得进料。",
    "mappings": [
        {
            "pail_code": "PAIL-A01",
            "batch_lot": "L2025-1101",
            "location": "A区-架1",
            "resin_type": "聚氨酯浇材",
            "recipe_code": "PU-320",
            "use_for": "叶轮系列聚氨酯工单（如 MOLD-A-01 双叶面叶轮）",
        },
        {
            "pail_code": "PAIL-B02",
            "batch_lot": "L2025-1108",
            "location": "B区-架2",
            "resin_type": "环氧树脂",
            "recipe_code": "EP-110",
            "use_for": "阀体厚壁环氧工单（如 MOLD-B-02 三通阀体）",
        },
        {
            "pail_code": "PAIL-C03",
            "batch_lot": "L2025-1110",
            "location": "C区-脱气柜",
            "resin_type": "透明浇材",
            "recipe_code": "CLR-09",
            "use_for": "罩壳透明件工单（如 MOLD-C-03 上盖罩壳）",
        },
    ],
    "body": (
        "领料口诀（resincast-12）：一看桶肩桶贴，二对工单配方卡，三开龙头。"
        "PAIL-A01（批次 L2025-1101，A区-架1）桶贴是聚氨酯浇材 PU-320，"
        "只跟聚氨酯叶轮配方工单；PAIL-B02（批次 L2025-1108，B区-架2）桶贴是环氧树脂 EP-110，"
        "专供阀体厚壁环氧工单；PAIL-C03（批次 L2025-1110）是透明浇材 CLR-09。"
        "桶贴与配方卡对不上时，该桶龙头保持关闭、扣料整笔取消，模腔不得进料；"
        "错绑出料先落影子错源条，改对绑定后才准原子升正。"
    ),
}

MOLD_SERIES: list[dict[str, Any]] = [
    {
        "series": "RC-A",
        "name": "叶轮冷铸系列",
        "cavities": ["A1双叶面", "A2单叶面", "A3导流圈"],
        "vacuum_min_kpa": 90,
        "cure_hours": 6,
    },
    {
        "series": "RC-B",
        "name": "阀体冷铸系列",
        "cavities": ["B1三通", "B2弯通", "B3直桶"],
        "vacuum_min_kpa": 88,
        "cure_hours": 8,
    },
    {
        "series": "RC-C",
        "name": "罩壳冷铸系列",
        "cavities": ["C1上盖", "C2下座", "C3围框"],
        "vacuum_min_kpa": 85,
        "cure_hours": 5,
    },
]

RESIN_NOTE_BLOCKS: list[str] = [
    "聚氨酯浇材在低于15摄氏度时黏度上升，搅拌时间须按配方表延长两到三分钟。",
    "填料占比超过百分之三十五时真空排气时间不得少于九十秒。",
    "透明件浇铸须使用脱气料桶并在浇注前复检真空计零点。",
    "试铸批次须在库页单独打标，禁止与量产出库混戳。",
    "脱模剂喷涂后须等待表面溶剂挥发再进行合模，否则合模传感器误判到位。",
    "固化房探头每班次零点校准，断线状态禁止开启计时器。",
    "余料回称与浇注重量须同一称台同一笔事务内落账。",
    "硬度试样至少等待四小时方可从随模样条取样。",
    "影子隔离批次须转入隔离货架并保留可追工单号。",
    "整模报废须同步释放模具占用并清空固化房位绑定。",
]


def handbook_sections() -> list[dict[str, str]]:
    sections: list[dict[str, str]] = [
        {
            "id": PICKUP_MNEMONIC["section_id"],
            "title": PICKUP_MNEMONIC["title"],
            "body": PICKUP_MNEMONIC["body"],
            "kind": "mnemonic",
        }
    ]
    for i, block in enumerate(RESIN_NOTE_BLOCKS, start=1):
        sections.append({"id": f"note-{i:02d}", "title": f"浇铸须知 {i}", "body": block})
    for spec in MOLD_SERIES:
        body = (
            f"系列 {spec['series']} {spec['name']}，型腔包括"
            f"{'、'.join(spec['cavities'])}；"
            f"真空下限 {spec['vacuum_min_kpa']} kPa，"
            f"标称固化 {spec['cure_hours']} 小时。"
        )
        sections.append(
            {
                "id": spec["series"],
                "title": spec["name"],
                "body": body,
            }
        )
    return sections


def mold_series_for_code(mold_code: str) -> dict[str, Any] | None:
    prefix = mold_code.split("-")[0] if "-" in mold_code else mold_code[:4]
    for spec in MOLD_SERIES:
        if prefix.startswith(spec["series"].replace("RC", "MOLD")):
            return spec
    if mold_code.startswith("MOLD-A"):
        return MOLD_SERIES[0]
    if mold_code.startswith("MOLD-B"):
        return MOLD_SERIES[1]
    if mold_code.startswith("MOLD-C"):
        return MOLD_SERIES[2]
    return None


def vacuum_hint_for_mold(mold_code: str) -> float:
    spec = mold_series_for_code(mold_code)
    return float(spec["vacuum_min_kpa"]) if spec else 85.0