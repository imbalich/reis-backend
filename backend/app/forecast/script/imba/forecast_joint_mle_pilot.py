#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
联合 MLE 试点脚本（与 α / 暴露校准 / 删失下采样隔离）。

流程：
  1) Fit_Everything 得到候选池（只读）
  2) 路径A：寿命 BIC 最优 D* 上联合 + 薄α
  3) 路径B：对池内支持的分布逐个联合+薄α，按调参窗计数 WAPE 选分布（验证年不参与）
  4) 先按原逻辑完成 BIC / 计数选优选型（分布与薄α不被打断）
  5) 选型后再做老化外推诊断：命中且α>1 → 仅将该路径α改为1（不重选分布）
  6) Excel 对照：BIC路径 vs 计数选分布；可选 α=1 / run-rate 对照列

跑法：
  python -m backend.app.forecast.script.imba.forecast_joint_mle_pilot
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
)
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
    FREE_PARAM_FIELDS,
    downgrade_3p_name,
    theta_from_curve,
    theta_to_param_dict,
)
from backend.app.fit_aaron.service.joint_mle.life_likelihood import (
    split_tags_to_life_samples,
)
from backend.app.fit_aaron.service.joint_mle.thin_alpha import (
    expected_count_with_alpha,
    select_thin_alpha,
)
from backend.app.fit_aaron.service.part_strategy_service import part_strategy_service
from backend.app.forecast.schema.forecast_param import PartCurveResult, PartFitCurvesParam
from backend.app.forecast.service.part_forecast_service import part_forecast_service
from backend.common.product_config import apply_product_config_code_filter
from backend.database.db import async_db_session

# ---------------------------------------------------------------------------
# 试点配置（按需改）
# ---------------------------------------------------------------------------
# MODEL = "YGZN2Q271"
# CONFIG = "PS00"
# # 阶段 A：高偏差件对照（ACU / PCU / TCU）
# PARTS = [
#     "CNR0000637935",  # ACU
#     "M000000717648",  # PCU
#     "CNR0000637936",  # TCU
#     "CNR0000615870",
#     "CNR0000622160",
#     "CNR0000622161",
#     "M000000673039",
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

MODEL = "YJ105A1"
CONFIG = "PS00"
PARTS = [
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
    # "Z500000034171、CNR0000307666",  # 库里的脏物料号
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
]

FIT_CUTOFF = "2026-11-25"
# 近三年都进调参；靠强衰减让近年主导（不手工剔年）
COUNT_TUNE_WINDOWS = [
    ("2024", "2024-01-01", "2025-01-01"),
    ("2023", "2023-01-01", "2024-01-01"),
    ("2022", "2022-01-01", "2023-01-01"),
    # ("2021", "2021-01-01", "2022-01-01"),
    # ("2020", "2020-01-01", "2021-01-01"),
    # ("2019", "2019-01-01", "2020-01-01"),
]
# 展示用（不进联合目标）
REPORT_TUNE_WINDOWS = [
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
# 年权重 w=decay^(ref-y)：0.1 → 2024:1 / 2023:0.1 / 2022:0.01
YEAR_DECAY = 0.05
MIN_REL_IMPROVE = 0.02
# 合理 κ：不含 ×1000；选 κ 时限制 ℓ_life 恶化
KAPPA_MULTS = (0.1, 1.0, 10.0, 100.0)
MAX_LIFE_WORSEN_REL = 0.10
GAMMA_MAX = 2000.0
# 薄 α：三件此前 α* 均顶在 1.5，放宽安全带并略扩搜索上界
ALPHA_SAFE_MIN = 0.2
ALPHA_SAFE_MAX = 3.0
ALPHA_SEARCH_MAX = 2.5
ALPHA_IMPROVE_REL = 0.02
# 方案B：按调参窗计数 WAPE 在候选池中重选分布（验证年不参与）
# False = 只走寿命 BIC 最优分布（目前全件最优口径）；True = 额外扫池重选
DIST_SELECT_BY_COUNT = False
DIST_CANDIDATE_TOP_N = 8  # 仅 DIST_SELECT_BY_COUNT=True 时生效
# 脉冲门控：默认关（末年跳变常是水平抬升，禁α会误伤 ACU/PCU/TCU）。
ENABLE_PULSE_GATE = False
# 评估期内的老化门控：保持关，避免在「按调参WAPE选分布」之前改α、搅乱计数选优排序。
ENABLE_AGING_GATE = False
# 选型完成之后：若老化外推命中且α>1，仅把该路径α改为1（不重选分布/不改θ来源逻辑）。
# 不看验证年实际；只用展望暴露 + 模型预测。
APPLY_AGING_ALPHA1_AFTER_SELECT = True
PULSE_RATIO = 2.0
PULSE_MIN_LAST = 5.0
PULSE_MIN_ABS_JUMP = 3.0
PULSE_TUNE_WEIGHT = 0.2
AGING_PRED_OVER_EXPOSURE_MAX = 1.5
AGING_PRED_YOY_MIN = 0.20
# 验证表始终输出 α=1 / run-rate 对照列（不改部署）
WRITE_CONTRAST_COLS = True

OUTPUT = Path(__file__).resolve().parent / (
    f"{MODEL}_{CONFIG}_联合MLE_"
    f"{'分布计数选优' if DIST_SELECT_BY_COUNT else 'BIC路径'}"
    f"_强衰减_老化α1_FIT{FIT_CUTOFF}.xlsx"
)


def _window_year(label: str) -> int:
    return int(str(label)[:4])


def deviation_rate(predicted, actual) -> float | None:
    if predicted is None or actual in (None, 0) or (
        isinstance(predicted, float) and math.isnan(predicted)
    ):
        return None
    return (float(predicted) - float(actual)) / float(actual)


def exposure_hours(exp: YearExposure) -> float:
    """窗口暴露小时合计（台×小时×BOM），与偏差诊断口径一致。"""
    if exp.start_hours.size == 0:
        return 0.0
    delta = np.clip(
        np.asarray(exp.end_hours, dtype=float)
        - np.asarray(exp.start_hours, dtype=float),
        0.0,
        None,
    )
    return float(exp.bom_quantity) * float(np.sum(delta))


def detect_count_pulse(
    tune_exps: list[YearExposure],
) -> tuple[bool, int | None, str]:
    """
    调参末年相对前几年是否为计数脉冲。
    返回 (是否脉冲, 脉冲年, 说明)。
    """
    if len(tune_exps) < 2:
        return False, None, ""
    ordered = sorted(tune_exps, key=lambda e: int(e.year))
    last = ordered[-1]
    prior = [float(e.actual) for e in ordered[:-1]]
    last_a = float(last.actual)
    if last_a < PULSE_MIN_LAST:
        return False, None, ""
    med = float(np.median(prior))
    thresh = max(med * PULSE_RATIO, med + PULSE_MIN_ABS_JUMP)
    if last_a >= thresh:
        msg = (
            f"脉冲年{last.label}: 实际={last_a:.0f} ≥ "
            f"max({PULSE_RATIO:g}×前中位{med:.1f}, 中位+{PULSE_MIN_ABS_JUMP:g})"
            f"={thresh:.1f}"
        )
        return True, int(last.year), msg
    return False, None, ""


def steady_run_rate_predict(
    tune_exps: list[YearExposure],
    target: YearExposure,
    *,
    pulse_year: int | None = None,
) -> float | None:
    """
    稳态 run-rate 对照：用调参窗非脉冲年的故障率中位 × 目标窗暴露。
    无可用年则退回全部调参年中位率。
    """
    eh_t = exposure_hours(target)
    if eh_t <= 0:
        return None
    rates: list[float] = []
    for exp in tune_exps:
        if pulse_year is not None and int(exp.year) == int(pulse_year):
            continue
        eh = exposure_hours(exp)
        if eh <= 0:
            continue
        rates.append(float(exp.actual) / eh)
    if not rates:
        for exp in tune_exps:
            eh = exposure_hours(exp)
            if eh > 0:
                rates.append(float(exp.actual) / eh)
    if not rates:
        return None
    return float(np.median(rates) * eh_t)


def aging_overshoot(
    dist_name: str,
    theta: np.ndarray,
    alpha: float,
    tune_last: YearExposure,
    val_exp: YearExposure,
) -> tuple[bool, str]:
    """
    模型预测同比涨幅是否远超暴露涨幅（不看验证年实际）。
    """
    p0 = predict_exposure(dist_name, theta, tune_last, alpha)
    p1 = predict_exposure(dist_name, theta, val_exp, alpha)
    e0 = exposure_hours(tune_last)
    e1 = exposure_hours(val_exp)
    if p0 <= 1e-9 or e0 <= 1e-9:
        return False, ""
    pred_g = float(p1) / float(p0)
    exp_g = float(e1) / float(e0)
    pred_yoy = pred_g - 1.0
    if pred_yoy < AGING_PRED_YOY_MIN:
        return False, ""
    ratio = pred_g / max(exp_g, 1e-9)
    if ratio > AGING_PRED_OVER_EXPOSURE_MAX:
        msg = (
            f"老化外推: 预测×{pred_g:.2f} / 暴露×{exp_g:.2f} = {ratio:.2f} "
            f"> {AGING_PRED_OVER_EXPOSURE_MAX:g}（{tune_last.label}→{val_exp.label}）"
        )
        return True, msg
    return False, ""


def _tune_wape(
    dist_name: str,
    theta: np.ndarray,
    alpha: float,
    exposures: list,
    *,
    year_decay: float = YEAR_DECAY,
    pulse_year: int | None = None,
    pulse_weight: float = PULSE_TUNE_WEIGHT,
) -> float | None:
    """调参窗加权 WAPE；脉冲年可额外降权。无实际故障时返回 None。"""
    if not exposures:
        return None
    ref_year = max(int(exp.year) for exp in exposures)
    num = 0.0
    den = 0.0
    for exp in exposures:
        w = year_weight(exp.year, ref_year=ref_year, decay=year_decay)
        if pulse_year is not None and int(exp.year) == int(pulse_year):
            w *= float(pulse_weight)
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
    tune_exps: list,
    *,
    pulse_year: int | None = None,
) -> tuple[str, np.ndarray, float, float | None]:
    """在四列方案中按调参 WAPE 选部署（不看验证年实际）。"""
    cands = [
        ("θ0+α1", theta0, 1.0),
        ("θ0+薄α", theta0, float(a0)),
        ("θ联合+α1", theta_joint, 1.0),
        ("θ联合+薄α", theta_joint, float(aj)),
    ]
    # 去重：薄α已是1时与α1合并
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
        w = _tune_wape(
            dist_name, th, al, tune_exps, pulse_year=pulse_year
        )
        if w is None:
            continue
        scored.append((w, name, th, al))
    if not scored:
        return "θ联合+薄α", theta_joint, float(aj), None
    scored.sort(key=lambda x: x[0])
    w, name, th, al = scored[0]
    return name, th, al, w


def apply_aging_alpha1_after_select(
    ev: DistEval,
    tune_exps: list[YearExposure],
    val_exps: list[YearExposure],
) -> bool:
    """
    在 BIC/计数选优完成之后调用：老化外推命中且 α>1 → 只改 α=1。
    不重选分布、不回头改调参 WAPE 排序；返回是否发生了改写。
    """
    if not APPLY_AGING_ALPHA1_AFTER_SELECT:
        return False
    if not tune_exps or not val_exps:
        return False
    if abs(float(ev.alpha_deploy) - 1.0) <= 1e-12:
        return False
    tune_last = max(tune_exps, key=lambda e: int(e.year))
    over, aging_msg = aging_overshoot(
        ev.dist_name,
        ev.theta_deploy,
        float(ev.alpha_deploy),
        tune_last,
        val_exps[0],
    )
    if not over:
        return False
    old_a = float(ev.alpha_deploy)
    if "联合" in str(ev.deploy_name):
        ev.deploy_name = "θ联合+α1"
        ev.theta_deploy = ev.theta_joint
    else:
        ev.deploy_name = "θ0+α1"
        ev.theta_deploy = ev.theta0
    ev.alpha_deploy = 1.0
    tip = f"选型后老化α→1(原α={old_a:g})←{aging_msg}"
    ev.gate_msg = f"{ev.gate_msg}；{tip}" if ev.gate_msg else tip
    # 仅更新报告用 WAPE，不参与已完成的计数选优排序
    ev.deploy_wape = _tune_wape(
        ev.dist_name, ev.theta_deploy, 1.0, tune_exps
    )
    return True


def apply_deploy_gates(
    dist_name: str,
    deploy_name: str,
    theta_deploy: np.ndarray,
    alpha_deploy: float,
    theta0: np.ndarray,
    theta_joint: np.ndarray,
    tune_exps: list[YearExposure],
    val_exps: list[YearExposure],
    *,
    pulse: bool,
    pulse_year: int | None,
    pulse_msg: str,
) -> tuple[str, np.ndarray, float, float | None, str]:
    """
    可选门控：脉冲禁止α>1；老化外推过猛强制α=1。
    默认关闭（ENABLE_*_GATE=False），只记录诊断说明、不改部署。
    """
    notes: list[str] = []
    name, th, al = deploy_name, theta_deploy, float(alpha_deploy)
    if ENABLE_PULSE_GATE and pulse and al > 1.0 + 1e-12:
        al = 1.0
        if "联合" in name:
            name, th = "θ联合+α1", theta_joint
        else:
            name, th = "θ0+α1", theta0
        notes.append(f"脉冲门控禁α>1←{pulse_msg}")
    elif pulse and pulse_msg and al > 1.0 + 1e-12:
        notes.append(f"诊断:末年跳变但未禁α（门控关）←{pulse_msg}")
    if (
        ENABLE_AGING_GATE
        and val_exps
        and tune_exps
        and abs(al - 1.0) > 1e-12
    ):
        tune_last = max(tune_exps, key=lambda e: int(e.year))
        over, aging_msg = aging_overshoot(
            dist_name, th, al, tune_last, val_exps[0]
        )
        if over:
            al = 1.0
            if "联合" in name:
                name, th = "θ联合+α1", theta_joint
            else:
                name, th = "θ0+α1", theta0
            notes.append(f"老化门控强制α=1←{aging_msg}")
    elif val_exps and tune_exps and abs(al - 1.0) > 1e-12:
        tune_last = max(tune_exps, key=lambda e: int(e.year))
        over, aging_msg = aging_overshoot(
            dist_name, th, al, tune_last, val_exps[0]
        )
        if over:
            notes.append(f"诊断:老化外推偏猛但未改α（门控关）←{aging_msg}")
    wape_pulse_year = pulse_year if ENABLE_PULSE_GATE else None
    wape = _tune_wape(
        dist_name, th, al, tune_exps, pulse_year=wape_pulse_year
    )
    return name, th, al, wape, "；".join(notes)


async def count_window_failures(part: str, start: str, end: str) -> int:
    """窗口内实际故障条数；口径与风险缩放网格脚本一致（discovery_date=fault_date）。"""
    async with async_db_session() as db:
        where_list = [
            FailureModel.product_model == MODEL,
            FailureModel.fault_material_code == part,
            FailureModel.is_zero_distance == 0,
            FailureModel.manufacturing_date.isnot(None),
            FailureModel.discovery_date >= start,
            FailureModel.discovery_date <= end,
        ]
        apply_product_config_code_filter(
            where_list, FailureModel.product_config_code, CONFIG
        )
        count = await db.scalar(
            select(func.count()).select_from(FailureModel).where(*where_list)
        )
        return int(count or 0)


async def load_part_names(parts: list[str]) -> dict[str, str]:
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
    part: str,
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


def predict_exposure(
    distribution: str,
    theta: np.ndarray,
    exp: YearExposure,
    alpha: float = 1.0,
) -> float:
    return expected_count_with_alpha(distribution, theta, exp, alpha)


def _curve_bic_key(curve: PartCurveResult) -> float:
    b = curve.bic
    if b is None or (isinstance(b, float) and math.isnan(b)):
        return 1e300
    return float(b)


def select_candidate_curves(
    curves: list[PartCurveResult],
    *,
    top_n: int,
) -> list[PartCurveResult]:
    """按寿命 BIC 取前 N 个联合 MLE 可支持的分布（去重）。"""
    supported: list[PartCurveResult] = []
    seen: set[str] = set()
    for c in sorted(curves, key=_curve_bic_key):
        name = str(c.distribution).strip()
        if name not in FREE_PARAM_FIELDS or name in seen:
            continue
        try:
            theta_from_curve(c)
        except Exception:  # noqa: BLE001
            continue
        seen.add(name)
        supported.append(c)
        if len(supported) >= int(top_n):
            break
    return supported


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
class DistEval:
    seed_distribution: str
    seed_bic: float | None
    is_bic_seed: bool
    result: JointMleResult
    dist_name: str
    theta0: np.ndarray
    theta_joint: np.ndarray
    a0: float
    aj: float
    deploy_name: str
    theta_deploy: np.ndarray
    alpha_deploy: float
    deploy_wape: float | None
    alpha0_msg: str
    alphaj_msg: str
    pulse: bool = False
    pulse_year: int | None = None
    gate_msg: str = ""


def eval_one_distribution(
    curve: PartCurveResult,
    curves: list[PartCurveResult],
    *,
    failures: np.ndarray,
    suspensions: np.ndarray,
    tune_exps: list[YearExposure],
    val_exps: list[YearExposure],
    is_bic_seed: bool,
    pulse: bool = False,
    pulse_year: int | None = None,
    pulse_msg: str = "",
) -> DistEval:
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
    # 仅当 ENABLE_PULSE_GATE 时夹薄α上界；否则与强衰减最优版一致
    gate_pulse = bool(pulse and ENABLE_PULSE_GATE)
    alpha_search_max = (
        min(float(ALPHA_SEARCH_MAX), 1.0) if gate_pulse else float(ALPHA_SEARCH_MAX)
    )
    alpha_safe_max = (
        min(float(ALPHA_SAFE_MAX), 1.0) if gate_pulse else float(ALPHA_SAFE_MAX)
    )
    alpha0 = select_thin_alpha(
        dist_name,
        theta0,
        tune_exps,
        year_decay=YEAR_DECAY,
        alpha_max=alpha_search_max,
        safe_min=ALPHA_SAFE_MIN,
        safe_max=alpha_safe_max,
        improve_rel=ALPHA_IMPROVE_REL,
    )
    alpha_j = select_thin_alpha(
        dist_name,
        theta_joint,
        tune_exps,
        year_decay=YEAR_DECAY,
        alpha_max=alpha_search_max,
        safe_min=ALPHA_SAFE_MIN,
        safe_max=alpha_safe_max,
        improve_rel=ALPHA_IMPROVE_REL,
    )
    a0 = float(alpha0.alpha_online)
    aj = float(alpha_j.alpha_online)
    if gate_pulse:
        a0 = min(a0, 1.0)
        aj = min(aj, 1.0)
    deploy_name, theta_deploy, alpha_deploy, deploy_wape = pick_deploy_by_tune(
        dist_name,
        theta0,
        theta_joint,
        a0,
        aj,
        tune_exps,
        pulse_year=pulse_year if ENABLE_PULSE_GATE else None,
    )
    deploy_name, theta_deploy, alpha_deploy, deploy_wape, gate_msg = apply_deploy_gates(
        dist_name,
        deploy_name,
        theta_deploy,
        alpha_deploy,
        theta0,
        theta_joint,
        tune_exps,
        val_exps,
        pulse=pulse,
        pulse_year=pulse_year,
        pulse_msg=pulse_msg,
    )
    a0_msg = alpha0.message
    aj_msg = alpha_j.message
    if gate_pulse and pulse_msg:
        tip = f"脉冲门控α≤1←{pulse_msg}"
        a0_msg = f"{a0_msg}；{tip}" if a0_msg else tip
        aj_msg = f"{aj_msg}；{tip}" if aj_msg else tip
    return DistEval(
        seed_distribution=str(curve.distribution),
        seed_bic=None if curve.bic is None else float(curve.bic),
        is_bic_seed=is_bic_seed,
        result=result,
        dist_name=dist_name,
        theta0=theta0,
        theta_joint=theta_joint,
        a0=a0,
        aj=aj,
        deploy_name=deploy_name,
        theta_deploy=theta_deploy,
        alpha_deploy=alpha_deploy,
        deploy_wape=deploy_wape,
        alpha0_msg=a0_msg,
        alphaj_msg=aj_msg,
        pulse=pulse,
        pulse_year=pulse_year,
        gate_msg=gate_msg,
    )


def _summary_from_eval(
    part: str,
    part_name: str,
    ev: DistEval,
    *,
    path_label: str,
    count_best: bool,
) -> dict:
    r = ev.result
    life_worsen = (
        (r.life_ll_theta0 - r.life_ll_theta_star)
        / max(abs(r.life_ll_theta0), 1e-9)
        if r.life_ll_theta_star is not None
        else None
    )
    return {
        "型号": MODEL,
        "派生码": CONFIG,
        "物料编码": part,
        "部件名称": part_name,
        "路径": path_label,
        "是否BIC种子": "是" if ev.is_bic_seed else "否",
        "是否计数选优": "是" if count_best else "否",
        "拟合截止": FIT_CUTOFF,
        "计数调参年": "、".join(w[0] for w in COUNT_TUNE_WINDOWS),
        "种子分布": ev.seed_distribution,
        "种子BIC": ev.seed_bic,
        "联合分布": ev.dist_name,
        "是否3P降2P": "是" if r.downgraded_from_3p else "否",
        "是否优化成功": "是" if r.success else "否",
        "是否采用联合θ": "是" if r.adopted else "否",
        "κ": r.kappa,
        "调参WAPE_θ0": r.tune_wape_theta0,
        "调参WAPE_θopt": r.tune_wape_theta_star,
        "ℓ_life_θ0": r.life_ll_theta0,
        "ℓ_life_θopt": r.life_ll_theta_star,
        "ℓ_life恶化比例": life_worsen,
        "θ0": str(theta_to_param_dict(ev.dist_name, ev.theta0)),
        "θ联合部署": str(theta_to_param_dict(ev.dist_name, ev.theta_joint)),
        "α_θ0": ev.a0,
        "α_θ0说明": ev.alpha0_msg,
        "α_θ联合": ev.aj,
        "α_θ联合说明": ev.alphaj_msg,
        "推荐部署": ev.deploy_name,
        "推荐α": ev.alpha_deploy,
        "推荐调参WAPE": ev.deploy_wape,
        "是否脉冲年": "是" if ev.pulse else "否",
        "门控说明": ev.gate_msg,
        "联合说明": r.message,
    }


async def run_one_part(
    part: str,
    *,
    hours_per_day: float,
    online_by_product: dict,
    part_name: str,
) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    print(f"\n==== 联合MLE试点 {part} {part_name} ====", flush=True)

    curves = await part_forecast_service.fit_curves(
        PartFitCurvesParam(
            model=MODEL,
            part=part,
            product_config_code=CONFIG,
            input_date=FIT_CUTOFF,
        )
    )
    bic_curve = part_forecast_service.select_curve(curves)
    print(
        f"  BIC最优分布={bic_curve.distribution} "
        f"logL={bic_curve.log_likelihood} BIC={bic_curve.bic}",
        flush=True,
    )

    tags = await part_strategy_service.part_tag_process(
        MODEL, part, FIT_CUTOFF, product_config_code=CONFIG
    )
    failures, suspensions = split_tags_to_life_samples(tags)
    print(
        f"  寿命样本: failure={failures.size} suspension={suspensions.size}",
        flush=True,
    )

    bom = float(await part_forecast_service._bom_quantity(MODEL, CONFIG, part))
    tune_exps = await build_year_exposures(
        part,
        COUNT_TUNE_WINDOWS,
        hours_per_day=hours_per_day,
        online_by_product=online_by_product,
        bom_quantity=bom,
    )
    report_exps = await build_year_exposures(
        part,
        REPORT_TUNE_WINDOWS,
        hours_per_day=hours_per_day,
        online_by_product=online_by_product,
        bom_quantity=bom,
    )
    val_exps = await build_year_exposures(
        part,
        VALIDATE_WINDOWS,
        hours_per_day=hours_per_day,
        online_by_product=online_by_product,
        bom_quantity=bom,
    )
    pulse, pulse_year, pulse_msg = detect_count_pulse(tune_exps)
    if pulse:
        if ENABLE_PULSE_GATE:
            print(f"  !! {pulse_msg}；门控开→薄α≤1", flush=True)
        else:
            print(f"  !! 诊断跳变（门控关，不改部署）: {pulse_msg}", flush=True)

    if DIST_SELECT_BY_COUNT:
        candidates = select_candidate_curves(curves, top_n=DIST_CANDIDATE_TOP_N)
        # 确保 BIC 最优在候选内
        if not any(
            str(c.distribution) == str(bic_curve.distribution) for c in candidates
        ):
            try:
                theta_from_curve(bic_curve)
                candidates = [bic_curve, *candidates][:DIST_CANDIDATE_TOP_N]
            except Exception:  # noqa: BLE001
                pass
    else:
        # 重选分布前：只评估寿命 BIC 冠军
        candidates = [bic_curve]
    print(
        f"  分布候选({len(candidates)}"
        f"{'' if DIST_SELECT_BY_COUNT else ', 仅BIC'}): "
        + ", ".join(f"{c.distribution}(BIC={c.bic})" for c in candidates),
        flush=True,
    )

    evals: list[DistEval] = []
    for c in candidates:
        is_bic = str(c.distribution) == str(bic_curve.distribution)
        print(f"  -- 评估种子分布 {c.distribution} bic={c.bic} --", flush=True)
        try:
            ev = eval_one_distribution(
                c,
                curves,
                failures=failures,
                suspensions=suspensions,
                tune_exps=tune_exps,
                val_exps=val_exps,
                is_bic_seed=is_bic,
                pulse=pulse,
                pulse_year=pulse_year,
                pulse_msg=pulse_msg,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  跳过 {c.distribution}: {exc}", flush=True)
            continue
        gate_tip = f" | gate={ev.gate_msg}" if ev.gate_msg else ""
        print(
            f"  结果 dist={ev.dist_name} adopted={ev.result.adopted} "
            f"deploy={ev.deploy_name} α={ev.alpha_deploy} "
            f"tuneWAPE={ev.deploy_wape} "
            f"msg={ev.result.message[:100]}{gate_tip}",
            flush=True,
        )
        evals.append(ev)

    if not evals:
        raise RuntimeError(f"{part} 无可用分布评估结果")

    bic_ev = next((e for e in evals if e.is_bic_seed), evals[0])
    if DIST_SELECT_BY_COUNT:
        countable = [e for e in evals if e.deploy_wape is not None]
        count_ev = min(
            countable or evals,
            key=lambda e: (
                float(e.deploy_wape if e.deploy_wape is not None else 1e300),
                0 if e.result.adopted else 1,
                e.seed_bic if e.seed_bic is not None else 1e300,
            ),
        )
    else:
        count_ev = bic_ev

    print(
        f"  >>> BIC路径: seed={bic_ev.seed_distribution} → {bic_ev.dist_name} "
        f"{bic_ev.deploy_name} WAPE={bic_ev.deploy_wape}",
        flush=True,
    )
    print(
        f"  >>> 计数选优: seed={count_ev.seed_distribution} → {count_ev.dist_name} "
        f"{count_ev.deploy_name} WAPE={count_ev.deploy_wape}",
        flush=True,
    )

    # 选型已完成：再对终选路径做老化α→1（不回头重选分布）
    touched = set()
    for label, ev in (("BIC路径", bic_ev), ("计数选优", count_ev)):
        if id(ev) in touched:
            continue
        touched.add(id(ev))
        if apply_aging_alpha1_after_select(ev, tune_exps, val_exps):
            print(
                f"  >>> {label}老化后处理: {ev.deploy_name} α={ev.alpha_deploy} "
                f"| {ev.gate_msg}",
                flush=True,
            )

    dist_rows: list[dict] = []
    for ev in evals:
        # 验证年只记录、不参与选型
        val_devs = []
        for exp in val_exps:
            pred = predict_exposure(
                ev.dist_name, ev.theta_deploy, exp, ev.alpha_deploy
            )
            val_devs.append(deviation_rate(pred, exp.actual))
        dist_rows.append(
            {
                "物料编码": part,
                "部件名称": part_name,
                "种子分布": ev.seed_distribution,
                "种子BIC": ev.seed_bic,
                "是否BIC种子": "是" if ev.is_bic_seed else "否",
                "是否计数选优": "是" if ev is count_ev else "否",
                "联合分布": ev.dist_name,
                "是否采用联合θ": "是" if ev.result.adopted else "否",
                "是否3P降2P": "是" if ev.result.downgraded_from_3p else "否",
                "推荐部署": ev.deploy_name,
                "推荐α": ev.alpha_deploy,
                "推荐调参WAPE": ev.deploy_wape,
                "验证偏差_推荐": val_devs[0] if val_devs else None,
                "是否脉冲年": "是" if ev.pulse else "否",
                "门控说明": ev.gate_msg,
                "κ": ev.result.kappa,
                "联合说明": ev.result.message,
            }
        )

    summaries = [
        _summary_from_eval(
            part, part_name, bic_ev, path_label="A_寿命BIC", count_best=bic_ev is count_ev
        ),
        _summary_from_eval(
            part,
            part_name,
            count_ev,
            path_label="B_计数选分布",
            count_best=True,
        ),
    ]

    # 调参/验证主表：并列 BIC 路径与计数选优
    count_labels = {e.label for e in tune_exps}
    tune_rows: list[dict] = []
    for exp in report_exps:
        role = "计数调参" if exp.label in count_labels else "仅展示"
        p_bic = predict_exposure(
            bic_ev.dist_name, bic_ev.theta_deploy, exp, bic_ev.alpha_deploy
        )
        p_cnt = predict_exposure(
            count_ev.dist_name, count_ev.theta_deploy, exp, count_ev.alpha_deploy
        )
        tune_rows.append(
            {
                "物料编码": part,
                "角色": role,
                "窗口": exp.label,
                "实际故障次数": exp.actual,
                "BIC路径分布": bic_ev.dist_name,
                "BIC路径预测": p_bic,
                "计数选优分布": count_ev.dist_name,
                "计数选优预测": p_cnt,
                "偏差_BIC路径": deviation_rate(p_bic, exp.actual),
                "偏差_计数选优": deviation_rate(p_cnt, exp.actual),
            }
        )

    val_rows: list[dict] = []
    for exp in val_exps:
        p_bic = predict_exposure(
            bic_ev.dist_name, bic_ev.theta_deploy, exp, bic_ev.alpha_deploy
        )
        p_cnt = predict_exposure(
            count_ev.dist_name, count_ev.theta_deploy, exp, count_ev.alpha_deploy
        )
        row = {
            "物料编码": part,
            "部件名称": part_name,
            "角色": "验证",
            "窗口": exp.label,
            "实际故障次数": exp.actual,
            "BIC种子分布": bic_ev.seed_distribution,
            "BIC路径分布": bic_ev.dist_name,
            "BIC路径方案": bic_ev.deploy_name,
            "BIC路径α": bic_ev.alpha_deploy,
            "BIC路径预测": p_bic,
            "偏差_BIC路径": deviation_rate(p_bic, exp.actual),
            "计数选优种子": count_ev.seed_distribution,
            "计数选优分布": count_ev.dist_name,
            "计数选优方案": count_ev.deploy_name,
            "计数选优α": count_ev.alpha_deploy,
            "计数选优预测": p_cnt,
            "偏差_计数选优": deviation_rate(p_cnt, exp.actual),
            "是否脉冲年": "是" if pulse else "否",
            "BIC门控": bic_ev.gate_msg,
            "计数选优门控": count_ev.gate_msg,
            "两路径是否同分布": (
                "是" if bic_ev.dist_name == count_ev.dist_name else "否"
            ),
        }
        if WRITE_CONTRAST_COLS:
            p_bic_a1 = predict_exposure(
                bic_ev.dist_name, bic_ev.theta_deploy, exp, 1.0
            )
            p_cnt_a1 = predict_exposure(
                count_ev.dist_name, count_ev.theta_deploy, exp, 1.0
            )
            p_run = steady_run_rate_predict(
                tune_exps, exp, pulse_year=pulse_year
            )
            row.update(
                {
                    "BIC对照_α1预测": p_bic_a1,
                    "偏差_BIC对照_α1": deviation_rate(p_bic_a1, exp.actual),
                    "计数对照_α1预测": p_cnt_a1,
                    "偏差_计数对照_α1": deviation_rate(p_cnt_a1, exp.actual),
                    "稳态run-rate预测": p_run,
                    "偏差_稳态run-rate": deviation_rate(p_run, exp.actual),
                }
            )
        else:
            p_bic_a1 = None
            p_run = None
        val_rows.append(row)
        extra = ""
        if WRITE_CONTRAST_COLS and p_bic_a1 is not None:
            extra = (
                f" | α1={p_bic_a1:.2f} | run-rate="
                f"{p_run if p_run is None else round(p_run, 2)}"
            )
        print(
            f"  验证{exp.label}: 实际={exp.actual} | "
            f"BIC[{bic_ev.dist_name}/{bic_ev.deploy_name}/α={bic_ev.alpha_deploy}]="
            f"{p_bic:.2f}({deviation_rate(p_bic, exp.actual)}){extra} | "
            f"计数选[{count_ev.dist_name}/{count_ev.deploy_name}]="
            f"{p_cnt:.2f}({deviation_rate(p_cnt, exp.actual)})",
            flush=True,
        )

    return summaries, dist_rows, tune_rows, val_rows


async def main() -> None:
    clear_risk_alpha()
    if CENSOR_SAMPLE_ENABLED:
        raise RuntimeError("请关闭 CENSOR_SAMPLE_ENABLED 后再跑联合 MLE")
    if is_exposure_calibration_active():
        raise RuntimeError("请关闭暴露校准后再跑联合 MLE")

    enable_joint_mle()
    print(
        f"联合MLE试点 MODEL={MODEL} CONFIG={CONFIG} FIT={FIT_CUTOFF} "
        f"decay={YEAR_DECAY} parts={PARTS}",
        flush=True,
    )

    hours_per_day = await part_forecast_service._hours_per_day(MODEL, CONFIG)
    online_by_product = await part_forecast_service._product_online_dates1(MODEL, CONFIG)
    part_names = await load_part_names(PARTS)

    summaries: list[dict] = []
    all_dist: list[dict] = []
    all_tune: list[dict] = []
    all_val: list[dict] = []

    for part in PARTS:
        try:
            srows, drows, trows, vrows = await run_one_part(
                part,
                hours_per_day=hours_per_day,
                online_by_product=online_by_product,
                part_name=part_names.get(part, ""),
            )
            summaries.extend(srows)
            all_dist.extend(drows)
            all_tune.extend(trows)
            all_val.extend(vrows)
        except Exception as exc:  # noqa: BLE001
            print(f"失败 {part}: {getattr(exc, 'msg', exc)}", flush=True)
            traceback.print_exc()
            summaries.append(
                {
                    "型号": MODEL,
                    "派生码": CONFIG,
                    "物料编码": part,
                    "部件名称": part_names.get(part, ""),
                    "是否优化成功": "否",
                    "是否采用联合θ": "否",
                    "说明": str(getattr(exc, "msg", exc)),
                }
            )

    guide = pd.DataFrame(
        [
            {
                "项": "隔离",
                "说明": (
                    "JOINT_MLE 独立包；优化时 RISK_SCALE=none；"
                    "薄α在包内本地算F_cal，不打开主链路风险开关"
                ),
            },
            {
                "项": "路径A_寿命BIC",
                "说明": "Fit_Everything 寿命BIC最优分布上：联合θ + 薄α + 调参四列选部署",
            },
            {
                "项": "路径B_计数选分布",
                "说明": (
                    f"对池内BIC最优前{DIST_CANDIDATE_TOP_N}个可支持分布逐个评估；"
                    "按调参窗推荐WAPE选分布（验证年不参与选型）"
                ),
            },
            {
                "项": "联合θ",
                "说明": (
                    f"调参年={','.join(w[0] for w in COUNT_TUNE_WINDOWS)}；"
                    f"year_decay={YEAR_DECAY}；κ倍率={KAPPA_MULTS}；"
                    f"ℓ_life恶化≤{MAX_LIFE_WORSEN_REL:.0%}；gamma≤{GAMMA_MAX}"
                ),
            },
            {
                "项": "薄α",
                "说明": (
                    f"搜索≤{ALPHA_SEARCH_MAX}，安全带[{ALPHA_SAFE_MIN},{ALPHA_SAFE_MAX}]，"
                    f"改善≥{ALPHA_IMPROVE_REL:.0%}"
                ),
            },
            {
                "项": "脉冲/评估期内老化门控",
                "说明": (
                    f"ENABLE_PULSE_GATE={ENABLE_PULSE_GATE} "
                    f"ENABLE_AGING_GATE={ENABLE_AGING_GATE}；"
                    "默认关，避免改α干扰计数选优WAPE排序"
                ),
            },
            {
                "项": "选型后老化α→1",
                "说明": (
                    f"APPLY_AGING_ALPHA1_AFTER_SELECT="
                    f"{APPLY_AGING_ALPHA1_AFTER_SELECT}；"
                    "BIC/计数选优完成后再判："
                    f"预测增长/暴露增长>{AGING_PRED_OVER_EXPOSURE_MAX:g}且"
                    f"预测同比≥{AGING_PRED_YOY_MIN:.0%}且α>1→只改α=1；"
                    "不重选分布、不看验证实际"
                ),
            },
            {
                "项": "对照列",
                "说明": (
                    f"WRITE_CONTRAST_COLS={WRITE_CONTRAST_COLS}；"
                    "α=1与稳态run-rate仅对照，不改部署"
                ),
            },
        ]
    )

    with pd.ExcelWriter(OUTPUT, engine="openpyxl") as writer:
        guide.to_excel(writer, sheet_name="阅读说明", index=False)
        pd.DataFrame(all_dist).to_excel(writer, sheet_name="分布对照", index=False)
        pd.DataFrame(summaries).to_excel(writer, sheet_name="参数对照", index=False)
        pd.DataFrame(all_tune).to_excel(writer, sheet_name="调参逐年", index=False)
        val_df = pd.DataFrame(all_val)
        val_df.to_excel(writer, sheet_name="验证对照", index=False)
        if len(val_df):
            sheet = writer.sheets["验证对照"]
            for col_name in (
                "偏差_BIC路径",
                "偏差_BIC对照_α1",
                "偏差_计数选优",
                "偏差_计数对照_α1",
                "偏差_稳态run-rate",
            ):
                if col_name not in val_df.columns:
                    continue
                col = val_df.columns.get_loc(col_name) + 1
                letter = get_column_letter(col)
                for row_idx in range(2, len(val_df) + 2):
                    sheet[f"{letter}{row_idx}"].number_format = "0.00%"
        if all_dist:
            ddf = pd.DataFrame(all_dist)
            sheet_d = writer.sheets["分布对照"]
            if "验证偏差_推荐" in ddf.columns:
                col = ddf.columns.get_loc("验证偏差_推荐") + 1
                letter = get_column_letter(col)
                for row_idx in range(2, len(ddf) + 2):
                    sheet_d[f"{letter}{row_idx}"].number_format = "0.00%"

    print(f"\n完成 {OUTPUT}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
