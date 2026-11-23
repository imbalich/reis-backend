#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
YGZN2Q271 风险缩放 α 网格：单截止拟合 + 历史年回看调参 + 验证年评估。

协议（按部件独立）：
  - 每个部件单独拟合一条曲线
  - 每个部件在历史窗上分别按 WAPE / 近年加权 Poisson NLL 选 α*_p（互不共用）
  - 两个准则各自验证，并与该部件 α=1 对照

加速要点：
  - 每个件号只拟合一次
  - 每个(件号,窗口)只缓存一次原始 CDF
  - 扫 α 只做数值 F_cal=1-(1-F)^α

跑法：
  python -m backend.app.forecast.script.imba.forecast_ygzn2q271_cal_risk_grid

额外输出：
  WAPE / 近年加权PoissonNLL 两套上线规则并行：各自在调参窗选 α*，再经采用门槛，
  不过则回退 α=1；再在 {α=1, WAPE上线, NLL上线} 中按调参窗指标自动择优
  （AUTO_PICK_METRIC，默认 poisson_nll），全型号统一、不按型号手选方法。

近年加权 NLL：
  L(α)=Σ_y w_y · (ŷ_y - y_y ln ŷ_y)，w_y = NLL_YEAR_DECAY^(y_ref - y)
  y_ref=调参窗最近年；NLL_YEAR_DECAY=1 退回等权。

上线门槛 b（超界夹紧）：
  α* 超出 [ALPHA_SAFE_MIN, ALPHA_SAFE_MAX] 时夹紧到边界得 α_clip，
  再对 α_clip 复核门槛 a（明显优于 α=1）；通过则上线 α_clip，否则回退 1。
"""
from __future__ import annotations

import asyncio
import math
import sys
import traceback
from dataclasses import dataclass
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
from backend.app.fit_aaron.service.calibration_risk_experiment import (
    clear_risk_alpha,
    quantity_from_raw_cdfs,
    set_risk_alpha,
)
from backend.app.fit_aaron.service.censor_sample_experiment import CENSOR_SAMPLE_ENABLED
from backend.app.forecast.schema.forecast_param import PartFitCurvesParam, PartForecastParam
from backend.app.forecast.service.part_forecast_service import part_forecast_service
from backend.common.product_config import apply_product_config_code_filter
from backend.database.db import async_db_session

# MODEL = "YGZN2Q271"
# CONFIG = "PS00"
# PARTS = [
#     "CNR0000615870",
#     "CNR0000622160",
#     "CNR0000622161",
#     "CNR0000637935",
#     "CNR0000637936",
#     "M000000673039",
#     "M000000717648",
#     "M000002469279",
#     "Z500000183465",
#     "Z500000189932",
#     "CNR0000021938",
#     "CNR0000615857",
#     "CNR0000028904",
#     "CNR0000231133",
#     "CNR0000231158",
# ]

# MODEL = "YGZN2Q239B"
# CONFIG = "PS00"
# PARTS = [
#     "Z500000099643",
#     "Z500000099642",
#     "CNR0000176158",
#     "Z500000099641",
#     "CNR0000231122",
#     "CNR0000231133",
#     "CNR0000028904",
#     "CNR0000029098",
#     "M000002155975",
#     "CNR0000231156",
#     "CNR0000026134",
#     "CNR0000231155",
# ]

# MODEL = "YJ90A1"
# CONFIG = "PS00"
# PARTS = [
#     "CNR0000212865",
#     "Z500000047984",
#     "Z500000061881",
#     "Z500000061779",
#     "Z500000061879",
#     "Z500000061964",
#     "Z500000030831",
#     "Z500000061962",
#     "Z500000047943",
#     "Z500000061963",
#     "M000000147101",
#     "CNR0000435027",
#     "CNR0000019291",
#     "Z500000061836",
# ]

MODEL = "YJ268A"
CONFIG = "PS00"
PARTS = [
    "Z500000055991",
    "Z500000079912",
    "Z500000079723",
    "M000002442733",
    "Z500000079730",
    "Z500000082901",
    "CNR0000462072",
    "Z500000079729",
    "Z500000079731",
]

FIT_CUTOFF = "2025-01-01"

TUNE_WINDOWS = [
    ("2024", "2024-01-01", "2025-01-01"),
    ("2023", "2023-01-01", "2024-01-01"),
    ("2022", "2022-01-01", "2023-01-01"),
    ("2021", "2021-01-01", "2022-01-01"),
    ("2020", "2020-01-01", "2021-01-01"),
    ("2019", "2019-01-01", "2020-01-01"),
]

VALIDATE_WINDOWS = [
    ("2025", "2025-01-01", "2026-01-01"),
]

ALPHA_MIN = 0.5
ALPHA_MAX = 5.0
COARSE_STEP = 0.5
REFINE_RADIUS = 0.5
REFINE_STEP = 0.1

# 调参目标：同一套 α 扫描上同时算 WAPE 与 近年加权 Poisson NLL，分别选 α* 对照
CRITERIA = ("wape", "poisson_nll")
CRITERION_CN = {
    "wape": "WAPE",
    "poisson_nll": "加权PoissonNLL",
}

# ---------------------------------------------------------------------------
# 上线采用门槛（不过则 α=1）。不看验证年实际，只用调参窗。
# ---------------------------------------------------------------------------
ALPHA_SAFE_MIN = 0.3
ALPHA_SAFE_MAX = 2.0
# 「明显优于 α=1」：按准则分开。NLL 数值大，5% 过严，ACU/PCU/TCU 会被误杀。
TUNE_IMPROVE_REL_WAPE = 0.05
TUNE_IMPROVE_REL_NLL = 0.02
# c) 最近一个调参年门槛：默认关闭，需要时改为 True
ENABLE_RECENT_YEAR_GATE = False
# 最近调参年标签（取 TUNE_WINDOWS 中年份最大者，当前为 2024）
RECENT_TUNE_LABEL = max(w[0] for w in TUNE_WINDOWS)
# 最近年：α* 相对 α=1 允许变差的相对上限（仅 ENABLE_RECENT_YEAR_GATE=True 时生效）
RECENT_YEAR_WORSE_TOL = 0.05
# b) 超界时：夹紧到安全带边界，再对夹紧后的 α 复核门槛 a；不过仍回退 α=1
ENABLE_ALPHA_CLIP_TO_SAFE = True

# 近年加权 Poisson NLL：w_y = decay^(y_ref - y)；decay=1.0 退回等权
# 例 decay=0.5 且调参 2022/2023/2024 → 权重 0.25 / 0.5 / 1.0
NLL_YEAR_DECAY = 0.5

# 全型号统一：在 {α=1, WAPE上线α, NLL上线α} 中自动择优（只看调参窗，不看验证年）
# "wape" → 调参 WAPE 最小；"poisson_nll" → 调参加权 NLL 最小
AUTO_PICK_METRIC = "poisson_nll"

OUTPUT = Path(__file__).resolve().parent / (
    "YJ268A_PS00_风险缩放α网格_近年加权NLL_decay0.5_夹紧复核_回6年_2025-01-01.xlsx"
)

# 上线规则对照预测表（结构对齐 forecast_ygzn2q271）
# 拟合截止=2025-01-01，只报截止后的验证/部署窗
REPORT_WINDOWS = [
    ("2025", "2025-01-01", "2026-01-01"),
]
OUTPUT_FORECAST = Path(__file__).resolve().parent / (
    "YJ268A_PS00_2025窗口预测_近年加权NLL_decay0.5_夹紧复核_回6年_FIT2025-01-01.xlsx"
)

ROLE_CN = {
    "tune": "调参回看",
    "validate": "验证",
    "validate_baseline": "验证基线α=1",
}
PHASE_CN = {"coarse": "粗搜", "refine": "细化"}


@dataclass
class WindowCache:
    """一个(件号,窗口)的可复用预测底数：原始 CDF + BOM + 实际。"""

    part: str
    label: str
    start: str
    end: str
    distribution_name: str
    bom_quantity: float
    start_cdf: np.ndarray
    end_cdf: np.ndarray
    actual: int
    error: str = ""


def _frange(start: float, stop: float, step: float) -> list[float]:
    vals: list[float] = []
    x = start
    while x <= stop + 1e-9:
        vals.append(round(x, 6))
        x += step
    if vals and abs(vals[-1] - stop) > 1e-6 and vals[-1] < stop:
        vals.append(round(stop, 6))
    return vals


def build_coarse_alphas() -> list[float]:
    alphas = _frange(ALPHA_MIN, ALPHA_MAX, COARSE_STEP)
    if 1.0 not in alphas:
        alphas.append(1.0)
        alphas = sorted(set(alphas))
    return alphas


def refine_alphas(best: float) -> list[float]:
    lo = max(ALPHA_MIN, best - REFINE_RADIUS)
    hi = min(ALPHA_MAX, best + REFINE_RADIUS)
    return _frange(lo, hi, REFINE_STEP)


def deviation_rate(predicted, actual) -> float | None:
    if predicted is None or actual in (None, 0) or pd.isna(predicted):
        return None
    return (float(predicted) - float(actual)) / float(actual)


def poisson_nll_term(predicted: float, actual: float) -> float:
    """单窗 Poisson 负对数似然（不含 log(y!)，与 α 无关）。"""
    yhat = max(float(predicted), 1e-6)
    y = float(actual)
    return yhat - y * math.log(yhat)


def _window_year(label: object) -> int | None:
    try:
        return int(str(label)[:4])
    except (TypeError, ValueError):
        return None


def nll_year_weight(window_label: object, *, ref_year: int | None = None) -> float:
    """
    近年权重：w = NLL_YEAR_DECAY^(ref_year - year)。
    decay≥1 时恒为 1；缺少年份标签时按 1。
    """
    decay = float(NLL_YEAR_DECAY)
    if decay >= 1.0 - 1e-12:
        return 1.0
    year = _window_year(window_label)
    if year is None:
        return 1.0
    if ref_year is None:
        ref_year = _window_year(RECENT_TUNE_LABEL) or year
    age = max(0, int(ref_year) - int(year))
    return float(decay) ** age


def nll_weight_schedule_text() -> str:
    """阅读说明用：列出调参年权重。"""
    ref = _window_year(RECENT_TUNE_LABEL)
    parts: list[str] = []
    for label, _, _ in TUNE_WINDOWS:
        w = nll_year_weight(label, ref_year=ref)
        parts.append(f"{label}×{w:g}")
    return (
        f"decay={NLL_YEAR_DECAY:g}，y_ref={RECENT_TUNE_LABEL}；"
        + "、".join(parts)
    )


def _score_key(criterion: str) -> str:
    return "score_wape" if criterion == "wape" else "score_poisson_nll"


def _improve_rel_for(criterion: str) -> float:
    if criterion == "wape":
        return float(TUNE_IMPROVE_REL_WAPE)
    if criterion == "poisson_nll":
        return float(TUNE_IMPROVE_REL_NLL)
    raise ValueError(f"未知准则: {criterion}")


def _meaningfully_better(
    score_star: float | None,
    score_one: float | None,
    *,
    criterion: str,
) -> bool:
    """调参窗上 α* 是否明显优于 α=1（越小越好）；阈值按准则区分。"""
    if score_star is None or score_one is None:
        return False
    s_star = float(score_star)
    s_one = float(score_one)
    if s_star >= s_one:
        return False
    denom = max(abs(s_one), 1e-9)
    return (s_one - s_star) / denom >= _improve_rel_for(criterion)


def _not_clearly_worse(score_star: float | None, score_one: float | None) -> bool:
    """最近年：α* 相对 α=1 未明显变差。"""
    if score_star is None or score_one is None:
        return True  # 无法判断时不因 c) 拒绝
    s_star = float(score_star)
    s_one = float(score_one)
    if s_star <= s_one:
        return True
    denom = max(abs(s_one), 1e-9)
    return (s_star - s_one) / denom <= float(RECENT_YEAR_WORSE_TOL)


def _clip_alpha_to_safe(alpha: float) -> float:
    """把 α 夹紧到 [ALPHA_SAFE_MIN, ALPHA_SAFE_MAX]。"""
    return float(min(ALPHA_SAFE_MAX, max(ALPHA_SAFE_MIN, float(alpha))))


def _lookup_tune_row(alpha: float, tune_by_alpha: dict[float, dict]) -> dict:
    """按浮点近似匹配已扫过的 α 行。"""
    a = float(alpha)
    if a in tune_by_alpha:
        return tune_by_alpha[a]
    for key, row in tune_by_alpha.items():
        if abs(float(key) - a) < 1e-9:
            return row
    return {}


def _tune_metric_score(
    alpha: float,
    *,
    criterion: str,
    metric_col: str,
    tune_by_alpha: dict[float, dict],
    tune_caches: list[WindowCache],
) -> float | None:
    """取调参窗分数；若该 α 未扫过则现算并回写缓存。"""
    row = _lookup_tune_row(alpha, tune_by_alpha)
    score = row.get(metric_col) if row else None
    if score is not None:
        return score
    metrics = score_rows(rows_for_alpha(float(alpha), tune_caches, role="tune"))
    score = metrics[_score_key(criterion)]
    # 补一行，便于后续 Excel/门槛复用
    tune_by_alpha[float(alpha)] = {
        "风险倍率α": float(alpha),
        "调参加权偏差WAPE": metrics.get("score_wape"),
        "调参PoissonNLL": metrics.get("score_poisson_nll"),
        "调参PoissonNLL等权": metrics.get("score_poisson_nll_unweighted"),
        "调参NLL权重和": metrics.get("nll_weight_sum"),
        "搜索阶段": "夹紧补算",
    }
    return score


def apply_online_gate(
    *,
    criterion: str,
    alpha_star: float | None,
    tune_by_alpha: dict[float, dict],
    tune_caches: list[WindowCache],
) -> dict:
    """
    上线采用门槛（不看验证年实际）：
      1) 若 α* 已在安全带内 → 候选=α*
         若超界且 ENABLE_ALPHA_CLIP_TO_SAFE：候选=夹紧到边界的 α_clip
         若超界且关闭夹紧：直接失败回退 α=1
      2) a) 调参窗 Score(候选) 明显优于 Score(1)
      3) c) 可选：最近调参年 Score(候选) 不明显差于 Score(1)
    不过则回退 α=1。
    """
    name = CRITERION_CN[criterion]
    # NLL 列存的是近年加权分（与选 α* 一致）
    metric_col = "调参加权偏差WAPE" if criterion == "wape" else "调参PoissonNLL"
    reasons: list[str] = []

    if alpha_star is None or (isinstance(alpha_star, float) and pd.isna(alpha_star)):
        return {
            "上线风险倍率α": 1.0,
            "调参最优α": None,
            "是否采用α星": "否",
            "门槛说明": "无有效α*，回退α=1",
            "调参分α星": None,
            "调参分α1": None,
            "夹紧后α": None,
        }

    a_star = float(alpha_star)
    score_star = _tune_metric_score(
        a_star,
        criterion=criterion,
        metric_col=metric_col,
        tune_by_alpha=tune_by_alpha,
        tune_caches=tune_caches,
    )
    score_one = _tune_metric_score(
        1.0,
        criterion=criterion,
        metric_col=metric_col,
        tune_by_alpha=tune_by_alpha,
        tune_caches=tune_caches,
    )

    in_safe = ALPHA_SAFE_MIN - 1e-12 <= a_star <= ALPHA_SAFE_MAX + 1e-12
    clipped = False
    a_cand = a_star
    if in_safe:
        reasons.append(f"b通过:α*∈[{ALPHA_SAFE_MIN},{ALPHA_SAFE_MAX}]")
    elif ENABLE_ALPHA_CLIP_TO_SAFE:
        a_cand = _clip_alpha_to_safe(a_star)
        clipped = abs(a_cand - a_star) > 1e-12
        reasons.append(
            f"b超界夹紧:α*={a_star}∉[{ALPHA_SAFE_MIN},{ALPHA_SAFE_MAX}]"
            f"→候选α={a_cand}"
        )
    else:
        reasons.append(
            f"b失败:α*={a_star}不在[{ALPHA_SAFE_MIN},{ALPHA_SAFE_MAX}]"
            f"（夹紧关闭）"
        )
        return {
            "上线风险倍率α": 1.0,
            "调参最优α": a_star,
            "是否采用α星": "否",
            "门槛说明": "；".join(reasons),
            "调参分α星": score_star,
            "调参分α1": score_one,
            "夹紧后α": None,
        }

    score_cand = score_star
    if clipped:
        score_cand = _tune_metric_score(
            a_cand,
            criterion=criterion,
            metric_col=metric_col,
            tune_by_alpha=tune_by_alpha,
            tune_caches=tune_caches,
        )

    need_rel = _improve_rel_for(criterion)
    # 门槛 a：对「实际上线候选 α」复核（夹紧后用 α_clip，不再用超界 α*）
    ok_improve = _meaningfully_better(score_cand, score_one, criterion=criterion)
    score_label = "α夹紧" if clipped else "α*"
    if not ok_improve:
        reasons.append(
            f"a失败:调参{name}上{score_label}未明显优于α=1"
            f"({score_label}={score_cand}, α1={score_one}, 需相对改善≥{need_rel:.0%})"
        )
    else:
        reasons.append(
            f"a通过:调参{name}上{score_label}明显优于α=1(≥{need_rel:.0%})"
        )

    ok_recent = True
    # --- c) 最近调参年门槛：默认关闭；改为 ENABLE_RECENT_YEAR_GATE=True 启用 ---
    if ENABLE_RECENT_YEAR_GATE:
        recent_caches = [c for c in tune_caches if c.label == RECENT_TUNE_LABEL]
        if recent_caches:
            recent_cand = score_rows(rows_for_alpha(a_cand, recent_caches, role="tune"))
            recent_one = score_rows(rows_for_alpha(1.0, recent_caches, role="tune"))
            ok_recent = _not_clearly_worse(
                recent_cand[_score_key(criterion)],
                recent_one[_score_key(criterion)],
            )
            if not ok_recent:
                reasons.append(
                    f"c失败:最近年{RECENT_TUNE_LABEL}上{score_label}明显差于α=1"
                )
            else:
                reasons.append(f"c通过:最近年{RECENT_TUNE_LABEL}未明显变差")
        else:
            reasons.append(f"c跳过:无最近年{RECENT_TUNE_LABEL}缓存")
    else:
        reasons.append("c未启用(ENABLE_RECENT_YEAR_GATE=False)")

    # 若候选已是 1，视为采用基线
    if abs(a_cand - 1.0) < 1e-12:
        adopt = True
        reasons.append("候选α=1，等同基线")
        online_alpha = 1.0
        adopt_flag = "是(即为1)"
    else:
        adopt = bool(ok_improve and ok_recent)
        online_alpha = a_cand if adopt else 1.0
        if adopt and clipped:
            adopt_flag = "是(夹紧)"
        elif adopt:
            adopt_flag = "是"
        else:
            adopt_flag = "否"

    return {
        "上线风险倍率α": online_alpha,
        "调参最优α": a_star,
        "是否采用α星": adopt_flag,
        "门槛说明": "；".join(reasons),
        "调参分α星": score_star,
        "调参分α1": score_one,
        "夹紧后α": a_cand if clipped else None,
        "调参分候选α": score_cand,
    }


def auto_pick_deploy_alpha(
    *,
    alpha_wape_online: float,
    alpha_nll_online: float,
    tune_by_alpha: dict[float, dict],
    tune_caches: list[WindowCache],
) -> dict:
    """
    全型号/部件统一自动规则（不按型号手选方法）：
      1) 先各自过门槛得到 WAPE上线α、NLL上线α
      2) 候选集合 = {α=1, WAPE上线α, NLL上线α}（去重）
      3) 只在调参窗上比较，按 AUTO_PICK_METRIC 选最优
         - wape: 调参 WAPE 最小
         - poisson_nll: 调参 NLL 最小
      不看验证年实际。
    """
    metric = str(AUTO_PICK_METRIC).strip().lower()
    if metric not in {"wape", "poisson_nll"}:
        raise ValueError(f"AUTO_PICK_METRIC 无效: {AUTO_PICK_METRIC}")

    def _tune_scores(alpha: float) -> tuple[float | None, float | None]:
        a = float(alpha)
        row = tune_by_alpha.get(a)
        if row is not None:
            return row.get("调参加权偏差WAPE"), row.get("调参PoissonNLL")
        m = score_rows(rows_for_alpha(a, tune_caches, role="tune"))
        return m.get("score_wape"), m.get("score_poisson_nll")

    candidates: list[dict] = []

    def _add(alpha: float, source: str) -> None:
        a = float(alpha)
        for c in candidates:
            if abs(c["α"] - a) < 1e-9:
                return
        tw, tn = _tune_scores(a)
        candidates.append(
            {
                "α": a,
                "来源": source,
                "调参WAPE": tw,
                "调参NLL": tn,
            }
        )

    _add(1.0, "α=1")
    _add(float(alpha_wape_online), "WAPE上线")
    _add(float(alpha_nll_online), "NLL上线")

    if metric == "wape":
        usable = [c for c in candidates if c["调参WAPE"] is not None]
        if usable:
            best = min(usable, key=lambda c: float(c["调参WAPE"]))
            basis = "调参WAPE最小（候选=α1/WAPE上线/NLL上线）"
        else:
            usable = [c for c in candidates if c["调参NLL"] is not None]
            if not usable:
                return {
                    "自动上线α": 1.0,
                    "自动α来源": "α=1",
                    "自动择优依据": "无调参分数，默认α=1",
                    "自动调参WAPE": None,
                    "自动调参NLL": None,
                }
            best = min(usable, key=lambda c: float(c["调参NLL"]))
            basis = "调参WAPE不可用，改用调参NLL最小"
    else:
        usable = [c for c in candidates if c["调参NLL"] is not None]
        if usable:
            best = min(usable, key=lambda c: float(c["调参NLL"]))
            basis = "调参NLL最小（候选=α1/WAPE上线/NLL上线）"
        else:
            usable = [c for c in candidates if c["调参WAPE"] is not None]
            if not usable:
                return {
                    "自动上线α": 1.0,
                    "自动α来源": "α=1",
                    "自动择优依据": "无调参分数，默认α=1",
                    "自动调参WAPE": None,
                    "自动调参NLL": None,
                }
            best = min(usable, key=lambda c: float(c["调参WAPE"]))
            basis = "调参NLL不可用，改用调参WAPE最小"

    return {
        "自动上线α": best["α"],
        "自动α来源": best["来源"],
        "自动择优依据": basis,
        "自动调参WAPE": best["调参WAPE"],
        "自动调参NLL": best["调参NLL"],
    }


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
        rows = (await db.execute(stmt)).all()
        for material_code, location, _cnt in rows:
            code = (material_code or "").strip()
            if code and code in names and not names[code]:
                names[code] = str(location).strip()
    return names


def with_actual_and_baseline(
    summary: dict,
    actual: int,
    *,
    baseline_quantity: float | None,
    baseline_product_quantity: float | None,
) -> dict:
    """在预测次数右侧插入：基线α=1预测、实际、择优偏差率、基线偏差率。"""
    ordered: dict = {}
    for key, value in summary.items():
        ordered[key] = value
        if key == "预测次数":
            ordered["基线预测次数α=1"] = baseline_quantity
            ordered["实际故障次数"] = actual
            ordered["偏差率"] = deviation_rate(value, actual)
            ordered["基线偏差率α=1"] = deviation_rate(baseline_quantity, actual)
        if key == "乘BOM前次数":
            ordered["基线乘BOM前次数α=1"] = baseline_product_quantity
    return ordered


def result_to_summary(
    result,
    *,
    part: str,
    label: str,
    fit_cutoff: str,
    part_name: str,
    risk_alpha: float,
    alpha_source: str,
) -> dict:
    """只输出 BIC 最优那一条分布（本脚本不用 forecast1_multi，不会出全分布）。"""
    trace = result.trace
    return {
        "型号": result.model,
        "派生码": result.product_config_code,
        "物料编码": result.part,
        "部件名称": part_name,
        "窗口": label,
        "拟合截止": fit_cutoff,
        "窗口开始": str(result.input_date),
        "窗口结束": str(result.end_date),
        "风险倍率α": risk_alpha,
        "α选取来源": alpha_source,
        "预测次数": result.quantity,
        "参与台数": result.unit_count,
        "分布": trace.distribution,
        "BIC": trace.bic,
        # 本表仅 BIC 最优曲线，固定为「是」
        "BIC最优": "是",
        "alpha": trace.alpha,
        "beta": trace.beta,
        "gamma": trace.gamma,
        "alpha_1": trace.alpha_1,
        "beta_1": trace.beta_1,
        "alpha_2": trace.alpha_2,
        "beta_2": trace.beta_2,
        "proportion_1": trace.proportion_1,
        "ds": trace.ds,
        "mu": trace.mu,
        "sigma": trace.sigma,
        "lambda": trace.lambda_,
        "log_likelihood": trace.log_likelihood,
        "AICc": trace.aicc,
        "AD": trace.ad,
        "每天运行小时": trace.hours_per_day,
        "BOM用量": trace.bom_quantity,
        "乘BOM前次数": trace.product_quantity,
        "窗口前已上线": trace.in_service_count,
        "窗口内上线": trace.entered_during_window_count,
        "上线晚于结束": trace.skipped_count,
        "卡点": "；".join(trace.notes),
        "错误": "",
    }


def result_to_details(
    result,
    *,
    part: str,
    label: str,
    part_name: str,
    risk_alpha: float,
    alpha_source: str,
    baseline_by_product: dict[str, float] | None = None,
) -> list[dict]:
    baseline_by_product = baseline_by_product or {}
    return [
        {
            "物料编码": part,
            "部件名称": part_name,
            "窗口": label,
            "风险倍率α": risk_alpha,
            "α选取来源": alpha_source,
            "分布": result.trace.distribution,
            "BIC最优": "是",
            "产品编号": unit.product_number,
            "上线日": str(unit.online_date),
            "情况": unit.situation,
            "A点运行小时": unit.hours_at_start,
            "B点运行小时": unit.hours_at_end,
            "乘BOM前差值": unit.contribution,
            "基线乘BOM前差值α=1": baseline_by_product.get(unit.product_number),
        }
        for unit in result.units
    ]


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
    curves = await part_forecast_service.fit_curves(
        PartFitCurvesParam(
            model=MODEL,
            part=part,
            product_config_code=CONFIG,
            input_date=fit_cutoff,
        )
    )
    return part_forecast_service.select_curve(curves)


def score_rows(rows: list[dict]) -> dict:
    """
    同时返回 WAPE 与 Poisson NLL。

    - WAPE：仅用实际>0 的窗，Σ|ŷ-y|/Σy
    - Poisson NLL（选参用）：近年加权 Σ w_y(ŷ - y log ŷ)，
      w_y = NLL_YEAR_DECAY^(y_ref - y)，y_ref=本批窗中的最近年
    - 另返回等权 NLL 便于对照（score_poisson_nll_unweighted）
    """
    with_pred = [r for r in rows if r.get("预测次数") is not None]
    usable_wape = [
        r
        for r in with_pred
        if r.get("实际故障次数") not in (None, 0)
    ]

    sum_actual_all = sum(float(r.get("实际故障次数") or 0) for r in with_pred)
    sum_pred_all = sum(float(r["预测次数"]) for r in with_pred)

    if usable_wape:
        sum_actual = sum(float(r["实际故障次数"]) for r in usable_wape)
        sum_abs = sum(
            abs(float(r["预测次数"]) - float(r["实际故障次数"])) for r in usable_wape
        )
        abs_biases = [
            abs(deviation_rate(r["预测次数"], r["实际故障次数"]))
            for r in usable_wape
            if deviation_rate(r["预测次数"], r["实际故障次数"]) is not None
        ]
        score_wape = (sum_abs / sum_actual) if sum_actual else None
        mean_abs_bias = (sum(abs_biases) / len(abs_biases)) if abs_biases else None
        n_pairs_wape = len(usable_wape)
    else:
        score_wape = None
        mean_abs_bias = None
        n_pairs_wape = 0

    if with_pred:
        years = [y for y in (_window_year(r.get("窗口")) for r in with_pred) if y is not None]
        ref_year = max(years) if years else _window_year(RECENT_TUNE_LABEL)
        score_poisson_nll_unweighted = 0.0
        score_poisson_nll = 0.0
        weight_sum = 0.0
        for r in with_pred:
            term = poisson_nll_term(
                float(r["预测次数"]), float(r.get("实际故障次数") or 0)
            )
            w = nll_year_weight(r.get("窗口"), ref_year=ref_year)
            score_poisson_nll_unweighted += term
            score_poisson_nll += w * term
            weight_sum += w
        n_pairs_nll = len(with_pred)
    else:
        score_poisson_nll = None
        score_poisson_nll_unweighted = None
        weight_sum = 0.0
        n_pairs_nll = 0

    return {
        "score_wape": score_wape,
        "score_poisson_nll": score_poisson_nll,
        "score_poisson_nll_unweighted": score_poisson_nll_unweighted,
        "nll_weight_sum": weight_sum,
        "mean_abs_bias": mean_abs_bias,
        "n_pairs": n_pairs_wape,
        "n_pairs_nll": n_pairs_nll,
        "sum_actual": sum_actual_all,
        "sum_pred": sum_pred_all,
    }


def _metric_value(metrics: dict, criterion: str) -> float | None:
    if criterion == "wape":
        return metrics.get("score_wape")
    if criterion == "poisson_nll":
        return metrics.get("score_poisson_nll")
    raise ValueError(f"未知选参准则: {criterion}")


def _compare_to_baseline(score: float | None, baseline: float | None) -> str:
    if score is None or baseline is None:
        return "无法比较"
    if score < baseline:
        return "优于不校准"
    return "不优于不校准"


async def build_window_caches(
    parts: list[str],
    windows: list[tuple[str, str, str]],
    curves_by_part: dict,
) -> list[WindowCache]:
    """每个(件号,窗口)只算一次原始 CDF；上线日/小时按型号只查一次。"""
    print("预计算：上线日与每天运行小时（型号级，只查一次）", flush=True)
    hours_per_day = await part_forecast_service._hours_per_day(MODEL, CONFIG)
    online_by_product = await part_forecast_service._product_online_dates1(MODEL, CONFIG)

    caches: list[WindowCache] = []
    for part in parts:
        curve = curves_by_part.get(part)
        if curve is None:
            for label, start, end in windows:
                actual = await count_window_failures(part, start, end)
                caches.append(
                    WindowCache(
                        part=part,
                        label=label,
                        start=start,
                        end=end,
                        distribution_name="",
                        bom_quantity=0.0,
                        start_cdf=np.array([]),
                        end_cdf=np.array([]),
                        actual=actual,
                        error="拟合失败",
                    )
                )
            continue

        print(f"预计算：分布/BOM {part}", flush=True)
        try:
            distribution = await part_forecast_service._distribution_from_curve(curve)
            bom_quantity = float(
                await part_forecast_service._bom_quantity(MODEL, CONFIG, part)
            )
        except Exception as exc:  # noqa: BLE001
            err = str(getattr(exc, "msg", exc))
            traceback.print_exc()
            for label, start, end in windows:
                actual = await count_window_failures(part, start, end)
                caches.append(
                    WindowCache(
                        part=part,
                        label=label,
                        start=start,
                        end=end,
                        distribution_name="",
                        bom_quantity=0.0,
                        start_cdf=np.array([]),
                        end_cdf=np.array([]),
                        actual=actual,
                        error=err,
                    )
                )
            continue

        for label, start, end in windows:
            print(f"预计算：原始CDF {part} {label} {start}->{end}", flush=True)
            try:
                point_a = dateutils.validate_and_parse_date(start)
                point_b = dateutils.validate_and_parse_date(end)
                _units, start_hours, end_hours = part_forecast_service._classify_units1(
                    online_by_product, point_a, point_b, hours_per_day
                )
                if not start_hours:
                    start_cdf = np.array([], dtype=float)
                    end_cdf = np.array([], dtype=float)
                else:
                    start_cdf = np.atleast_1d(
                        distribution.CDF(
                            xvals=np.array(start_hours, dtype=float), show_plot=False
                        )
                    ).astype(float)
                    end_cdf = np.atleast_1d(
                        distribution.CDF(
                            xvals=np.array(end_hours, dtype=float), show_plot=False
                        )
                    ).astype(float)
                actual = await count_window_failures(part, start, end)
                caches.append(
                    WindowCache(
                        part=part,
                        label=label,
                        start=start,
                        end=end,
                        distribution_name=curve.distribution,
                        bom_quantity=bom_quantity,
                        start_cdf=start_cdf,
                        end_cdf=end_cdf,
                        actual=actual,
                        error="",
                    )
                )
            except Exception as exc:  # noqa: BLE001
                err = str(getattr(exc, "msg", exc))
                traceback.print_exc()
                actual = await count_window_failures(part, start, end)
                caches.append(
                    WindowCache(
                        part=part,
                        label=label,
                        start=start,
                        end=end,
                        distribution_name=getattr(curve, "distribution", ""),
                        bom_quantity=bom_quantity,
                        start_cdf=np.array([]),
                        end_cdf=np.array([]),
                        actual=actual,
                        error=err,
                    )
                )
    return caches


def rows_for_alpha(
    alpha: float,
    caches: list[WindowCache],
    role: str,
) -> list[dict]:
    """纯数值扫 α：不再查库、不再拟合。"""
    rows: list[dict] = []
    for cache in caches:
        if cache.error or cache.start_cdf.size == 0:
            predicted = None
            err = cache.error or "无有效台份"
        else:
            predicted = quantity_from_raw_cdfs(
                cache.start_cdf,
                cache.end_cdf,
                alpha=alpha,
                bom_quantity=cache.bom_quantity,
            )
            err = ""
        rows.append(
            {
                "角色": ROLE_CN.get(role, role),
                "风险倍率α": alpha,
                "拟合截止": FIT_CUTOFF,
                "物料编码": cache.part,
                "窗口": cache.label,
                "窗口开始": cache.start,
                "窗口结束": cache.end,
                "预测次数": predicted,
                "实际故障次数": cache.actual,
                "偏差率": deviation_rate(predicted, cache.actual),
                "分布": cache.distribution_name,
                "错误": err,
            }
        )
    return rows


def _empty_decision(part: str, distribution_name: str) -> dict:
    return {
        "物料编码": part,
        "分布": distribution_name,
        "拟合截止日": FIT_CUTOFF,
        "调参用历史年": "、".join(w[0] for w in TUNE_WINDOWS),
        "验证年": "、".join(w[0] for w in VALIDATE_WINDOWS),
        "WAPE最优α": None,
        "WAPE上线α": 1.0,
        "WAPE是否采用α星": "否",
        "WAPE门槛说明": "无有效样本",
        "WAPE调参分_越小越好": None,
        "WAPE验证年WAPE": None,
        "WAPE验证年PoissonNLL": None,
        "WAPE验证相对不校准(按WAPE)": "无法选参",
        "PoissonNLL最优α": None,
        "PoissonNLL上线α": 1.0,
        "PoissonNLL是否采用α星": "否",
        "PoissonNLL门槛说明": "无有效样本",
        "PoissonNLL调参分_越小越好": None,
        "PoissonNLL验证年WAPE": None,
        "PoissonNLL验证年PoissonNLL": None,
        "PoissonNLL验证相对不校准(按NLL)": "无法选参",
        "两准则上线α是否一致": "无法比较",
        "自动上线α": 1.0,
        "自动α来源": "α=1",
        "自动择优依据": "无有效样本，默认α=1",
        "不校准α1验证年WAPE": None,
        "不校准α1验证年PoissonNLL": None,
        "说明": "该部件调参窗无有效样本",
    }


def optimize_alpha_for_part(
    part: str,
    tune_caches: list[WindowCache],
    validate_caches: list[WindowCache],
    distribution_name: str,
) -> tuple[dict, list[dict], list[dict], list[dict]]:
    """
    对单个部件独立选 α*（WAPE 与 近年加权 Poisson NLL 各选一次）。
    返回：(对照结论行, 分准则结论行列表, 调参汇总行, 明细行)
    """
    detail_rows: list[dict] = []
    tune_by_alpha: dict[float, dict] = {}
    detail_alphas_done: set[float] = set()

    print(
        f"\n==== 部件 {part} 独立选 α（WAPE vs 近年加权NLL decay={NLL_YEAR_DECAY:g}）==== "
        f"分布={distribution_name}",
        flush=True,
    )

    def _eval_alpha(alpha: float, phase: str) -> None:
        tune_rows = rows_for_alpha(alpha, tune_caches, role="tune")
        if alpha not in detail_alphas_done:
            detail_rows.extend(tune_rows)
            detail_alphas_done.add(alpha)
        metrics = score_rows(tune_rows)
        tune_by_alpha[alpha] = {
            "物料编码": part,
            "分布": distribution_name,
            "搜索阶段": PHASE_CN[phase],
            "风险倍率α": alpha,
            "拟合截止": FIT_CUTOFF,
            "调参加权偏差WAPE": metrics["score_wape"],
            # 选参/门槛用：近年加权 NLL
            "调参PoissonNLL": metrics["score_poisson_nll"],
            "调参PoissonNLL等权": metrics["score_poisson_nll_unweighted"],
            "调参NLL权重和": metrics["nll_weight_sum"],
            "调参平均绝对偏差率": metrics["mean_abs_bias"],
            "有效样本对数_WAPE": metrics["n_pairs"],
            "有效样本对数_NLL": metrics["n_pairs_nll"],
            "调参实际合计": metrics["sum_actual"],
            "调参预测合计": metrics["sum_pred"],
        }
        print(
            f"  [{PHASE_CN[phase]}] α={alpha} "
            f"WAPE={metrics['score_wape']} "
            f"加权NLL={metrics['score_poisson_nll']} "
            f"等权NLL={metrics['score_poisson_nll_unweighted']} "
            f"预测合计={metrics['sum_pred']} 实际合计={metrics['sum_actual']}",
            flush=True,
        )

    for alpha in build_coarse_alphas():
        _eval_alpha(alpha, "coarse")

    def _best_alpha(criterion: str, pool: dict[float, dict]) -> float | None:
        key = "调参加权偏差WAPE" if criterion == "wape" else "调参PoissonNLL"
        ranked = [r for r in pool.values() if r.get(key) is not None]
        if not ranked:
            return None
        return float(min(ranked, key=lambda r: r[key])["风险倍率α"])

    best_coarse = {
        c: _best_alpha(c, tune_by_alpha) for c in CRITERIA
    }
    if all(v is None for v in best_coarse.values()):
        empty = _empty_decision(part, distribution_name)
        return empty, [], list(tune_by_alpha.values()), detail_rows

    refine_set: set[float] = set()
    for c, a in best_coarse.items():
        if a is None:
            continue
        refine_set.update(refine_alphas(a))
        print(f"  粗搜最优[{CRITERION_CN[c]}]=α{a}，纳入细化", flush=True)

    for alpha in sorted(refine_set):
        if alpha in tune_by_alpha:
            # 已在粗搜算过，标记阶段仍保留 coarse；补充一行说明不必
            continue
        _eval_alpha(alpha, "refine")

    best_alpha = {c: _best_alpha(c, tune_by_alpha) for c in CRITERIA}
    for c, a in best_alpha.items():
        print(f"  选中 α*_[{part}|{CRITERION_CN[c]}]={a}", flush=True)

    baseline_rows = rows_for_alpha(1.0, validate_caches, role="validate_baseline")
    detail_rows.extend(baseline_rows)
    baseline_metrics = score_rows(baseline_rows)

    val_by_criterion: dict[str, dict] = {}
    for c, a in best_alpha.items():
        if a is None:
            val_by_criterion[c] = {
                "score_wape": None,
                "score_poisson_nll": None,
                "mean_abs_bias": None,
            }
            continue
        validate_rows = rows_for_alpha(a, validate_caches, role="validate")
        for row in validate_rows:
            row["选参准则"] = CRITERION_CN[c]
        detail_rows.extend(validate_rows)
        val_by_criterion[c] = score_rows(validate_rows)

    tune_summary_rows = sorted(tune_by_alpha.values(), key=lambda r: r["风险倍率α"])
    for row in tune_summary_rows:
        marks = []
        for c in CRITERIA:
            a = best_alpha.get(c)
            if a is not None and abs(row["风险倍率α"] - a) < 1e-9:
                marks.append(CRITERION_CN[c])
        row["是否调参最优"] = "、".join(marks) if marks else "否"
        row["WAPE最优"] = (
            "是"
            if best_alpha.get("wape") is not None
            and abs(row["风险倍率α"] - best_alpha["wape"]) < 1e-9
            else "否"
        )
        row["PoissonNLL最优"] = (
            "是"
            if best_alpha.get("poisson_nll") is not None
            and abs(row["风险倍率α"] - best_alpha["poisson_nll"]) < 1e-9
            else "否"
        )

    gate_by_c: dict[str, dict] = {}
    for c in CRITERIA:
        gate_by_c[c] = apply_online_gate(
            criterion=c,
            alpha_star=best_alpha.get(c),
            tune_by_alpha=tune_by_alpha,
            tune_caches=tune_caches,
        )
        g = gate_by_c[c]
        clip_txt = (
            f" 夹紧={g['夹紧后α']}" if g.get("夹紧后α") is not None else ""
        )
        print(
            f"  上线门槛[{CRITERION_CN[c]}]: α*={g['调参最优α']}{clip_txt} "
            f"→ 上线α={g['上线风险倍率α']} "
            f"采用={g['是否采用α星']}",
            flush=True,
        )

    # 对上线 α（可能已回退到 1）再记一版验证明细，便于对照
    for c in CRITERIA:
        online_a = float(gate_by_c[c]["上线风险倍率α"])
        star_a = best_alpha.get(c)
        if star_a is not None and abs(online_a - float(star_a)) < 1e-9:
            continue  # 已在 α* 验证行里
        online_rows = rows_for_alpha(online_a, validate_caches, role="validate")
        for row in online_rows:
            row["选参准则"] = f"{CRITERION_CN[c]}上线"
        detail_rows.extend(online_rows)

    criterion_rows: list[dict] = []
    for c in CRITERIA:
        a = best_alpha.get(c)
        val = val_by_criterion[c]
        gate = gate_by_c[c]
        if c == "wape":
            better = _compare_to_baseline(val.get("score_wape"), baseline_metrics.get("score_wape"))
        else:
            better = _compare_to_baseline(
                val.get("score_poisson_nll"), baseline_metrics.get("score_poisson_nll")
            )

        online_a = float(gate["上线风险倍率α"])
        online_val_rows = rows_for_alpha(online_a, validate_caches, role="validate")
        online_val = score_rows(online_val_rows)

        criterion_rows.append(
            {
                "物料编码": part,
                "分布": distribution_name,
                "选参准则": CRITERION_CN[c],
                "调参最优α": a,
                "上线风险倍率α": online_a,
                "是否采用α星": gate["是否采用α星"],
                "门槛说明": gate["门槛说明"],
                "调参分α星": gate["调参分α星"],
                "调参分α1": gate["调参分α1"],
                "验证年WAPE_α星": val.get("score_wape"),
                "验证年PoissonNLL_α星": val.get("score_poisson_nll"),
                "验证年WAPE_上线α": online_val.get("score_wape"),
                "验证年PoissonNLL_上线α": online_val.get("score_poisson_nll"),
                "验证年平均绝对偏差率_α星": val.get("mean_abs_bias"),
                "不校准α1验证年WAPE": baseline_metrics.get("score_wape"),
                "不校准α1验证年PoissonNLL": baseline_metrics.get("score_poisson_nll"),
                "α星验证相对不校准": better,
                "说明": "采用门槛仅看调参窗+安全区间；验证年仅复盘",
            }
        )

    a_w = best_alpha.get("wape")
    a_n = best_alpha.get("poisson_nll")
    online_w = float(gate_by_c["wape"]["上线风险倍率α"])
    online_n = float(gate_by_c["poisson_nll"]["上线风险倍率α"])
    if abs(online_w - online_n) < 1e-9:
        online_agree = "一致"
    else:
        online_agree = f"不一致(Δ={abs(online_w - online_n):.1f})"

    wape_row = next(r for r in criterion_rows if r["选参准则"] == CRITERION_CN["wape"])
    nll_row = next(
        r for r in criterion_rows if r["选参准则"] == CRITERION_CN["poisson_nll"]
    )

    auto = auto_pick_deploy_alpha(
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

    # 自动上线α 的验证复盘行（若与已有 α 不同）
    auto_a = float(auto["自动上线α"])
    need_auto_detail = True
    for existing in (1.0, online_w, online_n, a_w, a_n):
        if existing is None:
            continue
        if abs(auto_a - float(existing)) < 1e-9:
            need_auto_detail = False
            break
    if need_auto_detail:
        auto_rows = rows_for_alpha(auto_a, validate_caches, role="validate")
        for row in auto_rows:
            row["选参准则"] = "自动上线"
        detail_rows.extend(auto_rows)
    auto_val = score_rows(rows_for_alpha(auto_a, validate_caches, role="validate"))

    decision = {
        "物料编码": part,
        "分布": distribution_name,
        "拟合截止日": FIT_CUTOFF,
        "调参用历史年": "、".join(w[0] for w in TUNE_WINDOWS),
        "验证年": "、".join(w[0] for w in VALIDATE_WINDOWS),
        "WAPE最优α": a_w,
        "WAPE上线α": online_w,
        "WAPE是否采用α星": gate_by_c["wape"]["是否采用α星"],
        "WAPE门槛说明": gate_by_c["wape"]["门槛说明"],
        "WAPE调参分_越小越好": wape_row["调参分α星"],
        "WAPE验证年WAPE_上线α": wape_row["验证年WAPE_上线α"],
        "WAPE验证年PoissonNLL_上线α": wape_row["验证年PoissonNLL_上线α"],
        "WAPE验证相对不校准(α星)": wape_row["α星验证相对不校准"],
        "PoissonNLL最优α": a_n,
        "PoissonNLL上线α": online_n,
        "PoissonNLL是否采用α星": gate_by_c["poisson_nll"]["是否采用α星"],
        "PoissonNLL门槛说明": gate_by_c["poisson_nll"]["门槛说明"],
        "PoissonNLL调参分_越小越好": nll_row["调参分α星"],
        "PoissonNLL验证年WAPE_上线α": nll_row["验证年WAPE_上线α"],
        "PoissonNLL验证年PoissonNLL_上线α": nll_row["验证年PoissonNLL_上线α"],
        "PoissonNLL验证相对不校准(α星)": nll_row["α星验证相对不校准"],
        "两准则上线α是否一致": online_agree,
        "自动上线α": auto["自动上线α"],
        "自动α来源": auto["自动α来源"],
        "自动择优依据": auto["自动择优依据"],
        "自动调参WAPE": auto["自动调参WAPE"],
        "自动验证年WAPE": auto_val.get("score_wape"),
        "自动验证年PoissonNLL": auto_val.get("score_poisson_nll"),
        "不校准α1验证年WAPE": baseline_metrics.get("score_wape"),
        "不校准α1验证年PoissonNLL": baseline_metrics.get("score_poisson_nll"),
        "说明": (
            f"近年加权NLL({nll_weight_schedule_text()})；"
            f"上线门槛:WAPE改善≥{TUNE_IMPROVE_REL_WAPE:.0%}/"
            f"NLL改善≥{TUNE_IMPROVE_REL_NLL:.0%}；"
            f"安全带[{ALPHA_SAFE_MIN},{ALPHA_SAFE_MAX}]"
            f"{'超界夹紧后复核a' if ENABLE_ALPHA_CLIP_TO_SAFE else '超界直接回退1'}；"
            f"最近年门槛={'开' if ENABLE_RECENT_YEAR_GATE else '关'}；"
            f"自动择优=调参窗{AUTO_PICK_METRIC}"
        ),
    }
    return decision, criterion_rows, tune_summary_rows, detail_rows


async def main() -> None:
    if CENSOR_SAMPLE_ENABLED:
        print("警告: CENSOR_SAMPLE_ENABLED=True，请关闭后再跑风险缩放。", flush=True)
    if is_exposure_calibration_active():
        print("警告: 暴露校准仍开启，请保持 MODE=none，避免与风险缩放混杂。", flush=True)

    curves_by_part: dict = {}
    for part in PARTS:
        print(f"拟合 {part} @ {FIT_CUTOFF}", flush=True)
        try:
            curves_by_part[part] = await fit_best_curve(part, FIT_CUTOFF)
        except Exception as exc:  # noqa: BLE001
            print(f"  拟合失败: {getattr(exc, 'msg', exc)}", flush=True)
            traceback.print_exc()
            curves_by_part[part] = None

    all_windows = list(TUNE_WINDOWS) + list(VALIDATE_WINDOWS)
    uniq_windows: list[tuple[str, str, str]] = []
    seen = set()
    for w in all_windows:
        if w not in seen:
            uniq_windows.append(w)
            seen.add(w)

    print("开始预计算原始 CDF（每个件号×窗口一次）", flush=True)
    caches = await build_window_caches(PARTS, uniq_windows, curves_by_part)
    tune_keys = {(w[0], w[1], w[2]) for w in TUNE_WINDOWS}
    validate_keys = {(w[0], w[1], w[2]) for w in VALIDATE_WINDOWS}

    decision_rows: list[dict] = []
    criterion_rows: list[dict] = []
    all_tune_summary: list[dict] = []
    all_detail: list[dict] = []

    print(
        f"协议=按部件独立风险缩放(WAPE vs 近年加权NLL) FIT_CUTOFF={FIT_CUTOFF} "
        f"α粗搜=[{ALPHA_MIN},{ALPHA_MAX}] step={COARSE_STEP} "
        f"部件数={len(PARTS)}；{nll_weight_schedule_text()}",
        flush=True,
    )

    for part in PARTS:
        tune_caches = [
            c
            for c in caches
            if c.part == part and (c.label, c.start, c.end) in tune_keys
        ]
        validate_caches = [
            c
            for c in caches
            if c.part == part and (c.label, c.start, c.end) in validate_keys
        ]
        dist_name = ""
        if tune_caches:
            dist_name = tune_caches[0].distribution_name
        elif validate_caches:
            dist_name = validate_caches[0].distribution_name
        curve = curves_by_part.get(part)
        if curve is not None and not dist_name:
            dist_name = getattr(curve, "distribution", "") or ""

        decision, by_criterion, tune_summary, detail = optimize_alpha_for_part(
            part, tune_caches, validate_caches, dist_name
        )
        decision_rows.append(decision)
        criterion_rows.extend(by_criterion)
        all_tune_summary.extend(tune_summary)
        all_detail.extend(detail)

    def _adopted_star(flag: str | None) -> bool:
        # 采用了非 1 的上线α：「是」「是(夹紧)」计入；「是(即为1)」「否」不计入
        return str(flag or "") in {"是", "是(夹紧)"}

    n_adopt_wape = sum(
        1 for r in decision_rows if _adopted_star(r.get("WAPE是否采用α星"))
    )
    n_adopt_nll = sum(
        1 for r in decision_rows if _adopted_star(r.get("PoissonNLL是否采用α星"))
    )
    n_online_agree = sum(
        1 for r in decision_rows if r.get("两准则上线α是否一致") == "一致"
    )
    guide = pd.DataFrame(
        [
            {
                "项": "对照结论",
                "说明": (
                    "每部件一行：WAPE/加权NLL 各自的调参α*、上线α（门槛后）、门槛说明；"
                    "验证年仅复盘"
                ),
            },
            {
                "项": "分准则结论",
                "说明": "每部件×准则两行：调参α* vs 上线α、门槛明细、验证复盘",
            },
            {
                "项": "调参汇总",
                "说明": (
                    "每部件×候选α：调参WAPE、近年加权NLL（选参用）、等权NLL（对照）"
                ),
            },
            {
                "项": "明细",
                "说明": "每部件×α×年份预测/实际；含验证基线与各准则α*/上线α",
            },
            {
                "项": "近年加权NLL",
                "说明": (
                    f"选参/门槛用加权分：{nll_weight_schedule_text()}；"
                    "验证年分仍按同公式（单年时权重=1，与等权相同）"
                ),
            },
            {
                "项": "上线门槛",
                "说明": (
                    f"a)对上线候选α：WAPE改善≥{TUNE_IMPROVE_REL_WAPE:.0%}，"
                    f"加权NLL改善≥{TUNE_IMPROVE_REL_NLL:.0%}；"
                    f"b)安全带[{ALPHA_SAFE_MIN},{ALPHA_SAFE_MAX}]，"
                    f"超界="
                    f"{'夹紧到边界后再复核a' if ENABLE_ALPHA_CLIP_TO_SAFE else '直接回退α=1'}；"
                    f"c)最近年{RECENT_TUNE_LABEL}门槛="
                    f"{'开' if ENABLE_RECENT_YEAR_GATE else '关'}；不过则α=1"
                ),
            },
            {
                "项": "自动上线α",
                "说明": (
                    f"全型号统一：在{{α=1,WAPE上线,NLL上线}}中按调参窗"
                    f"{AUTO_PICK_METRIC}最小自动选一个；不看验证年、不按型号手选方法"
                ),
            },
            {
                "项": "传统预测表",
                "说明": (
                    f"另存 {OUTPUT_FORECAST.name}：BIC最优分布；"
                    "含自动上线预测 + 基线/WAPE/加权NLL 对照"
                ),
            },
            {
                "项": "本轮汇总",
                "说明": (
                    f"共{len(decision_rows)}个部件；"
                    f"WAPE采用α* {n_adopt_wape}个；"
                    f"NLL采用α* {n_adopt_nll}个；"
                    f"两准则上线α一致{n_online_agree}个；"
                    f"自动α≠1共"
                    f"{sum(1 for r in decision_rows if abs(float(r.get('自动上线α') or 1)-1)>1e-9)}个"
                ),
            },
        ]
    )

    with pd.ExcelWriter(OUTPUT, engine="openpyxl") as writer:
        guide.to_excel(writer, sheet_name="阅读说明", index=False)
        pd.DataFrame(decision_rows).to_excel(writer, sheet_name="对照结论", index=False)
        pd.DataFrame(criterion_rows).to_excel(writer, sheet_name="分准则结论", index=False)
        pd.DataFrame(all_tune_summary).to_excel(writer, sheet_name="调参汇总", index=False)
        detail_df = pd.DataFrame(all_detail)
        detail_df.to_excel(writer, sheet_name="明细", index=False)
        if "偏差率" in detail_df.columns:
            sheet = writer.sheets["明细"]
            col = detail_df.columns.get_loc("偏差率") + 1
            letter = get_column_letter(col)
            for row_idx in range(2, len(detail_df) + 2):
                sheet[f"{letter}{row_idx}"].number_format = "0.00%"

    print(f"\n完成对照表 {OUTPUT}", flush=True)
    for row in decision_rows:
        print(
            f"  {row['物料编码']}: "
            f"WAPE上线{row.get('WAPE上线α')} | NLL上线{row.get('PoissonNLL上线α')} | "
            f"自动α={row.get('自动上线α')}({row.get('自动α来源')})",
            flush=True,
        )

    # ---- 传统结构预测表：BIC最优 + 自动上线 + 基线/WAPE/NLL 对照 ----
    print(f"\n开始写传统预测表 {OUTPUT_FORECAST.name}", flush=True)
    print(
        "说明：每件 BIC 最优一条；主列=自动上线α；并对照基线/WAPE上线/NLL上线",
        flush=True,
    )
    part_names = await load_part_names(PARTS)
    decision_by_part = {r["物料编码"]: r for r in decision_rows}
    summaries: list[dict] = []
    details: list[dict] = []
    pick_rows: list[dict] = []

    async def _forecast_with_alpha(curve, part: str, start: str, end: str, alpha: float):
        if abs(float(alpha) - 1.0) < 1e-12:
            clear_risk_alpha()
        else:
            set_risk_alpha(float(alpha))
        return await part_forecast_service.forecast1(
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

    for part in PARTS:
        drow = decision_by_part.get(part, {})
        alpha_wape = float(drow.get("WAPE上线α") or 1.0)
        alpha_nll = float(drow.get("PoissonNLL上线α") or 1.0)
        alpha_auto = float(drow.get("自动上线α") or 1.0)
        auto_source = str(drow.get("自动α来源") or "α=1")
        pick_rows.append(
            {
                "物料编码": part,
                "部件名称": part_names.get(part, ""),
                "自动上线α": alpha_auto,
                "自动α来源": auto_source,
                "自动择优依据": drow.get("自动择优依据"),
                "WAPE最优α": drow.get("WAPE最优α"),
                "WAPE上线α": alpha_wape,
                "WAPE是否采用α星": drow.get("WAPE是否采用α星"),
                "WAPE门槛说明": drow.get("WAPE门槛说明"),
                "PoissonNLL最优α": drow.get("PoissonNLL最优α"),
                "PoissonNLL上线α": alpha_nll,
                "PoissonNLL是否采用α星": drow.get("PoissonNLL是否采用α星"),
                "PoissonNLL门槛说明": drow.get("PoissonNLL门槛说明"),
                "拟合截止": FIT_CUTOFF,
                "分布口径": "仅BIC最优",
            }
        )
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

                summary = result_to_summary(
                    pred_auto,
                    part=part,
                    label=label,
                    fit_cutoff=FIT_CUTOFF,
                    part_name=part_names.get(part, ""),
                    risk_alpha=alpha_auto,
                    alpha_source=auto_source,
                )
                summary["风险倍率α"] = alpha_auto
                summary["α选取来源"] = auto_source
                summary["预测次数"] = float(pred_auto.quantity)
                summary["自动上线α"] = alpha_auto
                summary["自动α来源"] = auto_source
                summary["自动预测次数"] = float(pred_auto.quantity)
                summary["WAPE上线α"] = alpha_wape
                summary["WAPE是否采用α星"] = drow.get("WAPE是否采用α星")
                summary["WAPE预测次数"] = float(pred_wape.quantity)
                summary["PoissonNLL上线α"] = alpha_nll
                summary["PoissonNLL是否采用α星"] = drow.get("PoissonNLL是否采用α星")
                summary["PoissonNLL预测次数"] = float(pred_nll.quantity)
                summary["基线预测次数α=1"] = float(baseline.quantity)
                summary["乘BOM前次数"] = float(pred_auto.trace.product_quantity)
                summary["WAPE乘BOM前次数"] = float(pred_wape.trace.product_quantity)
                summary["PoissonNLL乘BOM前次数"] = float(pred_nll.trace.product_quantity)

                baseline_by_product = {
                    u.product_number: (
                        float(u.contribution) if u.contribution is not None else None
                    )
                    for u in baseline.units
                }
                auto_by_product = {
                    u.product_number: (
                        float(u.contribution) if u.contribution is not None else None
                    )
                    for u in pred_auto.units
                }
                wape_by_product = {
                    u.product_number: (
                        float(u.contribution) if u.contribution is not None else None
                    )
                    for u in pred_wape.units
                }
                nll_by_product = {
                    u.product_number: (
                        float(u.contribution) if u.contribution is not None else None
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
                            "BIC最优": "是",
                            "自动上线α": alpha_auto,
                            "自动α来源": auto_source,
                            "产品编号": unit.product_number,
                            "上线日": str(unit.online_date),
                            "情况": unit.situation,
                            "A点运行小时": unit.hours_at_start,
                            "B点运行小时": unit.hours_at_end,
                            "自动乘BOM前差值": auto_by_product.get(unit.product_number),
                            "基线乘BOM前差值α=1": baseline_by_product.get(
                                unit.product_number
                            ),
                            "WAPE上线α": alpha_wape,
                            "WAPE乘BOM前差值": wape_by_product.get(unit.product_number),
                            "PoissonNLL上线α": alpha_nll,
                            "PoissonNLL乘BOM前差值": nll_by_product.get(
                                unit.product_number
                            ),
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                print(f"  失败 {part} {label}: {getattr(exc, 'msg', exc)}", flush=True)
                traceback.print_exc()
                summary = {
                    "型号": MODEL,
                    "派生码": CONFIG,
                    "物料编码": part,
                    "部件名称": part_names.get(part, ""),
                    "窗口": label,
                    "拟合截止": FIT_CUTOFF,
                    "窗口开始": start,
                    "窗口结束": end,
                    "风险倍率α": alpha_auto,
                    "α选取来源": auto_source,
                    "预测次数": None,
                    "自动上线α": alpha_auto,
                    "自动α来源": auto_source,
                    "自动预测次数": None,
                    "WAPE上线α": alpha_wape,
                    "WAPE是否采用α星": drow.get("WAPE是否采用α星"),
                    "WAPE预测次数": None,
                    "PoissonNLL上线α": alpha_nll,
                    "PoissonNLL是否采用α星": drow.get("PoissonNLL是否采用α星"),
                    "PoissonNLL预测次数": None,
                    "基线预测次数α=1": None,
                    "参与台数": None,
                    "分布": "",
                    "BIC": None,
                    "BIC最优": "是",
                    "错误": str(getattr(exc, "msg", exc)),
                }

            actual = await count_window_failures(part, start, end)
            summary["实际故障次数"] = actual
            summary["偏差率"] = deviation_rate(summary.get("预测次数"), actual)
            summary["自动偏差率"] = deviation_rate(summary.get("自动预测次数"), actual)
            summary["WAPE偏差率"] = deviation_rate(summary.get("WAPE预测次数"), actual)
            summary["PoissonNLL偏差率"] = deviation_rate(
                summary.get("PoissonNLL预测次数"), actual
            )
            summary["基线偏差率α=1"] = deviation_rate(
                summary.get("基线预测次数α=1"), actual
            )
            summaries.append(summary)

    clear_risk_alpha()
    summary_frame = pd.DataFrame(summaries)
    # 把关键对照列挪到靠前位置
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
        "PoissonNLL上线α",
        "PoissonNLL是否采用α星",
        "PoissonNLL预测次数",
        "PoissonNLL偏差率",
        "基线预测次数α=1",
        "基线偏差率α=1",
        "实际故障次数",
    ]
    cols = [c for c in preferred if c in summary_frame.columns] + [
        c for c in summary_frame.columns if c not in preferred
    ]
    summary_frame = summary_frame[cols]

    with pd.ExcelWriter(OUTPUT_FORECAST, engine="openpyxl") as writer:
        pd.DataFrame(pick_rows).to_excel(writer, sheet_name="α选用", index=False)
        summary_frame.to_excel(writer, sheet_name="汇总", index=False)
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

    print(f"完成传统预测表 {OUTPUT_FORECAST}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
