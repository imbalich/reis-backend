#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
YGZN2Q271 偏差诊断表：按件×年对照「实际故障 / 基线预测 / 暴露构成」。

用途：
  - 看哪几年、哪个件偏差大
  - 对照窗口内上线结构（已上线/窗内上线/跳过）与暴露小时，判断是车队变化还是风险水平问题
  - 基线：α=1、暴露校准关闭、删失下采样关闭；曲线统一在 FIT_CUTOFF 拟合一次再回看各年

跑法：
  python -m backend.app.forecast.script.imba.forecast_ygzn2q271_bias_diagnose
"""
from __future__ import annotations

import asyncio
import sys
import traceback
from pathlib import Path

import numpy as np
import pandas as pd
from openpyxl.utils import get_column_letter
from sqlalchemy import desc, func, select

project_root = Path(__file__).resolve().parents[5]
sys.path.insert(0, str(project_root))

from backend.app.datamanage.model import FailureModel
from backend.app.fit.utils.time_utils import dateutils
from backend.app.fit_aaron.service.calibration_exposure_experiment import (
    is_exposure_calibration_active,
)
from backend.app.fit_aaron.service.calibration_risk_experiment import is_risk_scale_active
from backend.app.fit_aaron.service.censor_sample_experiment import CENSOR_SAMPLE_ENABLED
from backend.app.forecast.schema.forecast_param import PartFitCurvesParam
from backend.app.forecast.service.part_forecast_service import PartForecastService, part_forecast_service
from backend.common.despatch_offset import NEW_BUILD_DESPATCH_OFFSET_DAYS
from backend.common.product_config import apply_product_config_code_filter
from backend.database.db import async_db_session

MODEL = "YGZN2Q271"
CONFIG = "PS00"
PARTS = [
    "CNR0000615870",
    "CNR0000622160",
    "CNR0000622161",
    "CNR0000637935",
    "CNR0000637936",
    "M000000717648",
    "Z500000189932",
]

# 与校准实验一致：一条部署曲线回看多年
FIT_CUTOFF = "2025-01-01"

WINDOWS = [
    ("2019", "2019-01-01", "2020-01-01"),
    ("2020", "2020-01-01", "2021-01-01"),
    ("2021", "2021-01-01", "2022-01-01"),
    ("2022", "2022-01-01", "2023-01-01"),
    ("2023", "2023-01-01", "2024-01-01"),
    ("2024", "2024-01-01", "2025-01-01"),
    ("2025", "2025-01-01", "2026-01-01"),
]

OUTPUT = Path(__file__).resolve().parent / (
    f"YGZN2Q271_PS00_偏差诊断_实际vs基线预测vs暴露_截止{FIT_CUTOFF}.xlsx"
)


def deviation_rate(predicted, actual) -> float | None:
    if predicted is None or actual in (None, 0) or pd.isna(predicted):
        return None
    return (float(predicted) - float(actual)) / float(actual)


async def load_part_names(parts: list[str]) -> dict[str, str]:
    names: dict[str, str] = {part: "" for part in parts}
    if not parts:
        return names
    async with async_db_session() as db:
        where_list = [
            FailureModel.product_model == MODEL,
            FailureModel.fault_material_code.in_(parts),
            FailureModel.fault_location.isnot(None),
            FailureModel.fault_location != "",
        ]
        apply_product_config_code_filter(where_list, FailureModel.product_config_code, CONFIG)
        stmt = (
            select(
                FailureModel.fault_material_code,
                FailureModel.fault_location,
                func.count().label("cnt"),
            )
            .where(*where_list)
            .group_by(FailureModel.fault_material_code, FailureModel.fault_location)
            .order_by(FailureModel.fault_material_code, desc("cnt"))
        )
        for material_code, location, _cnt in (await db.execute(stmt)).all():
            code = (material_code or "").strip()
            if code in names and not names[code]:
                names[code] = str(location).strip()
    return names


async def count_window_failures(part: str, start: str, end: str) -> int:
    async with async_db_session() as db:
        where_list = [
            FailureModel.product_model == MODEL,
            FailureModel.fault_material_code == part,
            FailureModel.is_zero_distance == 0,
            FailureModel.manufacturing_date.isnot(None),
            FailureModel.discovery_date >= start,
            FailureModel.discovery_date <= end,
        ]
        apply_product_config_code_filter(where_list, FailureModel.product_config_code, CONFIG)
        count = await db.scalar(
            select(func.count()).select_from(FailureModel).where(*where_list)
        )
        return int(count or 0)


def exposure_stats(
    units,
    start_hours: list[float],
    end_hours: list[float],
) -> dict:
    in_service = PartForecastService._SITUATION_IN_SERVICE
    entered = PartForecastService._SITUATION_ENTERED
    skipped = PartForecastService._SITUATION_SKIPPED
    n_in = sum(u.situation == in_service for u in units)
    n_enter = sum(u.situation == entered for u in units)
    n_skip = sum(u.situation == skipped for u in units)
    if start_hours:
        ages_a = np.asarray(start_hours, dtype=float)
        ages_b = np.asarray(end_hours, dtype=float)
        exposure = ages_b - ages_a
        return {
            "窗口前已上线台数": n_in,
            "窗口内上线台数": n_enter,
            "上线晚于结束跳过台数": n_skip,
            "参与预测台数": len(start_hours),
            "A点运行小时合计": float(ages_a.sum()),
            "B点运行小时合计": float(ages_b.sum()),
            "窗口暴露小时合计": float(exposure.sum()),
            "A点运行小时中位数": float(np.median(ages_a)),
            "窗口暴露小时中位数": float(np.median(exposure)),
            "A点运行小时均值": float(ages_a.mean()),
        }
    return {
        "窗口前已上线台数": n_in,
        "窗口内上线台数": n_enter,
        "上线晚于结束跳过台数": n_skip,
        "参与预测台数": 0,
        "A点运行小时合计": 0.0,
        "B点运行小时合计": 0.0,
        "窗口暴露小时合计": 0.0,
        "A点运行小时中位数": None,
        "窗口暴露小时中位数": None,
        "A点运行小时均值": None,
    }


async def main() -> None:
    if CENSOR_SAMPLE_ENABLED:
        print("警告: 删失下采样仍开启，诊断会被污染。", flush=True)
    if is_exposure_calibration_active():
        print("警告: 暴露校准仍开启，请保持 MODE=none。", flush=True)
    if is_risk_scale_active():
        print("警告: 风险缩放仍开启，基线应对 α=1；请 clear。", flush=True)

    part_names = await load_part_names(PARTS)
    print("加载型号级上线日与运行小时…", flush=True)
    hours_per_day = await part_forecast_service._hours_per_day(MODEL, CONFIG)
    online_by_product = await part_forecast_service._product_online_dates1(MODEL, CONFIG)

    summary_rows: list[dict] = []
    unit_rows: list[dict] = []  # 可选：过大则只写汇总；这里写「按窗抽样」太重，改为只汇总

    for part in PARTS:
        part_name = part_names.get(part, "")
        print(f"拟合 {part} {part_name} @ {FIT_CUTOFF}", flush=True)
        try:
            curves = await part_forecast_service.fit_curves(
                PartFitCurvesParam(
                    model=MODEL,
                    part=part,
                    product_config_code=CONFIG,
                    input_date=FIT_CUTOFF,
                )
            )
            curve = part_forecast_service.select_curve(curves)
            distribution = await part_forecast_service._distribution_from_curve(curve)
            bom = float(await part_forecast_service._bom_quantity(MODEL, CONFIG, part))
            fit_error = ""
            dist_name = curve.distribution
            bic = curve.bic
        except Exception as exc:  # noqa: BLE001
            fit_error = str(getattr(exc, "msg", exc))
            print(f"  拟合失败: {fit_error}", flush=True)
            traceback.print_exc()
            distribution = None
            bom = None
            dist_name = ""
            bic = None
            curve = None

        for label, start, end in WINDOWS:
            print(f"  诊断 {part} {label} {start}->{end}", flush=True)
            actual = await count_window_failures(part, start, end)
            point_a = dateutils.validate_and_parse_date(start)
            point_b = dateutils.validate_and_parse_date(end)
            units, start_hours, end_hours = part_forecast_service._classify_units1(
                online_by_product, point_a, point_b, hours_per_day
            )
            exp = exposure_stats(units, start_hours, end_hours)

            predicted = None
            product_qty = None
            pred_error = fit_error
            if distribution is not None and start_hours and bom is not None:
                try:
                    diffs = part_forecast_service._cdf_differences(
                        distribution, start_hours, end_hours
                    )
                    product_qty = float(sum(diffs))
                    predicted = product_qty * bom
                except Exception as exc:  # noqa: BLE001
                    pred_error = str(getattr(exc, "msg", exc))
                    traceback.print_exc()

            bias = deviation_rate(predicted, actual)
            row = {
                "型号": MODEL,
                "派生码": CONFIG,
                "物料编码": part,
                "部件名称": part_name,
                "窗口": label,
                "窗口开始": start,
                "窗口结束": end,
                "拟合截止": FIT_CUTOFF,
                "业务上线偏移天": NEW_BUILD_DESPATCH_OFFSET_DAYS,
                "每天运行小时": hours_per_day,
                "分布": dist_name,
                "BIC": bic,
                "BOM用量": bom,
                "实际故障次数": actual,
                "基线预测次数": predicted,
                "乘BOM前次数": product_qty,
                "偏差率": bias,
                "偏差绝对次数": (
                    None
                    if predicted is None
                    else float(predicted) - float(actual)
                ),
                **exp,
                "错误": pred_error,
            }
            summary_rows.append(row)

            # 台份明细过大：仅对偏差绝对次数最大的窗口保留？这里改为不写全量台份，
            # 另出一张「暴露结构」已在汇总中。需要时可再开。
            _ = unit_rows

    summary_df = pd.DataFrame(summary_rows)

    # 按件汇总：近年是否抬升
    part_pivot_actual = summary_df.pivot_table(
        index="物料编码", columns="窗口", values="实际故障次数", aggfunc="first"
    )
    part_pivot_pred = summary_df.pivot_table(
        index="物料编码", columns="窗口", values="基线预测次数", aggfunc="first"
    )
    part_pivot_bias = summary_df.pivot_table(
        index="物料编码", columns="窗口", values="偏差率", aggfunc="first"
    )
    part_pivot_exp = summary_df.pivot_table(
        index="物料编码", columns="窗口", values="窗口暴露小时合计", aggfunc="first"
    )

    # 件级结论摘要
    abstracts: list[dict] = []
    for part in PARTS:
        sub = summary_df[summary_df["物料编码"] == part].copy()
        if sub.empty:
            continue
        y2024 = sub[sub["窗口"] == "2024"]
        y2025 = sub[sub["窗口"] == "2025"]
        y2023 = sub[sub["窗口"] == "2023"]

        def _val(frame, col):
            if frame.empty:
                return None
            v = frame.iloc[0][col]
            return None if pd.isna(v) else v

        a24, p24, b24 = _val(y2024, "实际故障次数"), _val(y2024, "基线预测次数"), _val(y2024, "偏差率")
        a25, p25, b25 = _val(y2025, "实际故障次数"), _val(y2025, "基线预测次数"), _val(y2025, "偏差率")
        a23, p23, b23 = _val(y2023, "实际故障次数"), _val(y2023, "基线预测次数"), _val(y2023, "偏差率")
        e24, e25 = _val(y2024, "窗口暴露小时合计"), _val(y2025, "窗口暴露小时合计")

        notes = []
        if a24 is not None and a23 is not None and a23 > 0 and a24 > 1.5 * a23:
            notes.append("2024实际相对2023明显抬升")
        if a25 is not None and a24 is not None and a24 > 0 and a25 > 1.5 * a24:
            notes.append("2025实际相对2024明显抬升")
        if b24 is not None and b23 is not None and b24 * b23 < 0:
            notes.append("2023与2024偏差方向相反")
        if b25 is not None and abs(b25) > 0.3:
            notes.append("2025偏差率超过±30%")
        if e24 is not None and e25 is not None and e24 > 0 and abs(e25 / e24 - 1) < 0.15:
            if a25 is not None and a24 is not None and a24 > 0 and a25 > 1.3 * a24:
                notes.append("2025暴露与2024接近但实际明显增加→更像风险/工况变化")

        abstracts.append(
            {
                "物料编码": part,
                "部件名称": part_names.get(part, ""),
                "分布": _val(y2025 if not y2025.empty else sub, "分布"),
                "2023实际": a23,
                "2023预测": p23,
                "2023偏差率": b23,
                "2024实际": a24,
                "2024预测": p24,
                "2024偏差率": b24,
                "2025实际": a25,
                "2025预测": p25,
                "2025偏差率": b25,
                "2024暴露小时合计": e24,
                "2025暴露小时合计": e25,
                "诊断提示": "；".join(notes) if notes else "未见自动规则命中",
            }
        )

    guide = pd.DataFrame(
        [
            {
                "项": "汇总",
                "说明": "每个物料×每个年份一行：实际、基线预测、偏差、暴露构成",
            },
            {
                "项": "件级摘要",
                "说明": "聚焦2023–2025，带自动诊断提示",
            },
            {
                "项": "实际透视",
                "说明": "物料×年 实际故障次数宽表",
            },
            {
                "项": "预测透视",
                "说明": "物料×年 基线预测次数宽表（同一FIT_CUTOFF曲线回看）",
            },
            {
                "项": "偏差率透视",
                "说明": "物料×年 偏差率；(预测-实际)/实际",
            },
            {
                "项": "暴露透视",
                "说明": "物料×年 窗口暴露小时合计，用于判断车队暴露是否同步变化",
            },
            {
                "项": "阅读要点",
                "说明": (
                    "若实际大涨但暴露几乎不变→偏风险/工况；"
                    "若预测与暴露同向变、实际不同向→模型风险水平问题；"
                    "若各年偏差正负交替→单一α/δ很难修好。"
                ),
            },
            {
                "项": "口径",
                "说明": (
                    f"拟合截止={FIT_CUTOFF}；上线偏移={NEW_BUILD_DESPATCH_OFFSET_DAYS}天；"
                    "实际计数与预测脚本相同过滤；风险缩放/暴露校准应关闭。"
                ),
            },
        ]
    )

    with pd.ExcelWriter(OUTPUT, engine="openpyxl") as writer:
        guide.to_excel(writer, sheet_name="阅读说明", index=False)
        pd.DataFrame(abstracts).to_excel(writer, sheet_name="件级摘要", index=False)
        summary_df.to_excel(writer, sheet_name="汇总", index=False)
        part_pivot_actual.to_excel(writer, sheet_name="实际透视")
        part_pivot_pred.to_excel(writer, sheet_name="预测透视")
        part_pivot_bias.to_excel(writer, sheet_name="偏差率透视")
        part_pivot_exp.to_excel(writer, sheet_name="暴露透视")

        for sheet_name, df in [
            ("件级摘要", pd.DataFrame(abstracts)),
            ("汇总", summary_df),
        ]:
            if "偏差率" in df.columns or any("偏差率" in str(c) for c in df.columns):
                ws = writer.sheets[sheet_name]
                for col_name in df.columns:
                    if "偏差率" not in str(col_name):
                        continue
                    col = df.columns.get_loc(col_name) + 1
                    letter = get_column_letter(col)
                    for row_idx in range(2, len(df) + 2):
                        ws[f"{letter}{row_idx}"].number_format = "0.00%"
        # 偏差率透视整表百分比
        bias_sheet = writer.sheets["偏差率透视"]
        for row_idx in range(2, len(part_pivot_bias) + 2):
            for col_idx in range(2, len(part_pivot_bias.columns) + 2):
                bias_sheet.cell(row=row_idx, column=col_idx).number_format = "0.00%"

    print(f"完成 {OUTPUT}", flush=True)
    for row in abstracts:
        print(
            f"{row['物料编码']}: 2025偏差={row['2025偏差率']} | {row['诊断提示']}",
            flush=True,
        )


if __name__ == "__main__":
    asyncio.run(main())
