#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
薄 α 校准（仅作用于预测 CDF，不改 θ）。

F_cal = 1-(1-F)^α，在联合 MLE 包内本地计算，不打开 RISK_SCALE_MODE，
以保持与主链路风险缩放实验的隔离（试点对照用）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from backend.app.fit_aaron.service.joint_mle.count_likelihood import (
    YearExposure,
    year_weight,
)
from backend.app.fit_aaron.service.joint_mle.distributions import (
    build_distribution,
    cdf_at,
)


@dataclass
class ThinAlphaResult:
    alpha_star: float
    alpha_online: float
    adopted: bool
    tune_nll_star: float | None
    tune_nll_one: float | None
    message: str


def _apply_risk_cdf(raw: np.ndarray, alpha: float) -> np.ndarray:
    a = float(alpha)
    f = np.clip(np.asarray(raw, dtype=float), 0.0, 1.0)
    if abs(a - 1.0) < 1e-12:
        return f
    return 1.0 - np.power(np.clip(1.0 - f, 0.0, 1.0), a)


def expected_count_with_alpha(
    distribution: str,
    theta: np.ndarray,
    exposure: YearExposure,
    alpha: float,
) -> float:
    if exposure.start_hours.size == 0:
        return 0.0
    dist = build_distribution(distribution, theta)
    start_f = _apply_risk_cdf(cdf_at(dist, exposure.start_hours), alpha)
    end_f = _apply_risk_cdf(cdf_at(dist, exposure.end_hours), alpha)
    delta = np.clip(end_f - start_f, 0.0, None)
    return float(exposure.bom_quantity) * float(np.sum(delta))


def weighted_poisson_nll(
    distribution: str,
    theta: np.ndarray,
    exposures: list[YearExposure],
    alpha: float,
    *,
    year_decay: float,
) -> float:
    if not exposures:
        return 0.0
    ref_year = max(e.year for e in exposures)
    nll = 0.0
    for exp in exposures:
        w = year_weight(exp.year, ref_year=ref_year, decay=year_decay)
        lam = max(
            expected_count_with_alpha(distribution, theta, exp, alpha),
            1e-12,
        )
        y = float(exp.actual)
        nll += w * (lam - y * math.log(lam))
    return float(nll)


def select_thin_alpha(
    distribution: str,
    theta: np.ndarray,
    exposures: list[YearExposure],
    *,
    year_decay: float = 0.5,
    alpha_min: float = 0.5,
    alpha_max: float = 2.0,
    alpha_step: float = 0.1,
    safe_min: float = 0.7,
    safe_max: float = 1.5,
    improve_rel: float = 0.02,
    enable_clip: bool = True,
) -> ThinAlphaResult:
    """
    调参窗上按加权 Poisson NLL 选 α*；超界可夹紧后再复核相对 α=1 的改善。
    """
    alphas = []
    x = float(alpha_min)
    while x <= alpha_max + 1e-9:
        alphas.append(round(x, 6))
        x += float(alpha_step)
    if 1.0 not in alphas:
        alphas.append(1.0)
        alphas = sorted(set(alphas))

    scores = {
        a: weighted_poisson_nll(
            distribution, theta, exposures, a, year_decay=year_decay
        )
        for a in alphas
    }
    a_star = min(scores.keys(), key=lambda a: scores[a])
    nll_star = scores[a_star]
    nll_one = scores.get(1.0)
    if nll_one is None:
        nll_one = weighted_poisson_nll(
            distribution, theta, exposures, 1.0, year_decay=year_decay
        )

    reasons: list[str] = [f"α*={a_star}"]
    a_cand = float(a_star)
    clipped = False
    if not (safe_min - 1e-12 <= a_cand <= safe_max + 1e-12):
        if enable_clip:
            a_cand = float(min(safe_max, max(safe_min, a_cand)))
            clipped = True
            reasons.append(f"超界夹紧→{a_cand}")
            nll_cand = weighted_poisson_nll(
                distribution, theta, exposures, a_cand, year_decay=year_decay
            )
        else:
            return ThinAlphaResult(
                alpha_star=float(a_star),
                alpha_online=1.0,
                adopted=False,
                tune_nll_star=nll_star,
                tune_nll_one=nll_one,
                message="；".join(reasons + ["超界且夹紧关闭，回退α=1"]),
            )
    else:
        nll_cand = nll_star
        reasons.append(f"在安全带[{safe_min},{safe_max}]")

    # 相对 α=1 改善
    if nll_cand is None or nll_one is None or nll_cand >= nll_one:
        return ThinAlphaResult(
            alpha_star=float(a_star),
            alpha_online=1.0,
            adopted=False,
            tune_nll_star=nll_star,
            tune_nll_one=nll_one,
            message="；".join(reasons + ["候选α未优于α=1，回退α=1"]),
        )
    rel = (nll_one - nll_cand) / max(abs(nll_one), 1e-9)
    if rel < float(improve_rel):
        return ThinAlphaResult(
            alpha_star=float(a_star),
            alpha_online=1.0,
            adopted=False,
            tune_nll_star=nll_star,
            tune_nll_one=nll_one,
            message="；".join(
                reasons + [f"相对改善{rel:.2%}<{improve_rel:.0%}，回退α=1"]
            ),
        )

    flag = "是(夹紧)" if clipped else "是"
    return ThinAlphaResult(
        alpha_star=float(a_star),
        alpha_online=float(a_cand),
        adopted=True,
        tune_nll_star=nll_star,
        tune_nll_one=nll_one,
        message="；".join(reasons + [f"采用α={a_cand}({flag})，相对改善{rel:.2%}"]),
    )
