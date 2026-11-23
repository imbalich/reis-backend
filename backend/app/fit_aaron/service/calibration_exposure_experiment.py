#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
暴露/时间尺度校准实验（与删失下采样、风险缩放隔离）。

用法：
  1) 默认 CALIBRATION_MODE="none"：完全不介入，等于只用 NEW_BUILD_DESPATCH_OFFSET_DAYS。
  2) 设为 "exposure_offset" 时，拟合打标与预测上线共用：
       effective_offset = NEW_BUILD_DESPATCH_OFFSET_DAYS + EXPOSURE_DELTA_DAYS
     （也可由脚本 set_exposure_delta() 注入，便于网格搜索。）
  3) 做本实验时请关闭 censor_sample_experiment.CENSOR_SAMPLE_ENABLED。
  4) 风险缩放请用独立模块，不要与本开关同时打开。

调参约定（由网格脚本执行，单截止回看协议）：
  - 每个 δ 只在目标截止日（如 2025-01-01）拟合一次
  - 用该曲线回看历史多年窗口的期望次数 vs 实际，选 δ*
  - 验证窗（如 2025）只评估、不参与选参
"""
from __future__ import annotations

from backend.common.despatch_offset import NEW_BUILD_DESPATCH_OFFSET_DAYS

# =============================================================================
# 实验开关（默认关闭，不影响现网）
# =============================================================================
# "none"            —— 不校准，只用业务常量 NEW_BUILD_DESPATCH_OFFSET_DAYS
# "exposure_offset" —— 在业务常量上叠加 δ（天）
CALIBRATION_MODE = "none"

# 相对业务常量的额外上线偏移（天）。MODE=exposure_offset 时生效。
# δ>0：上线更晚，暴露变短；δ<0：上线更早，暴露变长。
EXPOSURE_DELTA_DAYS = 0

# 拟合 / 预测必须同开；禁止只开一侧（否则分不清暴露与风险）。
APPLY_TO_FIT = True
APPLY_TO_FORECAST = True

# 运行时覆盖（网格脚本注入）；None 表示用模块常量 EXPOSURE_DELTA_DAYS。
_runtime_delta_days: int | None = None


def set_exposure_delta(delta_days: int) -> None:
    """网格搜索时注入当前 δ；同时把 MODE 视为已启用 exposure_offset。"""
    global _runtime_delta_days, CALIBRATION_MODE
    _runtime_delta_days = int(delta_days)
    CALIBRATION_MODE = "exposure_offset"


def clear_exposure_delta() -> None:
    """清除运行时 δ，并把 MODE 置回 none（网格脚本结束时调用）。"""
    global _runtime_delta_days, CALIBRATION_MODE
    _runtime_delta_days = None
    CALIBRATION_MODE = "none"


def get_exposure_delta_days() -> int:
    if _runtime_delta_days is not None:
        return int(_runtime_delta_days)
    return int(EXPOSURE_DELTA_DAYS)


def is_exposure_calibration_active() -> bool:
    mode = str(CALIBRATION_MODE).strip().lower()
    return mode in {"exposure_offset", "offset", "delta"}


# 有效上线偏移下限（天）。禁止 D_eff<0，避免上线日早于发运、观察期/小时出现负值口径。
MIN_EFFECTIVE_OFFSET_DAYS = 0


def get_effective_despatch_offset_days(*, for_fit: bool = False, for_forecast: bool = False) -> int:
    """
    返回打标/预测实际使用的上线偏移天数。

    for_fit / for_forecast 用于尊重 APPLY_TO_*；两边都 False 时按「是否启用校准」返回。
    启用校准时 D_eff = max(MIN_EFFECTIVE_OFFSET_DAYS, base + δ)。
    """
    base = int(NEW_BUILD_DESPATCH_OFFSET_DAYS)
    if not is_exposure_calibration_active():
        return max(MIN_EFFECTIVE_OFFSET_DAYS, base)
    if for_fit and not APPLY_TO_FIT:
        return max(MIN_EFFECTIVE_OFFSET_DAYS, base)
    if for_forecast and not APPLY_TO_FORECAST:
        return max(MIN_EFFECTIVE_OFFSET_DAYS, base)
    if for_fit or for_forecast or (APPLY_TO_FIT and APPLY_TO_FORECAST):
        return max(MIN_EFFECTIVE_OFFSET_DAYS, base + get_exposure_delta_days())
    return max(MIN_EFFECTIVE_OFFSET_DAYS, base)


def describe_exposure_calibration() -> str:
    base = int(NEW_BUILD_DESPATCH_OFFSET_DAYS)
    if not is_exposure_calibration_active():
        return f"exposure_calibration=off base={base}"
    delta = get_exposure_delta_days()
    effective = get_effective_despatch_offset_days(for_fit=True)
    clamped = effective != base + delta
    return (
        f"exposure_calibration=on mode={CALIBRATION_MODE} "
        f"base={base} delta={delta} effective={effective} "
        f"clamped={clamped} fit={APPLY_TO_FIT} forecast={APPLY_TO_FORECAST}"
    )
