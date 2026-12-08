#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""依次跑 YJ105A1 / YJ105B / YJ105C。不改 forecast_joint_mle_pilot 算法，只覆盖 MODEL/PARTS/OUTPUT。"""
from __future__ import annotations

import asyncio
from pathlib import Path

from backend.app.forecast.script.imba import forecast_joint_mle_pilot as pilot

JOBS: list[tuple[str, list[str]]] = [
    (
        "YJ105A1",
        [
            "Z500000034232",
            "Z500000047654",
            "Z500000047660",
            "CNR0000019329",
            "Z500000034148",
            "Z500000034099",
            "CNR0000308153",
            "Z500000048142",
            "Z500000034516",
            "Z500000047649",
            "Z500000034171",
            "Z500000034211",
            "Z500000034230",
            "Z500000070579",
            "Z500000034518",
            "Z500000138956",
            "Z500000207803",
            "Z500000048298",
            "Z500000070580",
            "Z500000138957",
            "Z500000138958",
            "Z500000034095",
            "Z500000084929",
            "CNR0000456546",
            "M000000741463",
            "M000002155954",
            "Z500000034174",
            "Z500000034201",
        ],
    ),
    (
        "YJ105B",
        [
            "Z500000047654",
            "Z500000034232",
            "Z500000044428",
            "CNR0000308153",
            "Z500000034220",
            "Z500000048142",
            "CNR0000019329",
            "M000002155961",
            "Z500000044579",
            "Z500000044438",
            "CNR0000147763",
            "Z500000034619",
            "Z500000054553",
        ],
    ),
    (
        "YJ105C",
        [
            "Z500000055992",
            "Z500000055991",
            "Z500000034148",
            "Z500000048142",
            "CNR0000308153",
            "Z500000034171",
            "Z500000056109",
            "CNR0000019329",
            "Z500000047660",
        ],
    ),
]


async def run_all() -> None:
    out_dir = Path(pilot.__file__).resolve().parent
    for model, parts in JOBS:
        pilot.MODEL = model
        pilot.PARTS = parts
        pilot.OUTPUT = out_dir / (
            f"{model}_{pilot.CONFIG}_联合MLE_"
            f"{'分布计数选优' if pilot.DIST_SELECT_BY_COUNT else 'BIC路径'}"
            f"_强衰减_老化α1_FIT{pilot.FIT_CUTOFF}.xlsx"
        )
        print(f"\n########## 开始 {model} parts={len(parts)} ##########", flush=True)
        await pilot.main()
        print(f"########## 结束 {model} -> {pilot.OUTPUT} ##########", flush=True)


if __name__ == "__main__":
    asyncio.run(run_all())
