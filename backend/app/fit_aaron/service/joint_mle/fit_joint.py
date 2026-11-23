#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""联合 MLE 对外入口：BIC 最优分布上联合优化；3P 失败可降同族 2P。"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from backend.app.fit_aaron.service.joint_mle.count_likelihood import (
    YearExposure,
    predict_by_year,
    wape_from_predictions,
)
from backend.app.fit_aaron.service.joint_mle.distributions import (
    curve_params_overlay,
    downgrade_3p_name,
    theta_from_curve,
)
from backend.app.fit_aaron.service.joint_mle.experiment import assert_joint_mle_isolated
from backend.app.fit_aaron.service.joint_mle.life_likelihood import life_loglik
from backend.app.fit_aaron.service.joint_mle.optimize import OptimizeResult, optimize_joint
from backend.app.forecast.schema.forecast_param import PartCurveResult


@dataclass
class JointMleResult:
    success: bool
    adopted: bool
    distribution: str
    bic_distribution: str
    theta0: np.ndarray
    theta_opt: np.ndarray  # 优化器输出（即使未采用也保留）
    theta_star: np.ndarray  # 部署用：采用则为 θ_opt，否则回退 θ0
    kappa: float
    tune_wape_theta0: float | None
    tune_wape_theta_star: float | None
    life_ll_theta0: float
    life_ll_theta_star: float
    optimize: OptimizeResult | None
    message: str
    downgraded_from_3p: bool = False
    pred_tune_theta0: dict[str, float] = field(default_factory=dict)
    pred_tune_theta_star: dict[str, float] = field(default_factory=dict)

    def params_overlay(self, curve: PartCurveResult):
        return curve_params_overlay(curve, self.theta_star)


def _evaluate_adoption(
    *,
    opt: OptimizeResult,
    wape0: float | None,
    wape_star: float | None,
    life0: float,
    life_star: float,
    max_life_worsen_rel: float,
    require_tune_improve: bool,
    min_rel_improve: float,
) -> tuple[bool, str]:
    adopted = bool(opt.success and opt.moved)
    msg = opt.message
    if not adopted:
        return False, msg
    life_worsen = (float(life0) - float(life_star)) / max(abs(float(life0)), 1e-9)
    if life_worsen > float(max_life_worsen_rel) + 1e-12:
        return (
            False,
            f"{msg}；ℓ_life恶化{life_worsen:.2%}>{max_life_worsen_rel:.0%}，回退θ0",
        )
    if not require_tune_improve:
        return True, msg
    if wape0 is None or wape_star is None:
        return False, f"{msg}；调参WAPE不可比，不采用"
    if wape_star >= wape0:
        return False, f"{msg}；调参WAPE未改善({wape_star:.4f}>={wape0:.4f})，回退θ0"
    rel = (wape0 - wape_star) / max(abs(wape0), 1e-9)
    if rel < float(min_rel_improve):
        return (
            False,
            f"{msg}；调参WAPE相对改善{rel:.2%}<{min_rel_improve:.0%}，回退θ0",
        )
    return True, msg


def _fit_one_curve(
    curve: PartCurveResult,
    failures: np.ndarray,
    suspensions: np.ndarray,
    exposures: list[YearExposure],
    *,
    year_decay: float,
    kappa: float | str,
    kappa_mults: tuple[float, ...],
    gamma_max: float | None,
    max_life_worsen_rel: float,
    require_tune_improve: bool,
    min_rel_improve: float,
    bic_distribution: str,
    downgraded_from_3p: bool,
) -> JointMleResult:
    distribution = str(curve.distribution)
    theta0 = theta_from_curve(curve)
    life0 = life_loglik(distribution, theta0, failures, suspensions)
    pred0 = predict_by_year(distribution, theta0, exposures)
    wape0 = wape_from_predictions(pred0, exposures)

    try:
        opt = optimize_joint(
            theta0,
            distribution=distribution,
            failures=failures,
            suspensions=suspensions,
            exposures=exposures,
            year_decay=year_decay,
            kappa=kappa,
            kappa_mults=kappa_mults,
            gamma_max=gamma_max,
            max_life_worsen_rel=max_life_worsen_rel,
        )
    except Exception as exc:  # noqa: BLE001
        return JointMleResult(
            success=False,
            adopted=False,
            distribution=distribution,
            bic_distribution=bic_distribution,
            theta0=theta0,
            theta_opt=theta0.copy(),
            theta_star=theta0.copy(),
            kappa=1.0,
            tune_wape_theta0=wape0,
            tune_wape_theta_star=wape0,
            life_ll_theta0=life0,
            life_ll_theta_star=life0,
            optimize=None,
            message=f"优化异常: {exc}",
            downgraded_from_3p=downgraded_from_3p,
            pred_tune_theta0=pred0,
            pred_tune_theta_star=pred0,
        )

    pred_star = predict_by_year(distribution, opt.theta, exposures)
    wape_star = wape_from_predictions(pred_star, exposures)
    life_star = life_loglik(distribution, opt.theta, failures, suspensions)
    # 采用门控始终相对 BIC θ0 的寿命；κ 网格内可用矩估计起点搜索
    adopted, msg = _evaluate_adoption(
        opt=opt,
        wape0=wape0,
        wape_star=wape_star,
        life0=life0,
        life_star=life_star,
        max_life_worsen_rel=max_life_worsen_rel,
        require_tune_improve=require_tune_improve,
        min_rel_improve=min_rel_improve,
    )
    return JointMleResult(
        success=bool(opt.success),
        adopted=adopted,
        distribution=distribution,
        bic_distribution=bic_distribution,
        theta0=theta0,
        theta_opt=opt.theta.copy(),
        theta_star=opt.theta if adopted else theta0.copy(),
        kappa=opt.kappa,
        tune_wape_theta0=wape0,
        tune_wape_theta_star=wape_star,
        life_ll_theta0=life0,
        life_ll_theta_star=life_star,
        optimize=opt,
        message=msg,
        downgraded_from_3p=downgraded_from_3p,
        pred_tune_theta0=pred0,
        pred_tune_theta_star=pred_star,
    )


def fit_joint_mle(
    curve: PartCurveResult,
    failures: np.ndarray,
    suspensions: np.ndarray,
    exposures: list[YearExposure],
    *,
    year_decay: float = 0.5,
    kappa: float | str = "auto",
    kappa_mults: tuple[float, ...] = (0.1, 1.0, 10.0, 100.0),
    gamma_max: float | None = 2000.0,
    max_life_worsen_rel: float = 0.10,
    require_tune_improve: bool = True,
    min_rel_improve: float = 0.02,
    fallback_2p_curve: PartCurveResult | None = None,
    allow_downgrade_3p: bool = True,
) -> JointMleResult:
    """
    在 curve.distribution（BIC 最优）上联合优化 θ。

    约束：κ 网格默认不含 ×1000；选 κ 时 ℓ_life 相对恶化≤max_life_worsen_rel；
    gamma 有上界。若 3P 未采用且提供 fallback_2p_curve，再试同族 2P。
    """
    assert_joint_mle_isolated(require_enabled_flag=True)
    bic_name = str(curve.distribution)

    primary = _fit_one_curve(
        curve,
        failures,
        suspensions,
        exposures,
        year_decay=year_decay,
        kappa=kappa,
        kappa_mults=kappa_mults,
        gamma_max=gamma_max,
        max_life_worsen_rel=max_life_worsen_rel,
        require_tune_improve=require_tune_improve,
        min_rel_improve=min_rel_improve,
        bic_distribution=bic_name,
        downgraded_from_3p=False,
    )
    if primary.adopted:
        return primary

    want_2p = allow_downgrade_3p and downgrade_3p_name(bic_name) is not None
    if not want_2p or fallback_2p_curve is None:
        return primary

    fb_name = str(fallback_2p_curve.distribution)
    expected = downgrade_3p_name(bic_name)
    if expected and fb_name != expected:
        primary.message = (
            f"{primary.message}；2P降级曲线应为{expected}，实际{fb_name}，跳过"
        )
        return primary

    secondary = _fit_one_curve(
        fallback_2p_curve,
        failures,
        suspensions,
        exposures,
        year_decay=year_decay,
        kappa=kappa,
        kappa_mults=kappa_mults,
        gamma_max=gamma_max,
        max_life_worsen_rel=max_life_worsen_rel,
        require_tune_improve=require_tune_improve,
        min_rel_improve=min_rel_improve,
        bic_distribution=bic_name,
        downgraded_from_3p=True,
    )
    note = f"BIC={bic_name}未采用({primary.message})；改试{fb_name}: {secondary.message}"
    secondary.message = note
    if secondary.adopted:
        return secondary

    # 都未采用：回退 BIC 曲线，避免 θ0 语义漂到 2P；说明里保留 2P 尝试
    primary.message = note
    return primary
