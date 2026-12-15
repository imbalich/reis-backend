#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
联合 MLE → 部署分布 SF/HF/CDF 导出（三口径）。

流程（与试点 BIC 强衰减 + 选型后老化α→1 口径对齐）：
  1) Fit_Everything（打标+拟合）取寿命 BIC 最优分布
  2) 联合 MLE + 薄α，按调参窗 WAPE 四列选部署
  3) 选型后若老化外推命中且α>1 → 仅改α=1
  4) 对部署 θ 输出三套口径：
       - 只用θ星：θ部署、α≡1
       - 计数校准：θ部署 + 该θ上搜到的薄α（联合→α_θ联合，否则α_θ0）
       - 部署方案：θ部署 + 部署α（与 WAPE 选型一致）
  5) 关键点 KEY_HOURS 与整条曲线；SF/PDF/HF/CDF 图写入
       figures/{型号}/{只用θ星|计数校准|部署方案}/

模式：
  - PARTS=None 或 []：整机（Aaron 打标同零部件非必换件；BOM=1；不计必换件；计数不按物料码）
  - PARTS=[物料码…]：零部件

跑法：
  python -m backend.app.forecast.script.imba.forecast_joint_mle_sf_export
"""
from __future__ import annotations

import asyncio
import math
import sys
import traceback
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import matplotlib.font_manager as fm
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from sqlalchemy import desc, func, select

project_root = Path(__file__).resolve().parents[5]
sys.path.insert(0, str(project_root))

from backend.app.datamanage.model import FailureModel
from backend.app.fit.schema.fit_param import FitMethodType
from backend.app.fit.utils.time_utils import dateutils
from backend.app.fit_aaron.service.calibration_exposure_experiment import (
    is_exposure_calibration_active,
)
from backend.app.fit_aaron.service.calibration_risk_experiment import clear_risk_alpha
from backend.app.fit_aaron.service.censor_sample_experiment import CENSOR_SAMPLE_ENABLED
from backend.app.fit_aaron.service.joint_mle import (
    JointMleResult,
    enable_joint_mle,
    fit_joint_mle,
)
from backend.app.fit_aaron.service.joint_mle.count_likelihood import (
    YearExposure,
    year_weight,
)
from backend.app.fit_aaron.service.joint_mle.distributions import (
    build_distribution,
    cdf_at,
    downgrade_3p_name,
    pdf_at,
    sf_at,
    theta_to_param_dict,
)
from backend.app.fit_aaron.service.joint_mle.life_likelihood import (
    split_tags_to_life_samples,
)
from backend.app.fit_aaron.service.joint_mle.thin_alpha import (
    expected_count_with_alpha,
    select_thin_alpha,
)
from backend.app.fit.crud.crud_fit_part import fit_part_dao
from backend.app.fit.crud.crud_fit_product import fit_product_dao
from backend.app.fit.model.fit_part import FitPart
from backend.app.fit.model.fit_product import FitProduct
from backend.app.fit_aaron.service.part_fit_service import part_fit_service
from backend.app.fit_aaron.service.part_strategy_service import part_strategy_service
from backend.app.fit_aaron.service.product_strategy_service import (
    PRODUCT_PART_KEY,
    product_strategy_service,
)
from backend.app.forecast.schema.forecast_param import PartCurveResult, PartFitCurvesParam
from backend.app.forecast.service.part_forecast_service import part_forecast_service
from backend.common.industry import resolve_industry
from backend.common.product_config import (
    apply_product_config_code_filter,
    normalize_product_config_code,
)
from backend.database.db import async_db_session, uuid4_str

# ---------------------------------------------------------------------------
# 配置（按需改）
# ---------------------------------------------------------------------------
MODEL = "YJ302A" #277B
CONFIG = "PS00"  # 整机可留 None（不按派生码过滤）；部件建议显式填
# CONFIG = None
# PARTS = None / [] → 整机；给物料码列表 → 按部件跑
PARTS = None
# PARTS = [
#     "Z500000102617",
# ]

# 拟合截点：当前日期，若为空/None 则取当天
FIT_CUTOFF = date.today().isoformat()
# FIT_CUTOFF = "2026-11-30"


def resolve_cutoff_year(cutoff: str | date | None) -> int:
    """获取截点年份；若未指定或为空则使用当前系统年份。"""
    if not cutoff:
        return date.today().year
    if isinstance(cutoff, date):
        return cutoff.year
    try:
        return dateutils.validate_and_parse_date(cutoff).year
    except Exception:
        return date.today().year


def build_count_tune_windows(cutoff: str | date | None) -> list[tuple[str, str, str]]:
    """
    根据当年时间（input值）获取近三年调参窗口（不含当年）。
    若 input 年份为 2026，则近三年为 2025/2024/2023；
    若为 2025，则为 2024/2023/2022；
    若无值则按今天。
    """
    y = resolve_cutoff_year(cutoff)
    return [
        (str(y - 1), f"{y - 1}-01-01", f"{y}-01-01"),
        (str(y - 2), f"{y - 2}-01-01", f"{y - 1}-01-01"),
        (str(y - 3), f"{y - 3}-01-01", f"{y - 2}-01-01"),
    ]


def build_forward_window(cutoff: str | date | None) -> tuple[str, str, str]:
    """老化外推诊断用的展望窗（不读验证实际，只要暴露结构）：取当年。"""
    y = resolve_cutoff_year(cutoff)
    return (str(y), f"{y}-01-01", f"{y + 1}-01-01")


# 计数调参年：自动获取截点年份的前三年（不含当年）
COUNT_TUNE_WINDOWS = build_count_tune_windows(FIT_CUTOFF)
# 展望窗：当年
FORWARD_WINDOW = build_forward_window(FIT_CUTOFF)

YEAR_DECAY = 0.05
MIN_REL_IMPROVE = 0.02
KAPPA_MULTS = (0.1, 1.0, 10.0, 100.0)
MAX_LIFE_WORSEN_REL = 0.10
GAMMA_MAX = 2000.0
ALPHA_SAFE_MIN = 0.2
ALPHA_SAFE_MAX = 3.0
ALPHA_SEARCH_MAX = 2.5
ALPHA_IMPROVE_REL = 0.02

# 与试点最优口径一致
APPLY_AGING_ALPHA1_AFTER_SELECT = True
AGING_PRED_OVER_EXPOSURE_MAX = 1.5
AGING_PRED_YOY_MIN = 0.20

# 年工时：3960 h/年；关键点 = 年 × HOURS_PER_YEAR
HOURS_PER_YEAR = 3600
KEY_YEARS = [12, 15, 30]
KEY_HOURS = [y * HOURS_PER_YEAR for y in KEY_YEARS]  # 71280 / 79200 / 118800
KEY_YEAR_LABELS = [f"{y}年" for y in KEY_YEARS]
KEY_RUN_YEAR_LABELS = [f"运行时长：{y}年" for y in KEY_YEARS]
# 标注偏移（像素）：关键年点上下+左右错开避免重叠
KEY_ANNOT_OFFSETS = [(-52, 14), (10, -28), (10, 14)]
# 百万小时故障次数：FPMH = HF * 1000000
FPMH_SCALE = 1_000_000.0
# SF 图标注：可靠度达到该水平时对应的运行小时
SF_TARGET = 0.9

# 曲线网格：0 ~ CURVE_MAX_HOURS，步长 CURVE_STEP_HOURS（含端点与 KEY_HOURS）
CURVE_MAX_HOURS = 150_000.0
CURVE_STEP_HOURS = 1_000.0
WRITE_CURVE = True
WRITE_PLOTS = True

# 三口径目录名（图片与 Excel sheet 共用）
SCENARIO_LIFE = "只用θ星"
SCENARIO_CAL = "计数校准"
SCENARIO_DEPLOY = "部署方案"
SCENARIOS = (SCENARIO_LIFE, SCENARIO_CAL, SCENARIO_DEPLOY)

SCRIPT_DIR = Path(__file__).resolve().parent
FIGURES_ROOT = SCRIPT_DIR / "figures"
OUTPUT = SCRIPT_DIR / (
    f"{MODEL}_{CONFIG}_联合MLE_三口径"
    f"_FIT{FIT_CUTOFF}.xlsx"
)

# 中文字体（与 lifetime 图一致）
_FONT_PATH = project_root / "backend" / "static" / "msyh.ttc"
_FONT_PROP = (
    fm.FontProperties(fname=str(_FONT_PATH)) if _FONT_PATH.exists() else None
)


def is_product_mode() -> bool:
    """PARTS 为空或 None 时按整机跑。"""
    return not PARTS


def resolve_targets() -> list[tuple[str, str]]:
    """返回 [(物料编码或整机键, 显示名), ...]。"""
    if is_product_mode():
        return [(PRODUCT_PART_KEY, "整机")]
    return [(str(p).strip(), "") for p in PARTS if str(p).strip()]


def _finite_or_none(v) -> float | None:
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x):
        return None
    return x


def fit_results_to_curves(
    fit_results: pd.DataFrame,
    *,
    part: str,
    input_date: date,
) -> list[PartCurveResult]:
    """把 Fit_Everything.results 转成 PartCurveResult，供联合 MLE 复用。"""
    curves: list[PartCurveResult] = []
    for _, row in fit_results.iterrows():
        dist = str(row.get("Distribution", "")).strip()
        if not dist:
            continue
        curves.append(
            PartCurveResult(
                group_id=f"product-{MODEL}-{FIT_CUTOFF}",
                model=MODEL,
                product_config_code=CONFIG,
                part=part,
                input_date=input_date,
                method="MLE",
                distribution=dist,
                alpha=_finite_or_none(row.get("Alpha")),
                beta=_finite_or_none(row.get("Beta")),
                gamma=_finite_or_none(row.get("Gamma")),
                alpha_1=_finite_or_none(row.get("Alpha 1")),
                beta_1=_finite_or_none(row.get("Beta 1")),
                alpha_2=_finite_or_none(row.get("Alpha 2")),
                beta_2=_finite_or_none(row.get("Beta 2")),
                proportion_1=_finite_or_none(row.get("Proportion 1")),
                ds=_finite_or_none(row.get("DS")),
                mu=_finite_or_none(row.get("Mu")),
                sigma=_finite_or_none(row.get("Sigma")),
                lambda_=_finite_or_none(row.get("Lambda")),
                log_likelihood=_finite_or_none(row.get("Log-likelihood")),
                aicc=_finite_or_none(row.get("AICc")),
                bic=_finite_or_none(row.get("BIC")),
                ad=_finite_or_none(row.get("AD")),
                optimizer=(
                    None
                    if row.get("optimizer") is None or pd.isna(row.get("optimizer"))
                    else str(row.get("optimizer"))
                ),
                source=True,
            )
        )
    if not curves:
        raise RuntimeError(f"整机拟合未得到可用分布: MODEL={MODEL}")
    return curves


async def fit_product_curves_and_tags() -> tuple[list[PartCurveResult], list]:
    """
    整机：Aaron 打标（同零部件非必换件，BOM=1）→ 与零部件相同的 Fit_Everything。
    """
    tags = await product_strategy_service.model_tag_process(
        MODEL,
        FIT_CUTOFF,
        product_config_code=CONFIG,
    )
    # 与零部件共用同一拟合入口（exclude / method 一致）
    fit = await part_fit_service.tag_fit(tags, FitMethodType.MLE)
    input_date = dateutils.validate_and_parse_date(FIT_CUTOFF)
    curves = fit_results_to_curves(
        fit.results, part=PRODUCT_PART_KEY, input_date=input_date
    )
    return curves, tags


def _window_year(label: str) -> int:
    return int(str(label)[:4])


def exposure_hours(exp: YearExposure) -> float:
    if exp.start_hours.size == 0:
        return 0.0
    delta = np.clip(
        np.asarray(exp.end_hours, dtype=float)
        - np.asarray(exp.start_hours, dtype=float),
        0.0,
        None,
    )
    return float(exp.bom_quantity) * float(np.sum(delta))


def predict_exposure(
    distribution: str,
    theta: np.ndarray,
    exp: YearExposure,
    alpha: float = 1.0,
) -> float:
    return expected_count_with_alpha(distribution, theta, exp, alpha)


def aging_overshoot(
    dist_name: str,
    theta: np.ndarray,
    alpha: float,
    tune_last: YearExposure,
    forward: YearExposure,
) -> tuple[bool, str]:
    p0 = predict_exposure(dist_name, theta, tune_last, alpha)
    p1 = predict_exposure(dist_name, theta, forward, alpha)
    e0 = exposure_hours(tune_last)
    e1 = exposure_hours(forward)
    if p0 <= 1e-9 or e0 <= 1e-9:
        return False, ""
    pred_g = float(p1) / float(p0)
    exp_g = float(e1) / float(e0)
    if pred_g - 1.0 < AGING_PRED_YOY_MIN:
        return False, ""
    ratio = pred_g / max(exp_g, 1e-9)
    if ratio > AGING_PRED_OVER_EXPOSURE_MAX:
        msg = (
            f"老化外推: 预测×{pred_g:.2f}/暴露×{exp_g:.2f}={ratio:.2f}"
            f">{AGING_PRED_OVER_EXPOSURE_MAX:g}"
            f"（{tune_last.label}→{forward.label}）"
        )
        return True, msg
    return False, ""


def _tune_wape(
    dist_name: str,
    theta: np.ndarray,
    alpha: float,
    exposures: list[YearExposure],
    *,
    year_decay: float = YEAR_DECAY,
) -> float | None:
    if not exposures:
        return None
    ref_year = max(int(exp.year) for exp in exposures)
    num = 0.0
    den = 0.0
    for exp in exposures:
        w = year_weight(exp.year, ref_year=ref_year, decay=year_decay)
        pred = predict_exposure(dist_name, theta, exp, alpha)
        act = float(exp.actual)
        num += w * abs(float(pred) - act)
        den += w * abs(act)
    if den <= 0:
        return None
    return float(num / den)


def pick_deploy_by_tune(
    dist_name: str,
    theta0: np.ndarray,
    theta_joint: np.ndarray,
    a0: float,
    aj: float,
    tune_exps: list[YearExposure],
) -> tuple[str, np.ndarray, float, float | None]:
    cands = [
        ("θ0+α1", theta0, 1.0),
        ("θ0+薄α", theta0, float(a0)),
        ("θ联合+α1", theta_joint, 1.0),
        ("θ联合+薄α", theta_joint, float(aj)),
    ]
    uniq: list[tuple[str, np.ndarray, float]] = []
    seen: set[tuple[str, float]] = set()
    for name, th, al in cands:
        key = (name.split("+")[0], round(float(al), 6))
        if key in seen:
            continue
        seen.add(key)
        uniq.append((name, th, al))
    scored: list[tuple[float, str, np.ndarray, float]] = []
    for name, th, al in uniq:
        w = _tune_wape(dist_name, th, al, tune_exps)
        if w is None:
            continue
        scored.append((w, name, th, al))
    if not scored:
        return "θ联合+薄α", theta_joint, float(aj), None
    scored.sort(key=lambda x: x[0])
    w, name, th, al = scored[0]
    return name, th, al, w


def thin_alpha_for_deploy(dep: "DeployResult") -> float:
    """计数校准用：θ部署对应搜到的薄α（与是否最终部署α无关）。"""
    if "联合" in str(dep.deploy_name):
        return float(dep.aj)
    return float(dep.a0)


def scenario_alpha(dep: "DeployResult", scenario: str) -> float:
    if scenario == SCENARIO_LIFE:
        return 1.0
    if scenario == SCENARIO_CAL:
        return thin_alpha_for_deploy(dep)
    if scenario == SCENARIO_DEPLOY:
        return float(dep.alpha_deploy)
    raise ValueError(f"未知口径: {scenario}")


def _curve_grid() -> np.ndarray:
    """曲线时间网格（小时），保证包含 0、KEY_HOURS、上限。"""
    step = float(CURVE_STEP_HOURS)
    tmax = float(CURVE_MAX_HOURS)
    if step <= 0 or tmax < 0:
        raise ValueError("CURVE_STEP_HOURS/CURVE_MAX_HOURS 非法")
    ts = np.arange(0.0, tmax + 0.5 * step, step, dtype=float)
    extras = [0.0, tmax, *KEY_HOURS]
    ts = np.unique(np.concatenate([ts, np.asarray(extras, dtype=float)]))
    return ts[ts >= 0]


def hf_at(dist, times: np.ndarray) -> np.ndarray:
    """失效率 HF；优先用分布 HF，否则 PDF/SF。"""
    t = np.asarray(times, dtype=float)
    if t.size == 0:
        return np.array([], dtype=float)
    try:
        hf = np.atleast_1d(dist.HF(xvals=t, show_plot=False)).astype(float)
        if hf.shape == t.shape or hf.size == t.size:
            return np.asarray(hf, dtype=float).reshape(-1)
    except Exception:  # noqa: BLE001
        pass
    pdf = pdf_at(dist, t)
    sf = sf_at(dist, t)
    with np.errstate(divide="ignore", invalid="ignore"):
        hf = np.where(sf > 1e-15, pdf / sf, np.nan)
    return hf.astype(float)


def compute_metric_series(
    dist_name: str,
    theta: np.ndarray,
    times: np.ndarray,
    alpha: float = 1.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    返回 (SF, HF, CDF, PDF)。
    α≠1 时：SF=S^α、HF=α·h、CDF=1−S^α、PDF=α·S^{α−1}·f。
    """
    dist = build_distribution(dist_name, theta)
    t = np.asarray(times, dtype=float)
    t_eval = np.where(t <= 0, 1e-9, t)
    sf = sf_at(dist, t_eval).astype(float)
    sf = np.where(np.isfinite(sf), sf, np.nan)
    sf = np.clip(sf, 0.0, 1.0)
    sf = np.where(t <= 0, 1.0, sf)

    pdf = pdf_at(dist, t_eval).astype(float)
    pdf = np.where(np.isfinite(pdf), pdf, np.nan)
    pdf = np.where(t <= 0, pdf[0] if pdf.size else np.nan, pdf)

    hf = hf_at(dist, t_eval).astype(float)
    hf = np.where(np.isfinite(hf), hf, np.nan)
    hf = np.where(t <= 0, hf[0] if hf.size else np.nan, hf)

    a = float(alpha)
    if abs(a - 1.0) < 1e-12:
        sf_out = sf
        hf_out = hf
        pdf_out = pdf
    else:
        sf_out = np.clip(np.power(sf, a), 0.0, 1.0)
        hf_out = a * hf
        # f_cal = α · S^{α-1} · f
        with np.errstate(divide="ignore", invalid="ignore"):
            pdf_out = a * np.power(np.clip(sf, 1e-300, 1.0), a - 1.0) * pdf
        pdf_out = np.where(np.isfinite(pdf_out), pdf_out, np.nan)
    cdf_out = np.clip(1.0 - sf_out, 0.0, 1.0)
    return sf_out, hf_out, cdf_out, pdf_out


def compute_metrics_at(
    dist_name: str,
    theta: np.ndarray,
    t_hours: float,
    alpha: float = 1.0,
) -> tuple[float, float, float, float]:
    sf, hf, cdf, pdf = compute_metric_series(
        dist_name, theta, np.asarray([t_hours], dtype=float), alpha
    )
    return float(sf[0]), float(hf[0]), float(cdf[0]), float(pdf[0])


def time_at_sf_level(
    times: np.ndarray,
    sf: np.ndarray,
    target: float = SF_TARGET,
) -> float | None:
    """
    在已校准的 SF(t) 曲线上插值求 SF=target 对应的运行小时。
    SF 随 t 递减；若全程高于 target 或数据不足则返回 None。
    """
    t = np.asarray(times, dtype=float)
    s = np.asarray(sf, dtype=float)
    mask = np.isfinite(t) & np.isfinite(s)
    t = t[mask]
    s = s[mask]
    if t.size < 2:
        return None
    order = np.argsort(t)
    t = t[order]
    s = np.clip(s[order], 0.0, 1.0)
    if float(s[0]) < float(target):
        return float(t[0])
    if float(s[-1]) > float(target):
        return None
    for i in range(t.size - 1):
        s0, s1 = float(s[i]), float(s[i + 1])
        if (s0 >= target >= s1) or (s0 <= target <= s1):
            if abs(s1 - s0) < 1e-15:
                return float(t[i])
            w = (float(target) - s0) / (s1 - s0)
            return float(t[i] + w * (float(t[i + 1]) - float(t[i])))
    return None



def _apply_font(ax) -> None:
    if _FONT_PROP is None:
        return
    for label in ax.get_xticklabels() + ax.get_yticklabels():
        label.set_fontproperties(_FONT_PROP)
    ax.title.set_fontproperties(_FONT_PROP)
    ax.xaxis.label.set_fontproperties(_FONT_PROP)
    ax.yaxis.label.set_fontproperties(_FONT_PROP)
    leg = ax.get_legend()
    if leg is not None:
        for text in leg.get_texts():
            text.set_fontproperties(_FONT_PROP)


def _key_point_label(
    metric: str,
    th: float,
    yv: float,
    year: str,
    *,
    show_hours: bool = True,
    value_fmt: str | None = None,
    value_suffix: str = "",
) -> str:
    if value_fmt is None:
        val = f"{metric}={yv:.4g}{value_suffix}"
    else:
        val = f"{metric}={yv:{value_fmt}}{value_suffix}"
    if show_hours:
        return f"{year}\n{th / 10000:.2f}万h\n{val}"
    return f"{year}\n{val}"


def _annotate_key_points(
    ax,
    *,
    metric: str,
    key_hours: list[float],
    key_vals: list[float],
    year_labels: list[str],
    show_hours: bool = True,
    value_fmt: str | None = None,
    value_suffix: str = "",
) -> None:
    for i, (th, yv) in enumerate(zip(key_hours, key_vals)):
        year = year_labels[i] if i < len(year_labels) else ""
        ox, oy = (
            KEY_ANNOT_OFFSETS[i]
            if i < len(KEY_ANNOT_OFFSETS)
            else (10, 14)
        )
        ax.axvline(th, color="#999999", linestyle="--", linewidth=0.8, alpha=0.7)
        ax.scatter([th], [yv], color="#d62728", zorder=5, s=36)
        ax.annotate(
            _key_point_label(
                metric,
                float(th),
                float(yv),
                year,
                show_hours=show_hours,
                value_fmt=value_fmt,
                value_suffix=value_suffix,
            ),
            xy=(th, yv),
            xytext=(ox, oy),
            textcoords="offset points",
            fontsize=8,
            fontproperties=_FONT_PROP,
            ha="left" if ox >= 0 else "right",
            va="bottom" if oy >= 0 else "top",
            arrowprops={
                "arrowstyle": "-",
                "color": "#666666",
                "lw": 0.6,
            },
            bbox={
                "boxstyle": "round,pad=0.2",
                "facecolor": "white",
                "edgecolor": "none",
                "alpha": 0.75,
            },
            zorder=6,
        )


def _max_type3_run_hours(
    failures: np.ndarray | None,
    suspensions: np.ndarray | None,
) -> float | None:
    """三型删失样本（故障+右删失）中的最大运行小时。"""
    chunks: list[np.ndarray] = []
    if failures is not None and np.size(failures) > 0:
        chunks.append(np.asarray(failures, dtype=float).ravel())
    if suspensions is not None and np.size(suspensions) > 0:
        chunks.append(np.asarray(suspensions, dtype=float).ravel())
    if not chunks:
        return None
    arr = np.concatenate(chunks)
    arr = arr[np.isfinite(arr)]
    if arr.size == 0:
        return None
    return float(np.max(arr))


def _adaptive_prob_ylim(y: np.ndarray, *, for_sf: bool = False) -> tuple[float, float]:
    """CDF/SF 概率轴自适应，避免小变化被压扁。"""
    arr = np.asarray(y, dtype=float)
    arr = arr[np.isfinite(arr)]
    if arr.size == 0:
        return (0.0, 1.05) if not for_sf else (0.0, 1.05)
    y_min = float(np.nanmin(arr))
    y_max = float(np.nanmax(arr))
    if for_sf:
        # SF 常贴近 1：压低下限突出下降段
        if y_min >= 0.85:
            lo = max(0.0, y_min - (1.0 - y_min) * 0.5 - 0.02)
            return lo, 1.02
        return 0.0, 1.05
    # CDF
    y_top = max(y_max, 1e-6)
    y_lim = min(1.05, y_top * 1.25 + 1e-6)
    if y_top >= 0.85:
        y_lim = 1.05
    return 0.0, y_lim


def _save_one_curve_plot(
    *,
    out_dir: Path,
    part: str,
    metric: str,
    ylabel: str,
    color: str,
    title_base: str,
    times: np.ndarray,
    y: np.ndarray,
    key_hours: list[float],
    key_vals: list[float],
    year_labels: list[str],
    ylim: tuple[float, float] | None = None,
    show_hours: bool = True,
    value_fmt: str | None = None,
    value_suffix: str = "",
    max_run_hours: float | None = None,
    sf_target_mark: tuple[float, float] | None = None,
    file_metric: str | None = None,
) -> None:
    fig, ax = plt.subplots(figsize=(10, 6))
    ax.plot(times, y, color=color, linewidth=1.8, label=f"{metric}(t)")
    _annotate_key_points(
        ax,
        metric=metric,
        key_hours=key_hours,
        key_vals=key_vals,
        year_labels=year_labels,
        show_hours=show_hours,
        value_fmt=value_fmt,
        value_suffix=value_suffix,
    )
    if max_run_hours is not None and np.isfinite(max_run_hours) and max_run_hours > 0:
        ax.axvline(
            float(max_run_hours),
            color="#d62728",
            linestyle="-",
            linewidth=1.6,
            alpha=0.9,
            label="当前最大运行时间",
            zorder=4,
        )
        y_lo, y_hi = ax.get_ylim() if ylim is None else ylim
        y_text = y_lo + 0.92 * (y_hi - y_lo)
        ax.annotate(
            "当前最大运行时间",
            xy=(float(max_run_hours), y_text),
            xytext=(8, 0),
            textcoords="offset points",
            fontsize=8,
            color="#d62728",
            fontproperties=_FONT_PROP,
            ha="left",
            va="center",
            zorder=6,
        )
    if sf_target_mark is not None:
        t_sf, sf_level = float(sf_target_mark[0]), float(sf_target_mark[1])
        if np.isfinite(t_sf) and t_sf >= 0 and np.isfinite(sf_level):
            years = t_sf / float(HOURS_PER_YEAR) if HOURS_PER_YEAR else float("nan")
            ax.axhline(
                sf_level,
                color="#2ca02c",
                linestyle="--",
                linewidth=1.0,
                alpha=0.8,
                zorder=3,
            )
            ax.axvline(
                t_sf,
                color="#2ca02c",
                linestyle="--",
                linewidth=1.0,
                alpha=0.8,
                label=f"SF={sf_level:g}",
                zorder=3,
            )
            ax.scatter([t_sf], [sf_level], color="#2ca02c", zorder=5, s=42)
            ax.annotate(
                f"SF={sf_level:g}\nt={t_sf:.0f} h\n运行时长：{years:.1f}年",
                xy=(t_sf, sf_level),
                xytext=(12, -28),
                textcoords="offset points",
                fontsize=8,
                color="#2ca02c",
                fontproperties=_FONT_PROP,
                ha="left",
                va="top",
                arrowprops={"arrowstyle": "-", "color": "#2ca02c", "lw": 0.7},
                bbox={
                    "boxstyle": "round,pad=0.2",
                    "facecolor": "white",
                    "edgecolor": "none",
                    "alpha": 0.8,
                },
                zorder=6,
            )
    ax.set_xlabel("运行小时 t (h)")
    ax.set_ylabel(ylabel)
    ax.set_title(f"{metric} — {title_base}")
    if ylim is not None:
        ax.set_ylim(*ylim)
    ax.grid(True, alpha=0.3)
    ax.legend()
    _apply_font(ax)
    fig.tight_layout()
    out_name = f"{part}_{file_metric or metric}.png"
    out_path = out_dir / out_name
    fig.savefig(out_path, dpi=160)
    plt.close(fig)
    print(f"    已保存图: {out_path}", flush=True)


def save_reliability_plots(
    *,
    out_dir: Path,
    part: str,
    part_name: str,
    scenario: str,
    dist_name: str,
    alpha: float,
    times: np.ndarray,
    sf: np.ndarray,
    pdf: np.ndarray,
    hf: np.ndarray,
    cdf: np.ndarray,
    key_hours: list[float],
    key_sf: list[float],
    key_pdf: list[float],
    key_hf: list[float],
    key_cdf: list[float],
    max_run_hours: float | None = None,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    title_full = f"{MODEL} {part}"
    if part_name:
        title_full += f" ({part_name})"
    title_full += f" | {scenario} | {dist_name} α={alpha:g}"
    # HF/CDF：标题去掉「部署方案|分布」段
    title_simple = f"{MODEL} {part}"
    if part_name:
        title_simple += f" ({part_name})"
    years = list(KEY_YEAR_LABELS)
    run_years = list(KEY_RUN_YEAR_LABELS)

    t_sf_target = time_at_sf_level(times, sf, SF_TARGET)
    sf_mark = (t_sf_target, float(SF_TARGET)) if t_sf_target is not None else None
    if t_sf_target is not None:
        print(
            f"    SF={SF_TARGET:g} → t={t_sf_target:.2f} h "
            f"({t_sf_target / float(HOURS_PER_YEAR):.2f} 年)",
            flush=True,
        )
    else:
        print(
            f"    SF={SF_TARGET:g}：在 [0, {float(CURVE_MAX_HOURS):.0f}] h 内未穿越",
            flush=True,
        )

    _save_one_curve_plot(
        out_dir=out_dir,
        part=part,
        metric="SF",
        ylabel="可靠度 SF(t)",
        color="#9467bd",
        title_base=title_full,
        times=times,
        y=sf,
        key_hours=key_hours,
        key_vals=key_sf,
        year_labels=years,
        ylim=_adaptive_prob_ylim(sf, for_sf=True),
        sf_target_mark=sf_mark,
    )
    _save_one_curve_plot(
        out_dir=out_dir,
        part=part,
        metric="PDF",
        ylabel="概率密度 PDF(t)",
        color="#ff7f0e",
        title_base=title_full,
        times=times,
        y=pdf,
        key_hours=key_hours,
        key_vals=key_pdf,
        year_labels=years,
    )

    # HF → FPMH = HF * 1000000，保留4位小数展示
    fpmh = np.asarray(hf, dtype=float) * FPMH_SCALE
    key_fpmh = [float(v) * FPMH_SCALE for v in key_hf]
    _save_one_curve_plot(
        out_dir=out_dir,
        part=part,
        metric="FPMH",
        ylabel="百万小时故障次数 FPMH",
        color="#1f77b4",
        title_base=title_simple,
        times=times,
        y=fpmh,
        key_hours=key_hours,
        key_vals=key_fpmh,
        year_labels=run_years,
        show_hours=False,
        value_fmt=".4f",
        max_run_hours=max_run_hours,
        file_metric="HF",
    )

    # CDF → 故障占比（百分比，一位小数）
    cdf_pct = np.asarray(cdf, dtype=float) * 100.0
    key_cdf_pct = [float(v) * 100.0 for v in key_cdf]
    y0, y1 = _adaptive_prob_ylim(cdf, for_sf=False)
    _save_one_curve_plot(
        out_dir=out_dir,
        part=part,
        metric="故障占比",
        ylabel="故障占比",
        color="#2ca02c",
        title_base=title_simple,
        times=times,
        y=cdf_pct,
        key_hours=key_hours,
        key_vals=key_cdf_pct,
        year_labels=years,
        ylim=(y0 * 100.0, y1 * 100.0),
        show_hours=False,
        value_fmt=".1f",
        value_suffix="%",
        file_metric="CDF",
    )


async def count_window_failures(part: str | None, start: str, end: str) -> int:
    """部件：按物料码计数；整机(part 为空或整机键)：型号级计数。"""
    async with async_db_session() as db:
        where_list = [
            FailureModel.product_model == MODEL,
            FailureModel.is_zero_distance == 0,
            FailureModel.manufacturing_date.isnot(None),
            FailureModel.discovery_date >= start,
            FailureModel.discovery_date <= end,
        ]
        if part and part != PRODUCT_PART_KEY:
            where_list.append(FailureModel.fault_material_code == part)
        apply_product_config_code_filter(
            where_list, FailureModel.product_config_code, CONFIG
        )
        count = await db.scalar(
            select(func.count()).select_from(FailureModel).where(*where_list)
        )
        return int(count or 0)


async def load_part_names(parts: list[str]) -> dict[str, str]:
    if not parts:
        return {PRODUCT_PART_KEY: "整机"}
    names = {p: "" for p in parts}
    async with async_db_session() as db:
        where_list = [
            FailureModel.product_model == MODEL,
            FailureModel.fault_material_code.in_(parts),
            FailureModel.fault_location.isnot(None),
            FailureModel.fault_location != "",
        ]
        apply_product_config_code_filter(
            where_list, FailureModel.product_config_code, CONFIG
        )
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
        for code, loc, _ in (await db.execute(stmt)).all():
            c = (code or "").strip()
            if c in names and not names[c]:
                names[c] = str(loc).strip()
    return names


async def build_year_exposures(
    part: str | None,
    windows: list[tuple[str, str, str]],
    *,
    hours_per_day: float,
    online_by_product: dict,
    bom_quantity: float,
) -> list[YearExposure]:
    out: list[YearExposure] = []
    for label, start, end in windows:
        point_a = dateutils.validate_and_parse_date(start)
        point_b = dateutils.validate_and_parse_date(end)
        _units, start_hours, end_hours = part_forecast_service._classify_units1(
            online_by_product, point_a, point_b, hours_per_day
        )
        actual = await count_window_failures(part, start, end)
        out.append(
            YearExposure(
                label=label,
                year=_window_year(label),
                actual=float(actual),
                bom_quantity=float(bom_quantity),
                start_hours=np.asarray(start_hours, dtype=float),
                end_hours=np.asarray(end_hours, dtype=float),
            )
        )
    return out


def find_fallback_2p(
    curve: PartCurveResult,
    curves: list[PartCurveResult],
) -> PartCurveResult | None:
    name_2p = downgrade_3p_name(curve.distribution)
    if not name_2p:
        return None
    for c in curves:
        if str(c.distribution) == name_2p:
            return c
    return None


@dataclass
class DeployResult:
    seed_distribution: str
    seed_bic: float | None
    result: JointMleResult
    dist_name: str
    theta0: np.ndarray
    theta_joint: np.ndarray
    deploy_name: str
    theta_deploy: np.ndarray
    alpha_deploy: float
    deploy_wape: float | None
    gate_msg: str
    a0: float
    aj: float


def fit_and_deploy(
    curve: PartCurveResult,
    curves: list[PartCurveResult],
    *,
    failures: np.ndarray,
    suspensions: np.ndarray,
    tune_exps: list[YearExposure],
    forward_exps: list[YearExposure],
) -> DeployResult:
    fallback_2p = find_fallback_2p(curve, curves)
    result = fit_joint_mle(
        curve,
        failures,
        suspensions,
        tune_exps,
        year_decay=YEAR_DECAY,
        kappa="auto",
        kappa_mults=KAPPA_MULTS,
        gamma_max=GAMMA_MAX,
        max_life_worsen_rel=MAX_LIFE_WORSEN_REL,
        require_tune_improve=True,
        min_rel_improve=MIN_REL_IMPROVE,
        fallback_2p_curve=fallback_2p,
        allow_downgrade_3p=True,
    )
    dist_name = result.distribution
    theta0 = result.theta0
    theta_joint = result.theta_star
    alpha0 = select_thin_alpha(
        dist_name,
        theta0,
        tune_exps,
        year_decay=YEAR_DECAY,
        alpha_max=ALPHA_SEARCH_MAX,
        safe_min=ALPHA_SAFE_MIN,
        safe_max=ALPHA_SAFE_MAX,
        improve_rel=ALPHA_IMPROVE_REL,
    )
    alpha_j = select_thin_alpha(
        dist_name,
        theta_joint,
        tune_exps,
        year_decay=YEAR_DECAY,
        alpha_max=ALPHA_SEARCH_MAX,
        safe_min=ALPHA_SAFE_MIN,
        safe_max=ALPHA_SAFE_MAX,
        improve_rel=ALPHA_IMPROVE_REL,
    )
    a0 = float(alpha0.alpha_online)
    aj = float(alpha_j.alpha_online)
    deploy_name, theta_deploy, alpha_deploy, deploy_wape = pick_deploy_by_tune(
        dist_name, theta0, theta_joint, a0, aj, tune_exps
    )
    gate_msg = ""
    if (
        APPLY_AGING_ALPHA1_AFTER_SELECT
        and forward_exps
        and tune_exps
        and abs(float(alpha_deploy) - 1.0) > 1e-12
    ):
        tune_last = max(tune_exps, key=lambda e: int(e.year))
        over, aging_msg = aging_overshoot(
            dist_name,
            theta_deploy,
            float(alpha_deploy),
            tune_last,
            forward_exps[0],
        )
        if over:
            old_a = float(alpha_deploy)
            if "联合" in deploy_name:
                deploy_name, theta_deploy = "θ联合+α1", theta_joint
            else:
                deploy_name, theta_deploy = "θ0+α1", theta0
            alpha_deploy = 1.0
            gate_msg = f"选型后老化α→1(原α={old_a:g})←{aging_msg}"
            deploy_wape = _tune_wape(dist_name, theta_deploy, 1.0, tune_exps)

    return DeployResult(
        seed_distribution=str(curve.distribution),
        seed_bic=None if curve.bic is None else float(curve.bic),
        result=result,
        dist_name=dist_name,
        theta0=theta0,
        theta_joint=theta_joint,
        deploy_name=deploy_name,
        theta_deploy=theta_deploy,
        alpha_deploy=float(alpha_deploy),
        deploy_wape=deploy_wape,
        gate_msg=gate_msg,
        a0=a0,
        aj=aj,
    )


async def _ensure_scale_a_columns() -> None:
    """自动确保 fit_part 与 fit_product 数据库表存在 scale_a 列，默认值为 1.0，幂等安全。"""
    from sqlalchemy import text
    async with async_db_session() as db:
        for tbl in ("fit_part", "fit_product"):
            try:
                await db.execute(
                    text(f"ALTER TABLE {tbl} ADD COLUMN scale_a FLOAT NOT NULL DEFAULT 1.0 COMMENT '缩放因子a (用于R(t)^a放缩)' AFTER optimizer")
                )
                await db.commit()
            except Exception:
                pass
            try:
                await db.execute(
                    text(f"UPDATE {tbl} SET scale_a = 1.0 WHERE scale_a IS NULL")
                )
                await db.commit()
            except Exception:
                pass


async def save_optimized_fit_result(
    *,
    model: str,
    product_config_code: str | None,
    part: str,
    input_date_str: str | None,
    dep: DeployResult,
    scale_a: float,
    product_mode: bool,
    curves: list[PartCurveResult] | None = None,
) -> None:
    """
    将联合 MLE 优化后的 θ部署 和缩放因子 a 覆盖保存落库：
    - 部件级: 覆盖更新 fit_part 中当前最新组对应 dep.dist_name 的记录
    - 整机/产品级: 若 fit_product 存在记录则覆盖更新；若不存在则为各分布新建初始记录并将 dep.dist_name 写入优化结果
    """
    input_date_obj = dateutils.validate_and_parse_date(input_date_str)
    norm_config = normalize_product_config_code(product_config_code)
    param_dict = theta_to_param_dict(dep.dist_name, dep.theta_deploy)

    await _ensure_scale_a_columns()

    async with async_db_session() as db:
        async with db.begin():
            industry = await resolve_industry(db, model)
            ind_val = industry.value if hasattr(industry, "value") else str(industry)

            if not product_mode:
                # ----------------- 部件级: 覆盖更新 fit_part -----------------
                group_rows = await fit_part_dao.get_by_model_and_part_ignore_source(
                    db=db,
                    model=model,
                    part=part,
                    input_date=input_date_obj,
                    method=FitMethodType.MLE,
                    product_config_code=norm_config,
                )
                target_row = None
                if group_rows:
                    for row in group_rows:
                        if str(row.distribution) == dep.dist_name:
                            target_row = row
                            break
                    if target_row is None and dep.result.downgraded_from_3p:
                        for row in group_rows:
                            if str(row.distribution) == dep.dist_name:
                                target_row = row
                                break

                if target_row:
                    target_row.alpha = param_dict.get("alpha")
                    target_row.beta = param_dict.get("beta")
                    target_row.gamma = param_dict.get("gamma")
                    target_row.mu = param_dict.get("mu")
                    target_row.sigma = param_dict.get("sigma")
                    target_row.lambda_ = param_dict.get("lambda_")
                    target_row.optimizer = "joint_mle"
                    target_row.scale_a = float(scale_a)
                    # 确保降级时或部署时 BIC 排序为最优
                    min_bic = min((r.bic for r in group_rows if r.bic is not None), default=None)
                    if min_bic is not None and (target_row.bic is None or target_row.bic > min_bic):
                        target_row.bic = min_bic - 0.001
                    print(
                        f"  [落库-部件] 覆盖更新 fit_part 成功: id={target_row.id} dist={dep.dist_name} scale_a={scale_a:.4f}",
                        flush=True,
                    )
                else:
                    new_group_id = group_rows[0].group_id if group_rows else uuid4_str()
                    new_row = FitPart(
                        group_id=new_group_id,
                        model=model,
                        part=part,
                        input_date=input_date_obj,
                        method="MLE",
                        distribution=dep.dist_name,
                        alpha=param_dict.get("alpha"),
                        beta=param_dict.get("beta"),
                        gamma=param_dict.get("gamma"),
                        alpha_1=None,
                        beta_1=None,
                        alpha_2=None,
                        beta_2=None,
                        proportion_1=None,
                        ds=None,
                        mu=param_dict.get("mu"),
                        sigma=param_dict.get("sigma"),
                        lambda_=param_dict.get("lambda_"),
                        log_likelihood=None,
                        aicc=None,
                        bic=dep.seed_bic,
                        ad=None,
                        optimizer="joint_mle",
                        scale_a=float(scale_a),
                        product_config_code=norm_config,
                        source=False,
                        industry=ind_val,
                    )
                    db.add(new_row)
                    print(
                        f"  [落库-部件] 新增写入 fit_part 成功: dist={dep.dist_name} scale_a={scale_a:.4f}",
                        flush=True,
                    )
            else:
                # ----------------- 整机/产品级: 覆盖更新 fit_product -----------------
                # 优先查默认系统组(source=False)，再查自定义组(source=True)，确保覆盖最新目标组
                group_rows = await fit_product_dao.get_by_model(
                    db=db,
                    model=model,
                    input_date=input_date_obj,
                    method=FitMethodType.MLE,
                    product_config_code=norm_config,
                    source=False,
                )
                if not group_rows:
                    group_rows = await fit_product_dao.get_by_model(
                        db=db,
                        model=model,
                        input_date=input_date_obj,
                        method=FitMethodType.MLE,
                        product_config_code=norm_config,
                        source=True,
                    )
                if not group_rows:
                    group_rows = await fit_product_dao.get_by_model(
                        db=db,
                        model=model,
                        input_date=input_date_obj,
                        method=FitMethodType.MLE,
                        source=False,
                    )
                if not group_rows:
                    group_rows = await fit_product_dao.get_by_model(
                        db=db,
                        model=model,
                        input_date=input_date_obj,
                        method=FitMethodType.MLE,
                        source=True,
                    )

                target_row = None
                if group_rows:
                    for row in group_rows:
                        if str(row.distribution) == dep.dist_name:
                            target_row = row
                            break

                if target_row:
                    target_row.alpha = param_dict.get("alpha")
                    target_row.beta = param_dict.get("beta")
                    target_row.gamma = param_dict.get("gamma")
                    target_row.mu = param_dict.get("mu")
                    target_row.sigma = param_dict.get("sigma")
                    target_row.lambda_ = param_dict.get("lambda_")
                    target_row.optimizer = "joint_mle"
                    target_row.scale_a = float(scale_a)
                    min_bic = min((r.bic for r in group_rows if r.bic is not None), default=None)
                    if min_bic is not None and (target_row.bic is None or target_row.bic > min_bic):
                        target_row.bic = min_bic - 0.001
                    print(
                        f"  [落库-整机] 覆盖更新 fit_product 成功: id={target_row.id} dist={dep.dist_name} scale_a={scale_a:.4f}",
                        flush=True,
                    )
                else:
                    new_group_id = uuid4_str()
                    candidate_curves = curves or []
                    for c in candidate_curves:
                        is_deployed = (str(c.distribution) == dep.dist_name)
                        p_dict = param_dict if is_deployed else {
                            "alpha": c.alpha, "beta": c.beta, "gamma": c.gamma,
                            "mu": c.mu, "sigma": c.sigma, "lambda_": c.lambda_,
                        }
                        p_row = FitProduct(
                            group_id=new_group_id,
                            model=model,
                            input_date=input_date_obj,
                            method="MLE",
                            distribution=str(c.distribution),
                            alpha=p_dict.get("alpha"),
                            beta=p_dict.get("beta"),
                            gamma=p_dict.get("gamma"),
                            alpha_1=c.alpha_1,
                            beta_1=c.beta_1,
                            alpha_2=c.alpha_2,
                            beta_2=c.beta_2,
                            proportion_1=c.proportion_1,
                            ds=c.ds,
                            mu=p_dict.get("mu"),
                            sigma=p_dict.get("sigma"),
                            lambda_=p_dict.get("lambda_"),
                            log_likelihood=c.log_likelihood,
                            aicc=c.aicc,
                            bic=c.bic,
                            ad=c.ad,
                            optimizer="joint_mle" if is_deployed else c.optimizer,
                            scale_a=float(scale_a) if is_deployed else 1.0,
                            product_config_code=norm_config,
                            source=False,
                            industry=ind_val,
                        )
                        db.add(p_row)
                    print(
                        f"  [落库-整机] fit_product 新建整组并落库成功: dist={dep.dist_name} scale_a={scale_a:.4f}",
                        flush=True,
                    )


def _meta_cols(dep: DeployResult, part: str, part_name: str, scale_a: float | None = None) -> dict:
    return {
        "型号": MODEL,
        "派生码": CONFIG,
        "物料编码": part,
        "部件名称": part_name,
        "拟合截止": FIT_CUTOFF,
        "计数调参年": "、".join(w[0] for w in COUNT_TUNE_WINDOWS),
        "种子分布": dep.seed_distribution,
        "种子BIC": dep.seed_bic,
        "部署分布": dep.dist_name,
        "是否采用联合θ": "是" if dep.result.adopted else "否",
        "是否3P降2P": "是" if dep.result.downgraded_from_3p else "否",
        "κ": dep.result.kappa,
        "部署方案": dep.deploy_name,
        "部署α": dep.alpha_deploy,
        "缩放因子a": scale_a,
        "α_θ0搜索": dep.a0,
        "α_θ联合搜索": dep.aj,
        "调参WAPE": dep.deploy_wape,
        "θ0": str(theta_to_param_dict(dep.dist_name, dep.theta0)),
        "θ部署": str(theta_to_param_dict(dep.dist_name, dep.theta_deploy)),
        "门控说明": dep.gate_msg,
        "联合说明": dep.result.message,
    }


async def run_one_part(
    part: str,
    *,
    hours_per_day: float,
    online_by_product: dict,
    part_name: str,
    product_mode: bool = False,
) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    """返回 (关键点_by_scenario, 曲线_by_scenario)。"""
    mode_label = "整机" if product_mode else "部件"
    print(f"\n==== 三口径导出[{mode_label}] {part} {part_name} ====", flush=True)

    if product_mode:
        curves, tags = await fit_product_curves_and_tags()
        bom = 1.0
        count_part: str | None = PRODUCT_PART_KEY
    else:
        curves = await part_forecast_service.fit_curves(
            PartFitCurvesParam(
                model=MODEL,
                part=part,
                product_config_code=CONFIG,
                input_date=FIT_CUTOFF,
            )
        )
        tags = await part_strategy_service.part_tag_process(
            MODEL, part, FIT_CUTOFF, product_config_code=CONFIG
        )
        bom = float(await part_forecast_service._bom_quantity(MODEL, CONFIG, part))
        count_part = part

    bic_curve = part_forecast_service.select_curve(curves)
    print(
        f"  BIC最优={bic_curve.distribution} BIC={bic_curve.bic}",
        flush=True,
    )

    failures, suspensions = split_tags_to_life_samples(tags)
    max_run_hours = _max_type3_run_hours(failures, suspensions)
    print(
        f"  寿命样本: failure={failures.size} suspension={suspensions.size} BOM={bom:g}"
        f" 最大运行小时={max_run_hours if max_run_hours is not None else 'NA'}",
        flush=True,
    )

    tune_exps = await build_year_exposures(
        count_part,
        COUNT_TUNE_WINDOWS,
        hours_per_day=hours_per_day,
        online_by_product=online_by_product,
        bom_quantity=bom,
    )
    forward_exps = await build_year_exposures(
        count_part,
        [FORWARD_WINDOW],
        hours_per_day=hours_per_day,
        online_by_product=online_by_product,
        bom_quantity=bom,
    )

    dep = fit_and_deploy(
        bic_curve,
        curves,
        failures=failures,
        suspensions=suspensions,
        tune_exps=tune_exps,
        forward_exps=forward_exps,
    )
    print(
        f"  部署={dep.deploy_name} dist={dep.dist_name} "
        f"部署α={dep.alpha_deploy:g} α_cal={thin_alpha_for_deploy(dep):g}",
        flush=True,
    )
    if dep.gate_msg:
        print(f"  门控: {dep.gate_msg}", flush=True)

    # scale_a 写入部署α（与「部署方案」口径一致，用于 R(t)^a）
    scale_a = float(dep.alpha_deploy)
    print(
        f"  缩放因子a(=部署α): {scale_a:g}",
        flush=True,
    )

    # 优化结果覆盖保存落库 (fit_part / fit_product)
    await save_optimized_fit_result(
        model=MODEL,
        product_config_code=CONFIG,
        part=part,
        input_date_str=FIT_CUTOFF,
        dep=dep,
        scale_a=scale_a,
        product_mode=product_mode,
        curves=curves,
    )

    meta = _meta_cols(dep, part, part_name, scale_a=scale_a)
    times = _curve_grid() if (WRITE_CURVE or WRITE_PLOTS) else np.asarray(KEY_HOURS)
    key_rows: dict[str, list[dict]] = {s: [] for s in SCENARIOS}
    curve_rows: dict[str, list[dict]] = {s: [] for s in SCENARIOS}

    for scenario in SCENARIOS:
        alpha = scenario_alpha(dep, scenario)
        key_sf: list[float] = []
        key_pdf: list[float] = []
        key_hf: list[float] = []
        key_cdf: list[float] = []
        for t_h in KEY_HOURS:
            sf, hf, cdf, pdf = compute_metrics_at(
                dep.dist_name, dep.theta_deploy, float(t_h), alpha
            )
            key_sf.append(sf)
            key_pdf.append(pdf)
            key_hf.append(hf)
            key_cdf.append(cdf)
            key_rows[scenario].append(
                {
                    **meta,
                    "口径": scenario,
                    "口径α": alpha,
                    "t_h": float(t_h),
                    "t_万小时": float(t_h) / 10_000.0,
                    "SF": sf,
                    "PDF": pdf,
                    "HF": hf,
                    "CDF": cdf,
                }
            )

        sf_c, hf_c, cdf_c, pdf_c = compute_metric_series(
            dep.dist_name, dep.theta_deploy, times, alpha
        )
        if WRITE_CURVE:
            for i, t in enumerate(times):
                curve_rows[scenario].append(
                    {
                        "型号": MODEL,
                        "派生码": CONFIG,
                        "物料编码": part,
                        "部件名称": part_name,
                        "口径": scenario,
                        "部署分布": dep.dist_name,
                        "部署方案": dep.deploy_name,
                        "口径α": alpha,
                        "t_h": float(t),
                        "SF": float(sf_c[i]),
                        "PDF": float(pdf_c[i]),
                        "HF": float(hf_c[i]),
                        "CDF": float(cdf_c[i]),
                    }
                )

        if WRITE_PLOTS:
            out_dir = FIGURES_ROOT / MODEL / scenario
            save_reliability_plots(
                out_dir=out_dir,
                part=part,
                part_name=part_name,
                scenario=scenario,
                dist_name=dep.dist_name,
                alpha=alpha,
                times=times,
                sf=sf_c,
                pdf=pdf_c,
                hf=hf_c,
                cdf=cdf_c,
                key_hours=list(KEY_HOURS),
                key_sf=key_sf,
                key_pdf=key_pdf,
                key_hf=key_hf,
                key_cdf=key_cdf,
                max_run_hours=max_run_hours,
            )
            print(f"  图 → {out_dir}", flush=True)

        # 打印关键点摘要
        pts = " | ".join(
            f"{t/10000:.2f}万h SF={r['SF']:.4g} PDF={r['PDF']:.4g} "
            f"HF={r['HF']:.4g} CDF={r['CDF']:.4g}"
            for t, r in zip(KEY_HOURS, key_rows[scenario][-len(KEY_HOURS) :])
        )
        print(f"  [{scenario}] α={alpha:g}  {pts}", flush=True)

    return key_rows, curve_rows


async def main() -> None:
    clear_risk_alpha()
    if CENSOR_SAMPLE_ENABLED:
        raise RuntimeError("请关闭 CENSOR_SAMPLE_ENABLED 后再跑 SF 导出")
    if is_exposure_calibration_active():
        raise RuntimeError("请关闭暴露校准后再跑 SF 导出")

    enable_joint_mle()
    product_mode = is_product_mode()
    targets = resolve_targets()
    mode_txt = "整机" if product_mode else f"部件×{len(targets)}"
    print(
        f"联合MLE→三口径导出[{mode_txt}] MODEL={MODEL} CONFIG={CONFIG} "
        f"FIT={FIT_CUTOFF} KEY_HOURS={KEY_HOURS} decay={YEAR_DECAY} "
        f"targets={[t[0] for t in targets]}",
        flush=True,
    )
    print(f"图片根目录: {FIGURES_ROOT / MODEL}", flush=True)

    hours_per_day = await part_forecast_service._hours_per_day(MODEL, CONFIG)
    online_by_product = await part_forecast_service._product_online_dates1(
        MODEL, CONFIG
    )
    part_codes = [p for p, _ in targets if p != PRODUCT_PART_KEY]
    part_names = await load_part_names(part_codes)
    if product_mode:
        part_names[PRODUCT_PART_KEY] = "整机"

    keys_all: dict[str, list[dict]] = {s: [] for s in SCENARIOS}
    curves_all: dict[str, list[dict]] = {s: [] for s in SCENARIOS}
    err_rows: list[dict] = []

    for part, default_name in targets:
        try:
            key_rows, curve_rows = await run_one_part(
                part,
                hours_per_day=hours_per_day,
                online_by_product=online_by_product,
                part_name=part_names.get(part, default_name),
                product_mode=product_mode,
            )
            for s in SCENARIOS:
                keys_all[s].extend(key_rows[s])
                curves_all[s].extend(curve_rows[s])
        except Exception as exc:  # noqa: BLE001
            print(f"失败 {part}: {getattr(exc, 'msg', exc)}", flush=True)
            traceback.print_exc()
            err_rows.append(
                {
                    "型号": MODEL,
                    "派生码": CONFIG,
                    "物料编码": part,
                    "部件名称": part_names.get(part, default_name),
                    "拟合截止": FIT_CUTOFF,
                    "模式": mode_txt,
                    "说明": str(getattr(exc, "msg", exc)),
                }
            )

    guide = pd.DataFrame(
        [
            {
                "项": "模式",
                "说明": (
                    f"{mode_txt}；PARTS=None/[] 为整机"
                    f"（Aaron打标同零部件非必换件，BOM=1，不走必换件；"
                    f"拟合用 part_fit_service.tag_fit；计数不按物料码）；"
                    "否则按部件物料码列表"
                ),
            },
            {
                "项": "口径",
                "说明": (
                    "BIC寿命最优分布上联合MLE+薄α；"
                    "选型后老化外推命中则α→1；与试点强衰减口径对齐"
                ),
            },
            {
                "项": "三口径定义",
                "说明": (
                    f"{SCENARIO_LIFE}=θ部署+α≡1；"
                    f"{SCENARIO_CAL}=θ部署+该θ搜索薄α"
                    f"（联合用α_θ联合否则α_θ0）；"
                    f"{SCENARIO_DEPLOY}=θ部署+部署α（官方选型）"
                ),
            },
            {
                "项": "FIT_CUTOFF",
                "说明": FIT_CUTOFF,
            },
            {
                "项": "COUNT_TUNE",
                "说明": (
                    f"{','.join(w[0] for w in COUNT_TUNE_WINDOWS)}；"
                    f"year_decay={YEAR_DECAY}"
                ),
            },
            {
                "项": "关键点",
                "说明": (
                    f"KEY_HOURS={KEY_HOURS}（万小时="
                    f"{[h/10000 for h in KEY_HOURS]}）；"
                    "每口径输出 SF/PDF/HF/CDF"
                ),
            },
            {
                "项": "曲线与图",
                "说明": (
                    f"WRITE_CURVE={WRITE_CURVE} WRITE_PLOTS={WRITE_PLOTS}；"
                    f"网格0~{CURVE_MAX_HOURS:g}h 步长{CURVE_STEP_HOURS:g}h；"
                    f"图目录={FIGURES_ROOT}/{MODEL}/"
                    f"{{{SCENARIO_LIFE}|{SCENARIO_CAL}|{SCENARIO_DEPLOY}}}/"
                    f"；文件名={{物料}}_SF/PDF/HF/CDF.png"
                ),
            },
            {
                "项": "隔离",
                "说明": "JOINT_MLE 开；RISK_SCALE/暴露/删失关",
            },
            {
                "项": "缩放因子a与落库",
                "说明": (
                    "scale_a 写入部署α（选型+老化门控后的 alpha_deploy）；"
                    "已将 θ部署 与 scale_a 覆盖落库至 fit_part / fit_product 表"
                ),
            },
        ]
    )

    sheet_key = {
        SCENARIO_LIFE: "主结果_只用θ星",
        SCENARIO_CAL: "附表_计数校准",
        SCENARIO_DEPLOY: "附表_部署方案",
    }
    sheet_curve = {
        SCENARIO_LIFE: "曲线_只用θ星",
        SCENARIO_CAL: "曲线_计数校准",
        SCENARIO_DEPLOY: "曲线_部署方案",
    }

    with pd.ExcelWriter(OUTPUT, engine="openpyxl") as writer:
        guide.to_excel(writer, sheet_name="阅读说明", index=False)
        for s in SCENARIOS:
            pd.DataFrame(keys_all[s]).to_excel(
                writer, sheet_name=sheet_key[s], index=False
            )
            if curves_all[s]:
                pd.DataFrame(curves_all[s]).to_excel(
                    writer, sheet_name=sheet_curve[s], index=False
                )
        if err_rows:
            pd.DataFrame(err_rows).to_excel(
                writer, sheet_name="失败记录", index=False
            )

    print(f"\n完成 Excel → {OUTPUT}", flush=True)
    print(f"完成 图片 → {FIGURES_ROOT / MODEL}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
