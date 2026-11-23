#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
年度故障计数似然：时序加权泊松。

λ_y(θ) = BOM * Σ_i [F(tB_i|θ) - F(tA_i|θ)]
ℓ_count = Σ_y w_y (y_y log λ_y - λ_y)
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from backend.app.fit_aaron.service.joint_mle.distributions import (
    build_distribution,
    cdf_at,
)


@dataclass
class YearExposure:
    """单年窗口暴露缓存：只存运行小时，优化时按 θ 重算 CDF。"""

    label: str
    year: int
    actual: float
    bom_quantity: float
    start_hours: np.ndarray
    end_hours: np.ndarray

    @property
    def weight(self) -> float:
        return 1.0  # 权重由外部 year_decay 计算


def year_weight(year: int, *, ref_year: int, decay: float) -> float:
    decay = float(decay)
    if decay >= 1.0 - 1e-12:
        return 1.0
    age = max(0, int(ref_year) - int(year))
    return float(decay) ** age


def expected_count(
    distribution: str,
    theta: np.ndarray,
    exposure: YearExposure,
) -> float:
    """单窗期望故障次数 λ_y(θ)。"""
    if exposure.start_hours.size == 0:
        return 0.0
    dist = build_distribution(distribution, theta)
    start_cdf = cdf_at(dist, exposure.start_hours)
    end_cdf = cdf_at(dist, exposure.end_hours)
    delta = np.clip(end_cdf - start_cdf, 0.0, None)
    return float(exposure.bom_quantity) * float(np.sum(delta))


def count_loglik(
    distribution: str,
    theta: np.ndarray,
    exposures: list[YearExposure],
    *,
    year_decay: float,
    ref_year: int | None = None,
) -> float:
    """加权泊松计数对数似然（不含 log(y!)，与选参无关）。"""
    if not exposures:
        return 0.0
    if ref_year is None:
        ref_year = max(e.year for e in exposures)
    ll = 0.0
    for exp in exposures:
        w = year_weight(exp.year, ref_year=ref_year, decay=year_decay)
        lam = max(expected_count(distribution, theta, exp), 1e-12)
        y = float(exp.actual)
        term = y * math.log(lam) - lam
        if not math.isfinite(term):
            return -1e300
        ll += w * term
    return float(ll)


def predict_by_year(
    distribution: str,
    theta: np.ndarray,
    exposures: list[YearExposure],
) -> dict[str, float]:
    return {
        exp.label: expected_count(distribution, theta, exp) for exp in exposures
    }


def wape_from_predictions(
    preds: dict[str, float],
    exposures: list[YearExposure],
) -> float | None:
    usable = [e for e in exposures if float(e.actual) > 0]
    if not usable:
        return None
    sum_act = sum(float(e.actual) for e in usable)
    sum_abs = sum(abs(float(preds.get(e.label, 0.0)) - float(e.actual)) for e in usable)
    if sum_act <= 0:
        return None
    return sum_abs / sum_act
