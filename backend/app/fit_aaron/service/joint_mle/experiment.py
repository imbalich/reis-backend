#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
联合 MLE 实验开关（默认关闭）。

互斥要求（启用联合优化前必须满足）：
  - calibration_risk_experiment.RISK_SCALE_MODE == "none"，且无 runtime α
  - 暴露校准未激活
  - CENSOR_SAMPLE_ENABLED == False

本开关不改写预测 CDF；联合 MLE 直接产出新的分布参数 θ*。
"""
from __future__ import annotations

JOINT_MLE_ENABLED = False


def enable_joint_mle() -> None:
    global JOINT_MLE_ENABLED
    assert_joint_mle_isolated(require_enabled_flag=False)
    JOINT_MLE_ENABLED = True


def disable_joint_mle() -> None:
    global JOINT_MLE_ENABLED
    JOINT_MLE_ENABLED = False


def clear_joint_mle() -> None:
    disable_joint_mle()


def assert_joint_mle_isolated(*, require_enabled_flag: bool = True) -> None:
    """检查与其他校准实验互斥；不满足则抛错。"""
    from backend.app.fit_aaron.service.calibration_exposure_experiment import (
        is_exposure_calibration_active,
    )
    from backend.app.fit_aaron.service.calibration_risk_experiment import (
        RISK_SCALE_MODE,
        _runtime_alpha,
    )
    from backend.app.fit_aaron.service.censor_sample_experiment import (
        CENSOR_SAMPLE_ENABLED,
    )

    if require_enabled_flag and not JOINT_MLE_ENABLED:
        raise RuntimeError("联合 MLE 未启用：请先 enable_joint_mle()")

    if str(RISK_SCALE_MODE).lower() != "none" or _runtime_alpha is not None:
        raise RuntimeError(
            "联合 MLE 与风险缩放 α 互斥：请保持 RISK_SCALE_MODE='none' 并 clear_risk_alpha()"
        )
    if is_exposure_calibration_active():
        raise RuntimeError("联合 MLE 与暴露校准互斥：请保持暴露校准 MODE='none'")
    if CENSOR_SAMPLE_ENABLED:
        raise RuntimeError(
            "联合 MLE 与删失下采样互斥：请保持 CENSOR_SAMPLE_ENABLED=False"
        )
