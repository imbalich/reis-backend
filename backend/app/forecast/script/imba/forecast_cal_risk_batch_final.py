#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量输出最终预测表（对照列齐全：自动 / WAPE上线 / 加权NLL上线 / α=1）。

相对 forecast_ygzn2q271_cal_risk_grid.py：
  - 不写风险缩放网格对照表（原 OUTPUT：对照结论/调参汇总/α×年明细）
  - 最终表仍含：α选用 + 汇总（自动/WAPE/加权NLL/基线）
  - 默认不写产品明细（可用 INCLUDE_UNIT_DETAILS=True 打开）

速度说明（重要）：
  若最终表要自动+WAPE+加权NLL+α=1，选参与 forecast1 次数和原脚本后半段基本一样，
  加速主要来自「不写网格大表 + 默认无台份明细」，通常只有小幅提升，不会成倍变快。
  大头仍是拟合 + CDF 预计算。

跑法：
  python -m backend.app.forecast.script.imba.forecast_cal_risk_batch_final
"""
from __future__ import annotations

import asyncio
import traceback
from pathlib import Path

import pandas as pd
from openpyxl.utils import get_column_letter

from backend.app.fit_aaron.service.calibration_exposure_experiment import (
    is_exposure_calibration_active,
)
from backend.app.fit_aaron.service.calibration_risk_experiment import (
    clear_risk_alpha,
    set_risk_alpha,
)
from backend.app.fit_aaron.service.censor_sample_experiment import CENSOR_SAMPLE_ENABLED
from backend.app.forecast.schema.forecast_param import PartForecastParam
from backend.app.forecast.service.part_forecast_service import part_forecast_service

# 复用网格脚本里的选参/门槛/缓存实现（通过改其模块级配置驱动）
import backend.app.forecast.script.imba.forecast_ygzn2q271_cal_risk_grid as grid

OUT_DIR = Path(__file__).resolve().parent

FIT_CUTOFF = "2025-01-01"
TUNE_WINDOWS = [
    ("2024", "2024-01-01", "2025-01-01"),
    ("2023", "2023-01-01", "2024-01-01"),
    ("2022", "2022-01-01", "2023-01-01"),
    ("2021", "2021-01-01", "2022-01-01"),
    ("2020", "2020-01-01", "2021-01-01"),
    ("2019", "2019-01-01", "2020-01-01"),
]
REPORT_WINDOWS = [
    ("2025", "2025-01-01", "2026-01-01"),
]

# 默认不开产品明细：汇总表已够复盘，台份级很慢
INCLUDE_UNIT_DETAILS = False

# 批量任务：按需增删
BATCH_JOBS: list[dict] = [
    {
        "model": "YGZN2Q271",
        "config": "PS00",
        "parts": [
            "CNR0000615870",
            "CNR0000622160",
            "CNR0000622161",
            "CNR0000637935",
            "CNR0000637936",
            "M000000673039",
            "M000000717648",
            "M000002469279",
            "Z500000183465",
            "Z500000189932",
            "CNR0000021938",
            "CNR0000615857",
            "CNR0000028904",
            "CNR0000231133",
            "CNR0000231158",
        ],
    },
    {
        "model": "YGZN2Q239B",
        "config": "PS00",
        "parts": [
            "Z500000099643",
            "Z500000099642",
            "CNR0000176158",
            "Z500000099641",
            "CNR0000231122",
            "CNR0000231133",
            "CNR0000028904",
            "CNR0000029098",
            "M000002155975",
            "CNR0000231156",
            "CNR0000026134",
            "CNR0000231155",
        ],
    },
    {
        "model": "YJ90A1",
        "config": "PS00",
        "parts": [
            "CNR0000212865",
            "Z500000047984",
            "Z500000061881",
            "Z500000061779",
            "Z500000061879",
            "Z500000061964",
            "Z500000030831",
            "Z500000061962",
            "Z500000047943",
            "Z500000061963",
            "M000000147101",
            "CNR0000435027",
            "CNR0000019291",
            "Z500000061836",
        ],
    },
    {
        "model": "YJ268A",
        "config": "PS00",
        "parts": [
            "Z500000055991",
            "Z500000079912",
            "Z500000079723",
            "M000002442733",
            "Z500000079730",
            "Z500000082901",
            "CNR0000462072",
            "Z500000079729",
            "Z500000079731",
        ],
    },
]


def _apply_job_config(job: dict) -> None:
    """把批量任务写进网格模块的全局配置。"""
    grid.MODEL = job["model"]
    grid.CONFIG = job["config"]
    grid.PARTS = list(job["parts"])
    grid.FIT_CUTOFF = FIT_CUTOFF
    grid.TUNE_WINDOWS = list(TUNE_WINDOWS)
    grid.VALIDATE_WINDOWS = list(REPORT_WINDOWS)
    grid.REPORT_WINDOWS = list(REPORT_WINDOWS)
    grid.RECENT_TUNE_LABEL = max(w[0] for w in grid.TUNE_WINDOWS)
    # 与原脚本一致：WAPE / 加权NLL 双准则 + 自动择优
    grid.CRITERIA = ("wape", "poisson_nll")
    grid.AUTO_PICK_METRIC = "poisson_nll"


def _output_path(model: str, config: str) -> Path:
    return OUT_DIR / (
        f"{model}_{config}_2025窗口预测_自动WAPE加权NLL基线对照"
        f"_decay{grid.NLL_YEAR_DECAY:g}_夹紧复核_回{len(TUNE_WINDOWS)}年"
        f"_FIT{FIT_CUTOFF}.xlsx"
    )


def _best_alpha(criterion: str, pool: dict[float, dict]) -> float | None:
    key = "调参加权偏差WAPE" if criterion == "wape" else "调参PoissonNLL"
    ranked = [r for r in pool.values() if r.get(key) is not None]
    if not ranked:
        return None
    return float(min(ranked, key=lambda r: r[key])["风险倍率α"])


def select_dual_online_alphas(
    part: str,
    tune_caches: list[grid.WindowCache],
    distribution_name: str,
) -> dict:
    """
    WAPE + 加权NLL 各选 α* → 夹紧复核门槛 → 自动择优。
    不堆积 α×年明细，不做验证年复盘（留给最终预测表）。
    """
    empty = {
        "物料编码": part,
        "分布": distribution_name,
        "WAPE最优α": None,
        "WAPE上线α": 1.0,
        "WAPE是否采用α星": "否",
        "WAPE门槛说明": "无有效调参样本，回退α=1",
        "PoissonNLL最优α": None,
        "PoissonNLL上线α": 1.0,
        "PoissonNLL是否采用α星": "否",
        "PoissonNLL门槛说明": "无有效调参样本，回退α=1",
        "PoissonNLL夹紧后α": None,
        "自动上线α": 1.0,
        "自动α来源": "α=1",
        "自动择优依据": "无有效样本，默认α=1",
    }
    if not tune_caches:
        return empty

    tune_by_alpha: dict[float, dict] = {}

    def _eval(alpha: float, phase: str) -> None:
        metrics = grid.score_rows(
            grid.rows_for_alpha(alpha, tune_caches, role="tune")
        )
        tune_by_alpha[alpha] = {
            "物料编码": part,
            "分布": distribution_name,
            "搜索阶段": grid.PHASE_CN[phase],
            "风险倍率α": alpha,
            "调参加权偏差WAPE": metrics["score_wape"],
            "调参PoissonNLL": metrics["score_poisson_nll"],
            "调参PoissonNLL等权": metrics["score_poisson_nll_unweighted"],
            "调参NLL权重和": metrics["nll_weight_sum"],
        }
        print(
            f"  [{grid.PHASE_CN[phase]}] α={alpha} "
            f"WAPE={metrics['score_wape']} 加权NLL={metrics['score_poisson_nll']}",
            flush=True,
        )

    for alpha in grid.build_coarse_alphas():
        _eval(alpha, "coarse")

    best_coarse = {c: _best_alpha(c, tune_by_alpha) for c in grid.CRITERIA}
    if all(v is None for v in best_coarse.values()):
        return empty

    refine_set: set[float] = set()
    for c, a in best_coarse.items():
        if a is None:
            continue
        refine_set.update(grid.refine_alphas(a))
        print(f"  粗搜最优[{grid.CRITERION_CN[c]}]=α{a}", flush=True)
    for alpha in sorted(refine_set):
        if alpha in tune_by_alpha:
            continue
        _eval(alpha, "refine")

    best_alpha = {c: _best_alpha(c, tune_by_alpha) for c in grid.CRITERIA}
    for c, a in best_alpha.items():
        print(f"  选中 α*[{grid.CRITERION_CN[c]}]={a}", flush=True)

    gate_by_c: dict[str, dict] = {}
    for c in grid.CRITERIA:
        gate_by_c[c] = grid.apply_online_gate(
            criterion=c,
            alpha_star=best_alpha.get(c),
            tune_by_alpha=tune_by_alpha,
            tune_caches=tune_caches,
        )
        g = gate_by_c[c]
        clip_txt = f" 夹紧={g['夹紧后α']}" if g.get("夹紧后α") is not None else ""
        print(
            f"  上线门槛[{grid.CRITERION_CN[c]}]: α*={g['调参最优α']}{clip_txt} "
            f"→ 上线α={g['上线风险倍率α']} 采用={g['是否采用α星']}",
            flush=True,
        )

    online_w = float(gate_by_c["wape"]["上线风险倍率α"])
    online_n = float(gate_by_c["poisson_nll"]["上线风险倍率α"])
    auto = grid.auto_pick_deploy_alpha(
        alpha_wape_online=online_w,
        alpha_nll_online=online_n,
        tune_by_alpha=tune_by_alpha,
        tune_caches=tune_caches,
    )
    print(
        f"  自动上线α={auto['自动上线α']} 来源={auto['自动α来源']} "
        f"({auto['自动择优依据']})",
        flush=True,
    )

    return {
        "物料编码": part,
        "分布": distribution_name,
        "WAPE最优α": best_alpha.get("wape"),
        "WAPE上线α": online_w,
        "WAPE是否采用α星": gate_by_c["wape"]["是否采用α星"],
        "WAPE门槛说明": gate_by_c["wape"]["门槛说明"],
        "PoissonNLL最优α": best_alpha.get("poisson_nll"),
        "PoissonNLL上线α": online_n,
        "PoissonNLL是否采用α星": gate_by_c["poisson_nll"]["是否采用α星"],
        "PoissonNLL门槛说明": gate_by_c["poisson_nll"]["门槛说明"],
        "PoissonNLL夹紧后α": gate_by_c["poisson_nll"].get("夹紧后α"),
        "自动上线α": float(auto["自动上线α"]),
        "自动α来源": auto["自动α来源"],
        "自动择优依据": auto["自动择优依据"],
    }


async def _forecast_with_alpha(curve, part: str, start: str, end: str, alpha: float):
    if abs(float(alpha) - 1.0) < 1e-12:
        clear_risk_alpha()
    else:
        set_risk_alpha(float(alpha))
    return await part_forecast_service.forecast1(
        PartForecastParam(
            model=grid.MODEL,
            part=part,
            product_config_code=grid.CONFIG,
            input_date=start,
            end_date=end,
            fit_date=FIT_CUTOFF,
        ),
        curve=curve,
    )


async def run_one_job(job: dict) -> Path:
    _apply_job_config(job)
    model = grid.MODEL
    config = grid.CONFIG
    parts = list(grid.PARTS)
    out_path = _output_path(model, config)

    print("\n" + "=" * 72, flush=True)
    print(
        f"批量任务 {model}/{config} 部件={len(parts)} "
        f"FIT={FIT_CUTOFF}；{grid.nll_weight_schedule_text()}",
        flush=True,
    )
    print(f"输出 → {out_path.name}", flush=True)
    print(
        "说明：最终表含自动/WAPE/加权NLL/α=1；不写网格对照大表"
        f"{'；含产品明细' if INCLUDE_UNIT_DETAILS else '；不含产品明细'}",
        flush=True,
    )

    curves_by_part: dict = {}
    for part in parts:
        print(f"拟合 {part} @ {FIT_CUTOFF}", flush=True)
        try:
            curves_by_part[part] = await grid.fit_best_curve(part, FIT_CUTOFF)
        except Exception as exc:  # noqa: BLE001
            print(f"  拟合失败: {getattr(exc, 'msg', exc)}", flush=True)
            traceback.print_exc()
            curves_by_part[part] = None

    uniq_windows: list[tuple[str, str, str]] = []
    seen: set = set()
    for w in list(TUNE_WINDOWS) + list(REPORT_WINDOWS):
        if w not in seen:
            uniq_windows.append(w)
            seen.add(w)

    print("预计算原始 CDF", flush=True)
    caches = await grid.build_window_caches(parts, uniq_windows, curves_by_part)
    tune_keys = {(w[0], w[1], w[2]) for w in TUNE_WINDOWS}

    pick_rows: list[dict] = []
    alpha_by_part: dict[str, dict] = {}
    for part in parts:
        tune_caches = [
            c
            for c in caches
            if c.part == part and (c.label, c.start, c.end) in tune_keys
        ]
        dist_name = ""
        if tune_caches:
            dist_name = tune_caches[0].distribution_name
        curve = curves_by_part.get(part)
        if curve is not None and not dist_name:
            dist_name = getattr(curve, "distribution", "") or ""

        print(
            f"\n==== 部件 {part} 选α（WAPE + 加权NLL + 自动）==== 分布={dist_name}",
            flush=True,
        )
        decision = select_dual_online_alphas(part, tune_caches, dist_name)
        alpha_by_part[part] = decision
        pick_rows.append(
            {
                "型号": model,
                "派生码": config,
                "物料编码": part,
                "分布": dist_name,
                "自动上线α": decision.get("自动上线α"),
                "自动α来源": decision.get("自动α来源"),
                "自动择优依据": decision.get("自动择优依据"),
                "WAPE最优α": decision.get("WAPE最优α"),
                "WAPE上线α": decision.get("WAPE上线α"),
                "WAPE是否采用α星": decision.get("WAPE是否采用α星"),
                "WAPE门槛说明": decision.get("WAPE门槛说明"),
                "PoissonNLL最优α": decision.get("PoissonNLL最优α"),
                "PoissonNLL夹紧后α": decision.get("PoissonNLL夹紧后α"),
                "PoissonNLL上线α": decision.get("PoissonNLL上线α"),
                "PoissonNLL是否采用α星": decision.get("PoissonNLL是否采用α星"),
                "PoissonNLL门槛说明": decision.get("PoissonNLL门槛说明"),
                "拟合截止": FIT_CUTOFF,
                "调参年": "、".join(w[0] for w in TUNE_WINDOWS),
                "NLL权重": grid.nll_weight_schedule_text(),
            }
        )

    print(f"\n写最终预测表 {out_path.name}", flush=True)
    part_names = await grid.load_part_names(parts)
    for row in pick_rows:
        row["部件名称"] = part_names.get(row["物料编码"], "")

    summaries: list[dict] = []
    details: list[dict] = []

    for part in parts:
        drow = alpha_by_part.get(part, {})
        alpha_wape = float(drow.get("WAPE上线α") or 1.0)
        alpha_nll = float(drow.get("PoissonNLL上线α") or 1.0)
        alpha_auto = float(drow.get("自动上线α") or 1.0)
        auto_source = str(drow.get("自动α来源") or "α=1")
        curve = curves_by_part.get(part)

        for label, start, end in REPORT_WINDOWS:
            print(
                f"  预测 {part} {label} 自动α={alpha_auto}({auto_source}) / "
                f"WAPE={alpha_wape} / NLL={alpha_nll} / 基线=1",
                flush=True,
            )
            try:
                if curve is None:
                    raise RuntimeError("拟合失败，无可用曲线")

                baseline = await _forecast_with_alpha(curve, part, start, end, 1.0)
                pred_wape = await _forecast_with_alpha(
                    curve, part, start, end, alpha_wape
                )
                pred_nll = await _forecast_with_alpha(
                    curve, part, start, end, alpha_nll
                )
                if abs(alpha_auto - 1.0) < 1e-12:
                    pred_auto = baseline
                elif abs(alpha_auto - alpha_wape) < 1e-12:
                    pred_auto = pred_wape
                elif abs(alpha_auto - alpha_nll) < 1e-12:
                    pred_auto = pred_nll
                else:
                    pred_auto = await _forecast_with_alpha(
                        curve, part, start, end, alpha_auto
                    )

                summary = grid.result_to_summary(
                    pred_auto,
                    part=part,
                    label=label,
                    fit_cutoff=FIT_CUTOFF,
                    part_name=part_names.get(part, ""),
                    risk_alpha=alpha_auto,
                    alpha_source=auto_source,
                )
                summary["自动上线α"] = alpha_auto
                summary["自动α来源"] = auto_source
                summary["自动预测次数"] = float(pred_auto.quantity)
                summary["预测次数"] = float(pred_auto.quantity)
                summary["WAPE上线α"] = alpha_wape
                summary["WAPE是否采用α星"] = drow.get("WAPE是否采用α星")
                summary["WAPE预测次数"] = float(pred_wape.quantity)
                summary["PoissonNLL上线α"] = alpha_nll
                summary["PoissonNLL是否采用α星"] = drow.get("PoissonNLL是否采用α星")
                summary["PoissonNLL最优α"] = drow.get("PoissonNLL最优α")
                summary["PoissonNLL夹紧后α"] = drow.get("PoissonNLL夹紧后α")
                summary["PoissonNLL预测次数"] = float(pred_nll.quantity)
                summary["基线预测次数α=1"] = float(baseline.quantity)

                if INCLUDE_UNIT_DETAILS:
                    baseline_by_product = {
                        u.product_number: (
                            float(u.contribution)
                            if u.contribution is not None
                            else None
                        )
                        for u in baseline.units
                    }
                    auto_by_product = {
                        u.product_number: (
                            float(u.contribution)
                            if u.contribution is not None
                            else None
                        )
                        for u in pred_auto.units
                    }
                    wape_by_product = {
                        u.product_number: (
                            float(u.contribution)
                            if u.contribution is not None
                            else None
                        )
                        for u in pred_wape.units
                    }
                    nll_by_product = {
                        u.product_number: (
                            float(u.contribution)
                            if u.contribution is not None
                            else None
                        )
                        for u in pred_nll.units
                    }
                    for unit in pred_auto.units:
                        details.append(
                            {
                                "物料编码": part,
                                "部件名称": part_names.get(part, ""),
                                "窗口": label,
                                "分布": pred_auto.trace.distribution,
                                "自动上线α": alpha_auto,
                                "自动α来源": auto_source,
                                "产品编号": unit.product_number,
                                "上线日": str(unit.online_date),
                                "情况": unit.situation,
                                "A点运行小时": unit.hours_at_start,
                                "B点运行小时": unit.hours_at_end,
                                "自动乘BOM前差值": auto_by_product.get(
                                    unit.product_number
                                ),
                                "基线乘BOM前差值α=1": baseline_by_product.get(
                                    unit.product_number
                                ),
                                "WAPE上线α": alpha_wape,
                                "WAPE乘BOM前差值": wape_by_product.get(
                                    unit.product_number
                                ),
                                "PoissonNLL上线α": alpha_nll,
                                "PoissonNLL乘BOM前差值": nll_by_product.get(
                                    unit.product_number
                                ),
                            }
                        )
            except Exception as exc:  # noqa: BLE001
                print(
                    f"  失败 {part} {label}: {getattr(exc, 'msg', exc)}",
                    flush=True,
                )
                traceback.print_exc()
                summary = {
                    "型号": model,
                    "派生码": config,
                    "物料编码": part,
                    "部件名称": part_names.get(part, ""),
                    "窗口": label,
                    "拟合截止": FIT_CUTOFF,
                    "窗口开始": start,
                    "窗口结束": end,
                    "风险倍率α": alpha_auto,
                    "α选取来源": auto_source,
                    "自动上线α": alpha_auto,
                    "自动α来源": auto_source,
                    "自动预测次数": None,
                    "预测次数": None,
                    "WAPE上线α": alpha_wape,
                    "WAPE是否采用α星": drow.get("WAPE是否采用α星"),
                    "WAPE预测次数": None,
                    "PoissonNLL上线α": alpha_nll,
                    "PoissonNLL是否采用α星": drow.get("PoissonNLL是否采用α星"),
                    "PoissonNLL最优α": drow.get("PoissonNLL最优α"),
                    "PoissonNLL夹紧后α": drow.get("PoissonNLL夹紧后α"),
                    "PoissonNLL预测次数": None,
                    "基线预测次数α=1": None,
                    "分布": "",
                    "BIC最优": "是",
                    "错误": str(getattr(exc, "msg", exc)),
                }

            actual = await grid.count_window_failures(part, start, end)
            summary["实际故障次数"] = actual
            summary["偏差率"] = grid.deviation_rate(summary.get("预测次数"), actual)
            summary["自动偏差率"] = grid.deviation_rate(
                summary.get("自动预测次数"), actual
            )
            summary["WAPE偏差率"] = grid.deviation_rate(
                summary.get("WAPE预测次数"), actual
            )
            summary["PoissonNLL偏差率"] = grid.deviation_rate(
                summary.get("PoissonNLL预测次数"), actual
            )
            summary["基线偏差率α=1"] = grid.deviation_rate(
                summary.get("基线预测次数α=1"), actual
            )
            summaries.append(summary)

    clear_risk_alpha()

    summary_frame = pd.DataFrame(summaries)
    preferred = [
        "型号",
        "派生码",
        "物料编码",
        "部件名称",
        "窗口",
        "拟合截止",
        "窗口开始",
        "窗口结束",
        "分布",
        "BIC",
        "BIC最优",
        "自动上线α",
        "自动α来源",
        "预测次数",
        "偏差率",
        "自动预测次数",
        "自动偏差率",
        "WAPE上线α",
        "WAPE是否采用α星",
        "WAPE预测次数",
        "WAPE偏差率",
        "PoissonNLL最优α",
        "PoissonNLL夹紧后α",
        "PoissonNLL上线α",
        "PoissonNLL是否采用α星",
        "PoissonNLL预测次数",
        "PoissonNLL偏差率",
        "基线预测次数α=1",
        "基线偏差率α=1",
        "实际故障次数",
    ]
    if len(summary_frame):
        cols = [c for c in preferred if c in summary_frame.columns] + [
            c for c in summary_frame.columns if c not in preferred
        ]
        summary_frame = summary_frame[cols]

    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
        pd.DataFrame(pick_rows).to_excel(writer, sheet_name="α选用", index=False)
        summary_frame.to_excel(writer, sheet_name="汇总", index=False)
        if INCLUDE_UNIT_DETAILS and details:
            pd.DataFrame(details).to_excel(writer, sheet_name="产品明细", index=False)
        if len(summary_frame):
            sheet = writer.sheets["汇总"]
            for col_name in (
                "偏差率",
                "自动偏差率",
                "WAPE偏差率",
                "PoissonNLL偏差率",
                "基线偏差率α=1",
            ):
                if col_name not in summary_frame.columns:
                    continue
                col = summary_frame.columns.get_loc(col_name) + 1
                letter = get_column_letter(col)
                for row_idx in range(2, len(summary_frame) + 2):
                    sheet[f"{letter}{row_idx}"].number_format = "0.00%"

    print(f"完成 {out_path}", flush=True)
    for row in pick_rows:
        print(
            f"  {row['物料编码']}: 自动{row.get('自动上线α')} | "
            f"WAPE{row.get('WAPE上线α')} | NLL{row.get('PoissonNLL上线α')}",
            flush=True,
        )
    return out_path


async def main() -> None:
    if CENSOR_SAMPLE_ENABLED:
        print("警告: CENSOR_SAMPLE_ENABLED=True，请关闭后再跑风险缩放。", flush=True)
    if is_exposure_calibration_active():
        print("警告: 暴露校准仍开启，请保持 MODE=none，避免与风险缩放混杂。", flush=True)

    if not BATCH_JOBS:
        print("BATCH_JOBS 为空，退出", flush=True)
        return

    outputs: list[Path] = []
    for job in BATCH_JOBS:
        try:
            outputs.append(await run_one_job(job))
        except Exception as exc:  # noqa: BLE001
            print(
                f"任务失败 {job.get('model')}/{job.get('config')}: "
                f"{getattr(exc, 'msg', exc)}",
                flush=True,
            )
            traceback.print_exc()

    print("\n==== 批量完成 ====", flush=True)
    for p in outputs:
        print(f"  {p}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
