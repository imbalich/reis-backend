#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
联合 MLE 用的分布参数盒：与现网 PARAM_MAPPING / PartCurveResult 字段对齐。

不修改主服务；仅把曲线参数 ↔ 优化向量互相转换，并用现网构造函数生成 reliability 分布对象。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from backend.app.calcu.conf import predict_settings
from backend.app.calcu.schema.distribute_param import DistributeType, DistributionParams
from backend.app.forecast.schema.forecast_param import PartCurveResult

# 分布名 → 参与优化的 PartCurveResult / DistributionParams 字段（有序）
FREE_PARAM_FIELDS: dict[str, tuple[str, ...]] = {
    "Weibull_2P": ("alpha", "beta"),
    "Weibull_3P": ("alpha", "beta", "gamma"),
    "Lognormal_2P": ("mu", "sigma"),
    "Lognormal_3P": ("mu", "sigma", "gamma"),
    "Gamma_2P": ("alpha", "beta"),
    "Gamma_3P": ("alpha", "beta", "gamma"),
    "Loglogistic_2P": ("alpha", "beta"),
    "Loglogistic_3P": ("alpha", "beta", "gamma"),
    "Exponential_1P": ("lambda_",),
    "Exponential_2P": ("lambda_", "gamma"),
    "Normal_2P": ("mu", "sigma"),
}

# 必须严格为正的字段
POSITIVE_FIELDS = frozenset({"alpha", "beta", "sigma", "lambda_", "gamma"})
# 在 log 空间优化的字段（gamma 可为 0，不进 log）
LOG_OPT_FIELDS = frozenset({"alpha", "beta", "sigma", "lambda_"})

# 3P → 同族 2P（优化失败时降级）
DOWNGRADE_3P_TO_2P: dict[str, str] = {
    "Weibull_3P": "Weibull_2P",
    "Lognormal_3P": "Lognormal_2P",
    "Gamma_3P": "Gamma_2P",
    "Loglogistic_3P": "Loglogistic_2P",
    "Exponential_2P": "Exponential_1P",
}


@dataclass(frozen=True)
class DistSpec:
    name: str
    fields: tuple[str, ...]

    @property
    def dim(self) -> int:
        return len(self.fields)


def get_dist_spec(distribution: str) -> DistSpec:
    name = str(distribution).strip()
    fields = FREE_PARAM_FIELDS.get(name)
    if not fields:
        raise ValueError(f"联合 MLE 暂不支持分布: {name}")
    return DistSpec(name=name, fields=fields)


def downgrade_3p_name(distribution: str) -> str | None:
    return DOWNGRADE_3P_TO_2P.get(str(distribution).strip())


# BIC 偶发给出 α~1e6 的病态 Gamma/Weibull；联合优化前用矩估计重置起点
ALPHA_EXTREME = 1.0e4


def sanitize_theta_for_opt(
    distribution: str,
    theta: np.ndarray,
    failures: np.ndarray,
) -> tuple[np.ndarray, bool]:
    """
    若尺度参数极端，用故障样本矩估计重置优化起点（不改 BIC θ0 基线）。
    返回 (theta_start, did_sanitize)。
    """
    spec = get_dist_spec(distribution)
    th = np.asarray(theta, dtype=float).copy()
    fails = np.asarray(failures, dtype=float)
    fails = fails[np.isfinite(fails) & (fails > 0)]
    if fails.size < 3 or "alpha" not in spec.fields:
        return th, False
    alpha_i = spec.fields.index("alpha")
    if float(th[alpha_i]) <= ALPHA_EXTREME:
        return th, False

    # 目前仅 Gamma 会出现 α~1e6 病态；Loglogistic 等仍走原 3P→2P 路径
    if not spec.name.startswith("Gamma"):
        return th, False

    m = float(np.mean(fails))
    v = float(np.var(fails, ddof=1)) if fails.size > 1 else m * m
    v = max(v, 1e-9)
    # Gamma: mean=αβ, var=αβ² → α=m²/v, β=v/m
    shape = float(np.clip(m * m / v, 0.5, 50.0))
    scale = max(m / shape, 1e-6)
    th[alpha_i] = shape
    if "beta" in spec.fields:
        th[spec.fields.index("beta")] = scale
    if "gamma" in spec.fields:
        gi = spec.fields.index("gamma")
        g0 = float(th[gi])
        th[gi] = float(np.clip(g0, 0.0, 0.5 * float(np.min(fails))))
    return th, True


def pack_theta_to_z(distribution: str, theta: np.ndarray) -> np.ndarray:
    """正参数 → log；mu/gamma 保持原尺度。"""
    spec = get_dist_spec(distribution)
    z: list[float] = []
    for i, field in enumerate(spec.fields):
        x = float(theta[i])
        if field in LOG_OPT_FIELDS:
            z.append(float(np.log(max(x, 1e-12))))
        else:
            z.append(x)
    return np.asarray(z, dtype=float)


def unpack_z_to_theta(distribution: str, z: np.ndarray) -> np.ndarray:
    spec = get_dist_spec(distribution)
    theta: list[float] = []
    for i, field in enumerate(spec.fields):
        v = float(z[i])
        if field in LOG_OPT_FIELDS:
            theta.append(float(np.exp(np.clip(v, -30.0, 30.0))))
        else:
            theta.append(v)
    return np.asarray(theta, dtype=float)


def bounds_for_z(
    distribution: str,
    theta0: np.ndarray,
    *,
    gamma_max: float | None = None,
) -> list[tuple[float, float]]:
    """log 空间边界。"""
    spec = get_dist_spec(distribution)
    bounds: list[tuple[float, float]] = []
    for i, field in enumerate(spec.fields):
        x0 = float(theta0[i])
        if field in LOG_OPT_FIELDS:
            lo = math.log(1e-9)
            hi = math.log(max(1e6, abs(x0) * 50.0))
            bounds.append((lo, hi))
        elif field == "gamma":
            hi = float(gamma_max) if gamma_max is not None else max(1e6, abs(x0) * 10)
            bounds.append((0.0, hi))
        else:
            span = max(10.0, abs(x0) * 20.0)
            bounds.append((x0 - span, x0 + span))
    return bounds


def theta_from_curve(curve: PartCurveResult) -> np.ndarray:
    spec = get_dist_spec(curve.distribution)
    vals: list[float] = []
    for field in spec.fields:
        v = getattr(curve, field, None)
        if v is None or (isinstance(v, float) and np.isnan(v)):
            raise ValueError(f"曲线缺少参数 {curve.distribution}.{field}")
        vals.append(float(v))
    return np.asarray(vals, dtype=float)


def theta_to_param_dict(distribution: str, theta: np.ndarray) -> dict[str, float]:
    spec = get_dist_spec(distribution)
    if len(theta) != spec.dim:
        raise ValueError(
            f"{distribution} 需要 {spec.dim} 维参数，收到 {len(theta)}"
        )
    return {field: float(theta[i]) for i, field in enumerate(spec.fields)}


def bounds_for_distribution(
    distribution: str,
    theta0: np.ndarray,
    *,
    gamma_max: float | None = None,
) -> list[tuple[float, float]]:
    """L-BFGS-B 边界：正参数用 (eps, inf)；gamma 用 [0, gamma_max]。"""
    spec = get_dist_spec(distribution)
    eps = 1e-9
    bounds: list[tuple[float, float]] = []
    for i, field in enumerate(spec.fields):
        x0 = float(theta0[i])
        if field == "gamma":
            hi = float(gamma_max) if gamma_max is not None else max(1e6, abs(x0) * 10)
            bounds.append((0.0, hi))
        elif field in POSITIVE_FIELDS:
            lo = eps
            hi = max(1e6, abs(x0) * 50.0)
            bounds.append((lo, hi))
        else:
            # mu 等可正可负
            span = max(10.0, abs(x0) * 20.0)
            bounds.append((x0 - span, x0 + span))
    return bounds


def build_distribution(distribution: str, theta: np.ndarray):
    """按现网 PARAM_MAPPING 构造 reliability 分布对象（同步）。"""
    spec = get_dist_spec(distribution)
    distribute_type = DistributeType(spec.name)
    distribution_class = predict_settings.DISTRIBUTION_FUNCTIONS.get(distribute_type)
    if distribution_class is None:
        raise ValueError(f"无分布类: {spec.name}")

    param_dict = theta_to_param_dict(spec.name, theta)
    # DistributionParams 字段名 → reliability 构造参数名
    mapping = predict_settings.PARAM_MAPPING.get(distribute_type, {})
    ctor_kwargs: dict[str, Any] = {}
    for dist_param, db_param in mapping.items():
        if db_param in param_dict:
            ctor_kwargs[dist_param] = param_dict[db_param]
    if not ctor_kwargs:
        raise ValueError(f"无法为 {spec.name} 构造参数: {param_dict}")
    return distribution_class(**ctor_kwargs)


def curve_params_overlay(
    curve: PartCurveResult,
    theta: np.ndarray,
) -> DistributionParams:
    """用 θ 覆盖曲线自由参数，其余字段保留（供对照输出）。"""
    overlay = theta_to_param_dict(curve.distribution, theta)
    return DistributionParams(
        distribution=curve.distribution,
        alpha=overlay.get("alpha", curve.alpha),
        beta=overlay.get("beta", curve.beta),
        gamma=overlay.get("gamma", curve.gamma),
        alpha_1=curve.alpha_1,
        beta_1=curve.beta_1,
        alpha_2=curve.alpha_2,
        beta_2=curve.beta_2,
        proportion_1=curve.proportion_1,
        ds=curve.ds,
        mu=overlay.get("mu", curve.mu),
        sigma=overlay.get("sigma", curve.sigma),
        lambda_=overlay.get("lambda_", curve.lambda_),
        log_likelihood=None,
        aicc=None,
        bic=None,
        ad=None,
        optimizer="joint_mle",
    )


def cdf_at(dist, hours: np.ndarray) -> np.ndarray:
    if hours.size == 0:
        return np.array([], dtype=float)
    return np.atleast_1d(
        dist.CDF(xvals=np.asarray(hours, dtype=float), show_plot=False)
    ).astype(float)


def pdf_at(dist, times: np.ndarray) -> np.ndarray:
    if times.size == 0:
        return np.array([], dtype=float)
    return np.atleast_1d(
        dist.PDF(xvals=np.asarray(times, dtype=float), show_plot=False)
    ).astype(float)


def sf_at(dist, times: np.ndarray) -> np.ndarray:
    if times.size == 0:
        return np.array([], dtype=float)
    return np.atleast_1d(
        dist.SF(xvals=np.asarray(times, dtype=float), show_plot=False)
    ).astype(float)
