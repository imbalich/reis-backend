#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""联合目标优化：L-BFGS-B（log 参数化）+ κ 量级平衡（仅调参窗）。"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from scipy.optimize import minimize

from backend.app.fit_aaron.service.joint_mle.count_likelihood import (
    YearExposure,
    count_loglik,
    predict_by_year,
    wape_from_predictions,
)
from backend.app.fit_aaron.service.joint_mle.distributions import (
    bounds_for_z,
    pack_theta_to_z,
    sanitize_theta_for_opt,
    unpack_z_to_theta,
)
from backend.app.fit_aaron.service.joint_mle.life_likelihood import life_loglik


@dataclass
class OptimizeResult:
    success: bool
    theta: np.ndarray
    kappa: float
    nll_joint: float
    life_ll: float
    count_ll: float
    tune_wape: float | None
    message: str
    n_iter: int
    moved: bool


def joint_nll(
    theta: np.ndarray,
    *,
    distribution: str,
    failures: np.ndarray,
    suspensions: np.ndarray,
    exposures: list[YearExposure],
    kappa: float,
    year_decay: float,
    ref_year: int,
) -> float:
    life = life_loglik(distribution, theta, failures, suspensions)
    count = count_loglik(
        distribution,
        theta,
        exposures,
        year_decay=year_decay,
        ref_year=ref_year,
    )
    val = -(life + float(kappa) * count)
    if not math.isfinite(val):
        return 1e300
    return float(val)


def suggest_kappa0(
    distribution: str,
    theta0: np.ndarray,
    failures: np.ndarray,
    suspensions: np.ndarray,
    exposures: list[YearExposure],
    *,
    year_decay: float,
    ref_year: int,
) -> float:
    life = abs(life_loglik(distribution, theta0, failures, suspensions))
    count = abs(
        count_loglik(
            distribution,
            theta0,
            exposures,
            year_decay=year_decay,
            ref_year=ref_year,
        )
    )
    if count < 1e-12:
        return 1.0
    return float(life / count)


def _theta_moved(theta0: np.ndarray, theta: np.ndarray) -> bool:
    a = np.asarray(theta0, dtype=float)
    b = np.asarray(theta, dtype=float)
    denom = np.maximum(np.abs(a), 1e-9)
    return bool(np.max(np.abs(b - a) / denom) > 1e-4)


def _run_one(
    theta0: np.ndarray,
    *,
    distribution: str,
    failures: np.ndarray,
    suspensions: np.ndarray,
    exposures: list[YearExposure],
    kappa: float,
    year_decay: float,
    ref_year: int,
    gamma_max: float | None,
    theta_start: np.ndarray | None = None,
    start_note: str = "",
) -> OptimizeResult:
    theta0 = np.asarray(theta0, dtype=float)
    # theta_start：优化起点（可为矩估计）；moved 仍相对 BIC/曲线 θ0 判定
    start = (
        np.asarray(theta_start, dtype=float)
        if theta_start is not None
        else theta0.copy()
    )
    z0 = pack_theta_to_z(distribution, start)
    bounds = bounds_for_z(distribution, start, gamma_max=gamma_max)
    for i, (lo, hi) in enumerate(bounds):
        z0[i] = float(np.clip(z0[i], lo, hi))

    def _obj(z: np.ndarray) -> float:
        theta = unpack_z_to_theta(distribution, z)
        return joint_nll(
            theta,
            distribution=distribution,
            failures=failures,
            suspensions=suspensions,
            exposures=exposures,
            kappa=kappa,
            year_decay=year_decay,
            ref_year=ref_year,
        )

    res = minimize(
        _obj,
        z0,
        method="L-BFGS-B",
        bounds=bounds,
        options={"maxiter": 400, "ftol": 1e-10, "gtol": 1e-8},
    )
    theta = unpack_z_to_theta(distribution, np.asarray(res.x, dtype=float))
    moved = _theta_moved(theta0, theta)
    life = life_loglik(distribution, theta, failures, suspensions)
    count = count_loglik(
        distribution,
        theta,
        exposures,
        year_decay=year_decay,
        ref_year=ref_year,
    )
    preds = predict_by_year(distribution, theta, exposures)
    tune_wape = wape_from_predictions(preds, exposures)
    nll = -(life + float(kappa) * count)
    # 参数几乎未动时，即使 scipy 报 success 也视为未真正优化成功
    ok = bool(res.success) and moved
    msg = str(res.message)
    if start_note:
        msg = f"{msg}；{start_note}"
    if bool(res.success) and not moved:
        msg = f"{msg}；参数几乎未动"
    elif (not bool(res.success)) and moved:
        # 有时 status 异常但仍走出了一步，允许按 WAPE 继续评估
        ok = True
        msg = f"{msg}；虽非CONVERGENCE但参数已更新"
    return OptimizeResult(
        success=ok,
        theta=theta,
        kappa=float(kappa),
        nll_joint=float(nll),
        life_ll=float(life),
        count_ll=float(count),
        tune_wape=tune_wape,
        message=msg,
        n_iter=int(getattr(res, "nit", 0) or 0),
        moved=moved,
    )


def _life_worsen_rel(life0: float, life: float) -> float:
    """ℓ_life 相对恶化比例（越大越差；ℓ 越大越好）。"""
    return float((float(life0) - float(life)) / max(abs(float(life0)), 1e-9))


def optimize_joint(
    theta0: np.ndarray,
    *,
    distribution: str,
    failures: np.ndarray,
    suspensions: np.ndarray,
    exposures: list[YearExposure],
    year_decay: float = 0.5,
    kappa: float | str = "auto",
    kappa_mults: tuple[float, ...] = (0.1, 1.0, 10.0, 100.0),
    gamma_max: float | None = None,
    max_life_worsen_rel: float = 0.10,
) -> OptimizeResult:
    """
    在调参窗上优化 θ（log 参数化）；
    若 kappa='auto'，先估 κ0 再在 kappa_mults×κ0 上选：
      1) 先过滤 ℓ_life 相对 θ0 恶化 ≤ max_life_worsen_rel 的候选
      2) 再在过滤后按调参 WAPE 最小选
      3) 若全被过滤，取「寿命恶化最小」且 WAPE 尽量小的折中
    """
    if not exposures:
        raise ValueError("exposures 为空，无法联合优化")
    ref_year = max(e.year for e in exposures)
    theta0 = np.asarray(theta0, dtype=float)
    # α 极端时矩估计作起点，且 ℓ 恶化相对该健康起点（避免病态 BIC θ0 卡住）
    theta_start, sanitized = sanitize_theta_for_opt(distribution, theta0, failures)
    start_note = "起点已矩估计重置(α极端)" if sanitized else ""
    life0 = life_loglik(
        distribution,
        theta_start if sanitized else theta0,
        failures,
        suspensions,
    )

    if isinstance(kappa, str) and kappa.strip().lower() == "auto":
        k0 = suggest_kappa0(
            distribution,
            theta_start if sanitized else theta0,
            failures,
            suspensions,
            exposures,
            year_decay=year_decay,
            ref_year=ref_year,
        )
        candidates = [k0 * m for m in kappa_mults]
    else:
        candidates = [float(kappa)]

    results: list[OptimizeResult] = []
    for k in candidates:
        cur = _run_one(
            theta0,
            distribution=distribution,
            failures=failures,
            suspensions=suspensions,
            exposures=exposures,
            kappa=float(k),
            year_decay=year_decay,
            ref_year=ref_year,
            gamma_max=gamma_max,
            theta_start=theta_start if sanitized else None,
            start_note=start_note,
        )
        results.append(cur)

    def _wape_key(r: OptimizeResult) -> float:
        return float(r.tune_wape) if r.tune_wape is not None else 1e300

    feasible = [
        r
        for r in results
        if _life_worsen_rel(life0, r.life_ll) <= float(max_life_worsen_rel) + 1e-12
    ]
    if feasible:
        best = min(feasible, key=lambda r: (_wape_key(r), 0 if r.success else 1))
        best.message = (
            f"{best.message}；κ选可行集(ℓ恶化≤{max_life_worsen_rel:.0%})"
        )
        return best

    # 无可行：按寿命恶化最小，再比 WAPE
    best = min(
        results,
        key=lambda r: (
            _life_worsen_rel(life0, r.life_ll),
            _wape_key(r),
            0 if r.success else 1,
        ),
    )
    best.message = (
        f"{best.message}；无κ满足ℓ恶化≤{max_life_worsen_rel:.0%}，"
        f"改取恶化最小折中"
    )
    return best
