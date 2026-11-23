#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
YGZN2Q271 暴露校准 δ 网格：单截止拟合 + 历史年回看调参 + 验证年评估。

协议：
  - 搜索对象是有效上线天数 D_eff∈[0, MAX]（粗步长 + 最优点附近细化），δ=D_eff-D_base
  - 强制 D_eff>=0，避免上线早于发运导致观察期/小时口径为负
  - 每个 D_eff、每个件号：只在 FIT_CUTOFF 拟合一次，再回看 TUNE_WINDOWS 选优
  - VALIDATE_WINDOWS 只验收；拟合与预测共用同一 D_eff
  - 请保持 CENSOR_SAMPLE_ENABLED=False

说明：历史回看不是严格样本外预报（曲线已见过那些年的失效/删失），
      目的是为「即将用于预测验证年的那条曲线」校准暴露口径。

跑法：
  python -m backend.app.forecast.script.imba.forecast_ygzn2q271_cal_exposure_grid
"""
from __future__ import annotations

import asyncio
import sys
import traceback
from pathlib import Path

import pandas as pd
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select

project_root = Path(__file__).resolve().parents[5]
sys.path.insert(0, str(project_root))

from backend.app.datamanage.model import FailureModel
from backend.app.fit_aaron.service.calibration_exposure_experiment import (
    clear_exposure_delta,
    describe_exposure_calibration,
    get_effective_despatch_offset_days,
    get_exposure_delta_days,
    set_exposure_delta,
)
from backend.app.fit_aaron.service.censor_sample_experiment import CENSOR_SAMPLE_ENABLED
from backend.app.forecast.schema.forecast_param import PartFitCurvesParam, PartForecastParam
from backend.app.forecast.service.part_forecast_service import part_forecast_service
from backend.common.despatch_offset import NEW_BUILD_DESPATCH_OFFSET_DAYS
from backend.common.product_config import apply_product_config_code_filter
from backend.database.db import async_db_session

MODEL = "YGZN2Q271"
CONFIG = "PS00"
PARTS = [
    # "CNR0000615870",
    # "CNR0000622160",
    # "CNR0000622161",
    "CNR0000637935",
    # "CNR0000637936",
    # "M000000717648",
    # "Z500000189932",
]

# 部署/目标曲线的拟合截止（验证年窗口起点）
FIT_CUTOFF = "2025-01-01"

# 调参：用 FIT_CUTOFF 曲线回看这些历史窗（不参与再拟合）
TUNE_WINDOWS = [
    ("2024", "2024-01-01", "2025-01-01"),
    ("2023", "2023-01-01", "2024-01-01"),
    ("2022", "2022-01-01", "2023-01-01"),
    ("2021", "2021-01-01", "2022-01-01"),
    ("2020", "2020-01-01", "2021-01-01"),
    ("2019", "2019-01-01", "2020-01-01"),
]

# 验证窗：不参与选 δ
VALIDATE_WINDOWS = [
    ("2025", "2025-01-01", "2026-01-01"),
]

# ---------------------------------------------------------------------------
# 搜索的是「有效上线偏移天数」D_eff（发运日 + D_eff），不是随意正负乱加的 δ。
# δ = D_eff - D_base；强制 D_eff >= 0，避免上线早于发运、观察期/小时口径变负。
# 粗搜 + 最优点附近细化，避免写死一串加减格子、又卡在网格边界。
# ---------------------------------------------------------------------------
EFFECTIVE_OFFSET_MIN = 0
EFFECTIVE_OFFSET_MAX = 120
COARSE_STEP = 10
REFINE_RADIUS = 10
REFINE_STEP = 2

OUTPUT = Path(__file__).resolve().parent / (
    f"YGZN2Q271_PS00_暴露校准δ网格_单截止回看_base{NEW_BUILD_DESPATCH_OFFSET_DAYS}.xlsx"
)

ROLE_CN = {
    "tune": "调参回看",
    "validate": "验证",
    "validate_baseline": "验证基线δ=0",
}
PHASE_CN = {"coarse": "粗搜", "refine": "细化"}


def build_effective_offset_schedule() -> list[int]:
    """先粗步长扫 [MIN, MAX]，再在最优附近细扫（细扫在 main 里二次追加）。"""
    if EFFECTIVE_OFFSET_MAX < EFFECTIVE_OFFSET_MIN:
        raise ValueError("EFFECTIVE_OFFSET_MAX 不能小于 MIN")
    coarse = list(
        range(EFFECTIVE_OFFSET_MIN, EFFECTIVE_OFFSET_MAX + 1, COARSE_STEP)
    )
    if coarse[-1] != EFFECTIVE_OFFSET_MAX:
        coarse.append(EFFECTIVE_OFFSET_MAX)
    # 基线 D_base 必须在候选里，便于对照
    base = int(NEW_BUILD_DESPATCH_OFFSET_DAYS)
    if EFFECTIVE_OFFSET_MIN <= base <= EFFECTIVE_OFFSET_MAX and base not in coarse:
        coarse.append(base)
        coarse.sort()
    return coarse


def delta_from_effective(effective_offset: int) -> int:
    return int(effective_offset) - int(NEW_BUILD_DESPATCH_OFFSET_DAYS)


def refine_effective_offsets(best_effective: int) -> list[int]:
    lo = max(EFFECTIVE_OFFSET_MIN, best_effective - REFINE_RADIUS)
    hi = min(EFFECTIVE_OFFSET_MAX, best_effective + REFINE_RADIUS)
    return list(range(lo, hi + 1, REFINE_STEP))


def deviation_rate(predicted, actual) -> float | None:
    if predicted is None or actual in (None, 0) or pd.isna(predicted):
        return None
    return (float(predicted) - float(actual)) / float(actual)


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


async def fit_best_curve(part: str, fit_cutoff: str):
    """在 fit_cutoff 拟合一次，返回 BIC 最优曲线。"""
    curves = await part_forecast_service.fit_curves(
        PartFitCurvesParam(
            model=MODEL,
            part=part,
            product_config_code=CONFIG,
            input_date=fit_cutoff,
        )
    )
    return part_forecast_service.select_curve(curves)


async def predict_window(part: str, start: str, end: str, *, curve) -> tuple[float | None, str, str]:
    """用已拟合曲线预测窗口；不再拟合。"""
    try:
        result = await part_forecast_service.forecast1(
            PartForecastParam(
                model=MODEL,
                part=part,
                product_config_code=CONFIG,
                input_date=start,
                end_date=end,
                fit_date=FIT_CUTOFF,
            ),
            curve=curve,
        )
        dist = result.trace.distribution if result.trace else ""
        return float(result.quantity), dist, ""
    except Exception as exc:  # noqa: BLE001
        return None, "", str(getattr(exc, "msg", exc))


def score_rows(rows: list[dict]) -> dict:
    """加权绝对偏差：sum|pred-actual| / sum(actual)。"""
    usable = [
        r
        for r in rows
        if r.get("实际故障次数") not in (None, 0) and r.get("预测次数") is not None
    ]
    if not usable:
        return {
            "score_wape": None,
            "mean_abs_bias": None,
            "n_pairs": 0,
            "sum_actual": 0.0,
            "sum_pred": 0.0,
        }
    sum_actual = sum(float(r["实际故障次数"]) for r in usable)
    sum_abs = sum(abs(float(r["预测次数"]) - float(r["实际故障次数"])) for r in usable)
    sum_pred = sum(float(r["预测次数"]) for r in usable)
    abs_biases = [
        abs(deviation_rate(r["预测次数"], r["实际故障次数"]))
        for r in usable
        if deviation_rate(r["预测次数"], r["实际故障次数"]) is not None
    ]
    return {
        "score_wape": (sum_abs / sum_actual) if sum_actual else None,
        "mean_abs_bias": (sum(abs_biases) / len(abs_biases)) if abs_biases else None,
        "n_pairs": len(usable),
        "sum_actual": sum_actual,
        "sum_pred": sum_pred,
    }


async def run_protocol_for_delta(
    delta: int,
    windows: list[tuple[str, str, str]],
    role: str,
) -> list[dict]:
    """
    每个件号：FIT_CUTOFF 拟合一次 → 用同一曲线扫所有 windows。
    """
    set_exposure_delta(delta)
    rows: list[dict] = []
    effective = get_effective_despatch_offset_days(for_forecast=True)
    for part in PARTS:
        print(
            f"  [{role}] δ={delta} eff={effective} 拟合 {part} @ {FIT_CUTOFF}",
            flush=True,
        )
        try:
            curve = await fit_best_curve(part, FIT_CUTOFF)
        except Exception as exc:  # noqa: BLE001
            err = str(getattr(exc, "msg", exc))
            print(f"    拟合失败: {err}", flush=True)
            traceback.print_exc()
            for label, start, end in windows:
                actual = await count_window_failures(part, start, end)
                rows.append(
                    {
                        "角色": ROLE_CN.get(role, role),
                        "偏移增量δ天": delta,
                        "业务基准偏移天": NEW_BUILD_DESPATCH_OFFSET_DAYS,
                        "有效上线偏移天": effective,
                        "拟合截止": FIT_CUTOFF,
                        "物料编码": part,
                        "窗口": label,
                        "窗口开始": start,
                        "窗口结束": end,
                        "预测次数": None,
                        "实际故障次数": actual,
                        "偏差率": None,
                        "分布": "",
                        "错误": err,
                    }
                )
            continue

        for label, start, end in windows:
            print(
                f"    回看/预测 {part} {label} {start}->{end}",
                flush=True,
            )
            predicted, dist, err = await predict_window(part, start, end, curve=curve)
            if err:
                print(f"    失败: {err}", flush=True)
                traceback.print_exc()
            actual = await count_window_failures(part, start, end)
            rows.append(
                {
                    "角色": ROLE_CN.get(role, role),
                    "偏移增量δ天": delta,
                    "业务基准偏移天": NEW_BUILD_DESPATCH_OFFSET_DAYS,
                    "有效上线偏移天": effective,
                    "拟合截止": FIT_CUTOFF,
                    "物料编码": part,
                    "窗口": label,
                    "窗口开始": start,
                    "窗口结束": end,
                    "预测次数": predicted,
                    "实际故障次数": actual,
                    "偏差率": deviation_rate(predicted, actual),
                    "分布": dist,
                    "错误": err,
                }
            )
    return rows


async def evaluate_effective_offsets(
    effective_list: list[int],
    *,
    all_detail: list[dict],
    tune_summary_by_eff: dict[int, dict],
    phase: str,
) -> None:
    """对一批 D_eff 做调参窗评估；已评估过的跳过。"""
    for effective in effective_list:
        if effective in tune_summary_by_eff:
            continue
        delta = delta_from_effective(effective)
        set_exposure_delta(delta)
        print(f"[{phase}] {describe_exposure_calibration()}", flush=True)
        tune_rows = await run_protocol_for_delta(delta, TUNE_WINDOWS, role="tune")
        all_detail.extend(tune_rows)
        metrics = score_rows(tune_rows)
        # 以实际生效值为准（含下限钳制）
        used_effective = get_effective_despatch_offset_days(for_fit=True)
        tune_summary_by_eff[effective] = {
            "搜索阶段": PHASE_CN.get(phase, phase),
            "偏移增量δ天": delta,
            "业务基准偏移天": NEW_BUILD_DESPATCH_OFFSET_DAYS,
            "有效上线偏移天": used_effective,
            "请求有效偏移天": effective,
            "拟合截止": FIT_CUTOFF,
            "调参加权偏差WAPE": metrics["score_wape"],
            "调参平均绝对偏差率": metrics["mean_abs_bias"],
            "有效样本对数": metrics["n_pairs"],
            "调参实际合计": metrics["sum_actual"],
            "调参预测合计": metrics["sum_pred"],
        }
        print(
            f"  D_eff={used_effective} δ={delta} tune_wape={metrics['score_wape']} "
            f"mean_abs_bias={metrics['mean_abs_bias']}",
            flush=True,
        )


async def main() -> None:
    if CENSOR_SAMPLE_ENABLED:
        print(
            "警告: CENSOR_SAMPLE_ENABLED=True，暴露校准结果会与删失下采样混杂。"
            "请在 censor_sample_experiment.py 设为 False 后重跑。",
            flush=True,
        )

    coarse = build_effective_offset_schedule()
    print(
        f"协议=单截止回看 FIT_CUTOFF={FIT_CUTOFF} "
        f"调参年={[w[0] for w in TUNE_WINDOWS]} "
        f"验证年={[w[0] for w in VALIDATE_WINDOWS]} "
        f"D_eff粗搜={coarse} (再细化 ±{REFINE_RADIUS} step={REFINE_STEP})",
        flush=True,
    )

    all_detail: list[dict] = []
    tune_summary_by_eff: dict[int, dict] = {}

    await evaluate_effective_offsets(
        coarse,
        all_detail=all_detail,
        tune_summary_by_eff=tune_summary_by_eff,
        phase="coarse",
    )

    ranked = [
        r for r in tune_summary_by_eff.values() if r["调参加权偏差WAPE"] is not None
    ]
    if not ranked:
        clear_exposure_delta()
        raise SystemExit("调参窗无有效样本，无法选 D_eff")
    best_coarse = min(ranked, key=lambda r: r["调参加权偏差WAPE"])
    best_coarse_eff = int(best_coarse["请求有效偏移天"])

    refine = [
        e
        for e in refine_effective_offsets(best_coarse_eff)
        if e not in tune_summary_by_eff
    ]
    if refine:
        await evaluate_effective_offsets(
            refine,
            all_detail=all_detail,
            tune_summary_by_eff=tune_summary_by_eff,
            phase="refine",
        )

    ranked = [
        r for r in tune_summary_by_eff.values() if r["调参加权偏差WAPE"] is not None
    ]
    best = min(ranked, key=lambda r: r["调参加权偏差WAPE"])
    best_delta = int(best["偏移增量δ天"])
    best_effective = int(best["有效上线偏移天"])
    print(
        f"选中 D_eff*={best_effective} δ*={best_delta}（按历史回看 WAPE 最小）",
        flush=True,
    )

    validate_rows = await run_protocol_for_delta(
        best_delta, VALIDATE_WINDOWS, role="validate"
    )
    all_detail.extend(validate_rows)
    val_metrics = score_rows(validate_rows)

    baseline_delta = 0
    baseline_val = [
        r
        for r in all_detail
        if r["角色"] in {ROLE_CN["validate"], ROLE_CN["validate_baseline"]}
        and int(r["偏移增量δ天"]) == baseline_delta
    ]
    if not baseline_val:
        baseline_val = await run_protocol_for_delta(
            baseline_delta, VALIDATE_WINDOWS, role="validate_baseline"
        )
        all_detail.extend(baseline_val)
    baseline_metrics = score_rows(baseline_val)

    tune_summary_rows = sorted(
        tune_summary_by_eff.values(),
        key=lambda r: r["请求有效偏移天"],
    )
    for row in tune_summary_rows:
        is_best = row["请求有效偏移天"] == int(best["请求有效偏移天"])
        row["是否调参最优"] = "是" if is_best else "否"
        row["该偏移在验证年的WAPE"] = (
            val_metrics["score_wape"] if is_best else None
        )
        row["该偏移在验证年的平均绝对偏差率"] = (
            val_metrics["mean_abs_bias"] if is_best else None
        )

    better = ""
    if (
        val_metrics["score_wape"] is not None
        and baseline_metrics["score_wape"] is not None
    ):
        better = (
            "优于不校准"
            if val_metrics["score_wape"] < baseline_metrics["score_wape"]
            else "不优于不校准"
        )

    decision = pd.DataFrame(
        [
            {
                "实验协议": "暴露校准：单截止拟合+历史回看选有效上线偏移+验证年验收",
                "拟合截止日": FIT_CUTOFF,
                "搜索范围": (
                    f"有效上线偏移天[{EFFECTIVE_OFFSET_MIN},{EFFECTIVE_OFFSET_MAX}]，"
                    f"粗步长{COARSE_STEP}，细化±{REFINE_RADIUS}/步长{REFINE_STEP}"
                ),
                "最优偏移增量δ天": best_delta,
                "业务基准偏移天": NEW_BUILD_DESPATCH_OFFSET_DAYS,
                "最优有效上线偏移天": best_effective,
                "调参用历史年": "、".join(w[0] for w in TUNE_WINDOWS),
                "验证年": "、".join(w[0] for w in VALIDATE_WINDOWS),
                "调参加权偏差WAPE_越小越好": best["调参加权偏差WAPE"],
                "验证年WAPE_越小越好": val_metrics["score_wape"],
                "验证年平均绝对偏差率": val_metrics["mean_abs_bias"],
                "不校准δ0的验证年WAPE": baseline_metrics["score_wape"],
                "不校准δ0的验证年平均绝对偏差率": baseline_metrics["mean_abs_bias"],
                "验证相对不校准": better,
                "删失下采样是否开启": "是" if CENSOR_SAMPLE_ENABLED else "否",
                "阅读提示": (
                    "先看「验证相对不校准」；只有验证年WAPE更小才建议采用。"
                    "有效上线偏移天=发运日后延几天；WAPE=Σ|预测-实际|/Σ实际。"
                ),
            }
        ]
    )

    guide = pd.DataFrame(
        [
            {"项": "结论", "说明": "一页看懂选了哪个有效上线偏移、验证年有没有比不校准更好"},
            {"项": "调参汇总", "说明": "每个候选有效偏移在历史年上的合成分数"},
            {"项": "明细", "说明": "每个偏移×每个年的预测、实际、偏差率"},
            {"项": "有效上线偏移天", "说明": "上线日=发运日+该天数；越大上线越晚、暴露越短"},
            {"项": "偏移增量δ天", "说明": "相对业务基准的加减天数；有效偏移=基准+δ（且≥0）"},
            {"项": "调参回看", "说明": "用拟合截止日那条曲线回算历史年"},
            {"项": "验证", "说明": "用选出的偏移预测验证年；不参与选参"},
        ]
    )

    with pd.ExcelWriter(OUTPUT, engine="openpyxl") as writer:
        guide.to_excel(writer, sheet_name="阅读说明", index=False)
        decision.to_excel(writer, sheet_name="结论", index=False)
        pd.DataFrame(tune_summary_rows).to_excel(writer, sheet_name="调参汇总", index=False)
        detail_df = pd.DataFrame(all_detail)
        detail_df.to_excel(writer, sheet_name="明细", index=False)
        if "偏差率" in detail_df.columns:
            sheet = writer.sheets["明细"]
            col = detail_df.columns.get_loc("偏差率") + 1
            letter = get_column_letter(col)
            for row_idx in range(2, len(detail_df) + 2):
                sheet[f"{letter}{row_idx}"].number_format = "0.00%"
    clear_exposure_delta()
    print(f"完成 {OUTPUT}", flush=True)
    print(
        f"D_eff*={best_effective} δ*={best_delta} validate_wape={val_metrics['score_wape']} "
        f"baseline0_wape={baseline_metrics['score_wape']}",
        flush=True,
    )


if __name__ == "__main__":
    asyncio.run(main())
