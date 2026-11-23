#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
风险缩放校准实验（与暴露校准、删失下采样隔离）。

含义：拟合曲线本身不变，预测时把 CDF 换成
  F_cal(t) = 1 - (1 - F(t))^α
等价于生存函数 S_cal = S^α（比例风险意义上的整体风险倍率）。

  α = 1：不校准
  α > 1：同样暴露下故障概率升高（抬高预测次数）
  α < 1：故障概率降低

用法：
  1) 默认 RISK_SCALE_MODE="none"
  2) 设为 "survival_power" 或由脚本 set_risk_alpha() 注入
  3) 做本实验时：CENSOR_SAMPLE_ENABLED=False，且暴露校准 MODE="none"
  4) α 只作用在预测 CDF，不改打标/拟合参数
"""
from __future__ import annotations

import numpy as np

# =============================================================================
# 实验开关（默认关闭）
# =============================================================================
# "none"            —— 不缩放
# "survival_power"  —— F_cal = 1 - (1-F)^α
RISK_SCALE_MODE = "none"

# MODE=survival_power 时的默认 α；网格脚本可用 set_risk_alpha 覆盖
RISK_ALPHA = 1.0

_runtime_alpha: float | None = None


def set_risk_alpha(alpha: float) -> None:
    global _runtime_alpha, RISK_SCALE_MODE
    a = float(alpha)
    if a <= 0:
        raise ValueError("risk alpha 必须 > 0")
    _runtime_alpha = a
    RISK_SCALE_MODE = "survival_power"


def clear_risk_alpha() -> None:
    global _runtime_alpha, RISK_SCALE_MODE
    _runtime_alpha = None
    RISK_SCALE_MODE = "none"


def get_risk_alpha() -> float:
    if _runtime_alpha is not None:
        return float(_runtime_alpha)
    return float(RISK_ALPHA)


def is_risk_scale_active() -> bool:
    mode = str(RISK_SCALE_MODE).strip().lower()
    return mode in {"survival_power", "power", "alpha"}


def describe_risk_scale() -> str:
    if not is_risk_scale_active():
        return "risk_scale=off"
    return f"risk_scale=on mode={RISK_SCALE_MODE} alpha={get_risk_alpha()}"


def scale_cdf_by_alpha(cdf_values, alpha: float) -> np.ndarray:
    """给定 α，把原始 CDF 映射为 F_cal=1-(1-F)^α。α=1 时原样返回。"""
    arr = np.atleast_1d(np.asarray(cdf_values, dtype=float))
    a = float(alpha)
    if abs(a - 1.0) < 1e-12:
        return arr
    if a <= 0:
        raise ValueError("risk alpha 必须 > 0")
    f = np.clip(arr, 0.0, 1.0 - 1e-12)
    survival = np.clip(1.0 - f, 1e-12, 1.0)
    return 1.0 - np.power(survival, a)


def apply_risk_scale_cdf(cdf_values) -> np.ndarray:
    """
    将原始 CDF 数组映射为校准后 CDF。
    未启用或 α=1 时原样返回。
    """
    if not is_risk_scale_active():
        return np.atleast_1d(np.asarray(cdf_values, dtype=float))
    return scale_cdf_by_alpha(cdf_values, get_risk_alpha())


def quantity_from_raw_cdfs(
    start_cdf,
    end_cdf,
    *,
    alpha: float,
    bom_quantity: float,
) -> float:
    """用已缓存的原始 CDF，按 α 快速得到窗口期望次数（乘 BOM）。"""
    start_cal = scale_cdf_by_alpha(start_cdf, alpha)
    end_cal = scale_cdf_by_alpha(end_cdf, alpha)
    product_quantity = float(np.sum(end_cal - start_cal))
    return product_quantity * float(bom_quantity)
