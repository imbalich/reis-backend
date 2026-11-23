#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
实验：拟合前对删失样本做结构化处理（详见 docs/拟合前删失分层下采样方案.md）。

恢复原拟合样本（推荐）：
  1) 将下方 CENSOR_SAMPLE_ENABLED 设为 False；或
  2) 注释掉 part_fit_service._perform_and_save_fit 里对 apply_censor_sample_experiment 的调用。

第一期默认：stratified，k=8，四分位，固定种子，无权重。

抽样明细默认写到：
  backend/app/forecast/script/censor_sample/<型号>/censor_sample_*.xlsx
关闭明细导出：EXPORT_SAMPLE_DETAIL = False
"""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from backend.common.log import log

# =============================================================================
# 实验开关与参数（只改这里即可；ENABLED=False 等于未做任何下采样）
# =============================================================================
# 暴露校准 / 风险缩放实验期间请保持 False，避免与时间尺度校准混杂。
CENSOR_SAMPLE_ENABLED = False

# "stratified"：失效全留，删失按 fault_day 均分层后按层规模同比例下采样（E1）
# "forecast_age"：同分层，但各层配额按预测窗车队年龄覆盖重要性 I_ell 分配（E3，无权重）
# "by_failure"：同分层，各层配额按该层失效条数调节（对照实验，见 FAILURE_KEEP_RULE）
# "min_age"：最短观察期入样（E2）
# "none"：显式空操作（与 ENABLED=False 相同效果）
CENSOR_SAMPLE_MODE = "by_failure"

# 仅 mode=by_failure 时生效：
#   "inverse"      —— 失效多的层少留删失（易抬高风险，作偏倚对照）
#   "proportional" —— 失效多的层多留删失（稳定失效年龄段，另一对照）
FAILURE_KEEP_RULE = "proportional"

CENSOR_TO_FAILURE_RATIO_K = 12
CENSOR_STRATA = 4
MIN_AGE_DAYS_T0 = 365
SAMPLE_SEED = 20261112

# 是否导出抽样明细 Excel（与预测结果 Excel 分开）
EXPORT_SAMPLE_DETAIL = True

_OUTPUT_DIR = (
    Path(__file__).resolve().parents[2] / "forecast" / "script" / "censor_sample"
)

# E3 用：由预测服务在拟合前注入窗口与上线日；拟合结束后应 clear。
_forecast_age_context: dict[str, Any] = {
    "point_a": None,
    "point_b": None,
    "online_by_product": None,
}


def set_forecast_age_context(
    *,
    point_a: date,
    point_b: date,
    online_by_product: dict[str, date],
) -> None:
    """预测侧在 fit_curves 前调用，供 mode=forecast_age 计算各层重要性。"""
    _forecast_age_context["point_a"] = point_a
    _forecast_age_context["point_b"] = point_b
    _forecast_age_context["online_by_product"] = dict(online_by_product or {})


def clear_forecast_age_context() -> None:
    _forecast_age_context["point_a"] = None
    _forecast_age_context["point_b"] = None
    _forecast_age_context["online_by_product"] = None

# tag 列约定（与 aaron_tag_adapter.data_result_to_tags 一致）
_IDX_IDENTIFIER = 0
_IDX_IDENTIFIER_INDEX = 1
_IDX_LIFE_CYCLE = 2
_IDX_FAULT_1 = 3
_IDX_FAULT_DAY = 4
_IDX_FAULT_TIME = 5
_IDX_STATE = -1

_TAG_COLUMNS = [
    "identifier",
    "identifier_index",
    "life_cycle_time",
    "fault_1",
    "fault_day_1",
    "fault_time_1",
    "state",
]


def apply_censor_sample_experiment(
    tags: list[list[Any]],
    *,
    input_date: date | None = None,
    model: str | None = None,
    part: str | None = None,
    product_config_code: str | None = None,
) -> list[list[Any]]:
    """
    按实验开关处理 tags。关闭开关或 mode=none 时原样返回。
    开启时将抽样过程与入选/落选明细写到独立 Excel。
    """
    if not CENSOR_SAMPLE_ENABLED or CENSOR_SAMPLE_MODE in {None, "", "none"}:
        return tags
    if not tags:
        return tags

    mode = str(CENSOR_SAMPLE_MODE).strip().lower()
    print(
        f"[CensorSampleExperiment] 当前开关 ENABLED={CENSOR_SAMPLE_ENABLED} "
        f"MODE={mode!r} FAILURE_KEEP_RULE={FAILURE_KEEP_RULE!r}",
        flush=True,
    )
    if mode == "stratified":
        result, report = _stratified_downsample_censor(tags)
    elif mode in {"forecast_age", "stratified_forecast", "e3"}:
        result, report = _forecast_age_downsample_censor(tags, input_date=input_date)
    elif mode in {"by_failure", "failure_based", "e_bad", "failure_dense"}:
        result, report = _failure_based_downsample_censor(tags)
    elif mode == "min_age":
        result, report = _filter_min_age(tags, input_date=input_date)
    else:
        print(
            f"[CensorSampleExperiment] 未知 mode={CENSOR_SAMPLE_MODE!r}，跳过抽样",
            flush=True,
        )
        return tags

    if EXPORT_SAMPLE_DETAIL:
        _export_sample_workbook(
            report,
            model=model,
            part=part,
            product_config_code=product_config_code,
            input_date=input_date,
        )
    return result


def _is_failure(tag: list[Any]) -> bool:
    return str(tag[_IDX_STATE]).strip().lower() == "failure"


def _is_censor(tag: list[Any]) -> bool:
    state = str(tag[_IDX_STATE]).strip().lower()
    return state in {"suspense", "suspension"}


def _fault_day(tag: list[Any]) -> float | None:
    raw = tag[_IDX_FAULT_DAY] if len(tag) > _IDX_FAULT_DAY else None
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value != value:  # NaN
        return None
    return value


def _parse_day(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if len(text) < 10:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def _tag_to_row(
    tag: list[Any],
    *,
    layer: str | None = None,
    decision: str,
    reason: str,
    weight: float | None = None,
) -> dict[str, Any]:
    return {
        "identifier": tag[_IDX_IDENTIFIER] if len(tag) > _IDX_IDENTIFIER else None,
        "identifier_index": (
            tag[_IDX_IDENTIFIER_INDEX] if len(tag) > _IDX_IDENTIFIER_INDEX else None
        ),
        "life_cycle_time": tag[_IDX_LIFE_CYCLE] if len(tag) > _IDX_LIFE_CYCLE else None,
        "fault_1": tag[_IDX_FAULT_1] if len(tag) > _IDX_FAULT_1 else None,
        "fault_day_1": tag[_IDX_FAULT_DAY] if len(tag) > _IDX_FAULT_DAY else None,
        "fault_time_1": tag[_IDX_FAULT_TIME] if len(tag) > _IDX_FAULT_TIME else None,
        "state": tag[_IDX_STATE] if tag else None,
        "分层": layer,
        "是否入选拟合": decision,
        "原因": reason,
        "权重_未启用": weight,
    }


def _empty_report(mode: str) -> dict[str, Any]:
    return {
        "mode": mode,
        "summary_rows": [],
        "strata_rows": [],
        "kept_rows": [],
        "dropped_rows": [],
        "all_rows": [],
    }


def _stratified_downsample_censor(
    tags: list[list[Any]],
) -> tuple[list[list[Any]], dict[str, Any]]:
    failures = [tag for tag in tags if _is_failure(tag)]
    censors = [tag for tag in tags if _is_censor(tag)]
    others = [tag for tag in tags if not _is_failure(tag) and not _is_censor(tag)]

    n_f = len(failures)
    n_c = len(censors)
    k = max(1, int(CENSOR_TO_FAILURE_RATIO_K))
    target_c = min(n_c, int(round(k * n_f))) if n_f > 0 else n_c
    strata_count = max(1, int(CENSOR_STRATA))

    report = _empty_report("stratified")
    report["summary_rows"] = [
        {"项": "mode", "值": "stratified"},
        {"项": "seed", "值": SAMPLE_SEED},
        {"项": "k", "值": k},
        {"项": "strata", "值": strata_count},
        {"项": "weighted", "值": False},
        {"项": "failure_count", "值": n_f},
        {"项": "censor_before", "值": n_c},
        {"项": "censor_target", "值": target_c},
        {"项": "censor_rate_before", "值": f"{n_c / max(n_f + n_c, 1):.4%}"},
        {
            "项": "抽样规则",
            "值": (
                "失效(failure)全部保留；删失(suspense)按 fault_day_1 排序后均分为 "
                f"{strata_count} 层，层内无放回随机抽，总删失目标约 k*失效数；无权重。"
            ),
        },
    ]

    kept_rows: list[dict[str, Any]] = []
    dropped_rows: list[dict[str, Any]] = []
    all_rows: list[dict[str, Any]] = []
    strata_rows: list[dict[str, Any]] = []

    for tag in failures:
        row = _tag_to_row(
            tag,
            layer="failure",
            decision="是",
            reason="失效样本全留",
            weight=1.0,
        )
        kept_rows.append(row)
        all_rows.append(row)
    for tag in others:
        row = _tag_to_row(
            tag,
            layer="other",
            decision="是",
            reason="非 failure/suspense，原样保留",
            weight=1.0,
        )
        kept_rows.append(row)
        all_rows.append(row)

    if n_c == 0 or target_c >= n_c:
        report["summary_rows"].append(
            {
                "项": "downsample",
                "值": "否（删失数已不超过目标或无删失）",
            }
        )
        for tag in censors:
            row = _tag_to_row(
                tag,
                layer="censor_all",
                decision="是",
                reason="无需下采样，全部删失入选",
                weight=1.0,
            )
            kept_rows.append(row)
            all_rows.append(row)
        strata_rows.append(
            {
                "分层": "censor_all",
                "fault_day_min": None,
                "fault_day_max": None,
                "层内原删失数N": n_c,
                "层内抽取数n": n_c,
                "理论权重N/n": 1.0 if n_c else None,
                "说明": "未下采样",
            }
        )
        report["summary_rows"].extend(
            [
                {"项": "censor_after", "值": n_c},
                {"项": "censor_rate_after", "值": f"{n_c / max(n_f + n_c, 1):.4%}"},
                {"项": "fit_sample_count", "值": len(tags)},
            ]
        )
        report["strata_rows"] = strata_rows
        report["kept_rows"] = kept_rows
        report["dropped_rows"] = dropped_rows
        report["all_rows"] = all_rows
        print(
            f"[CensorSampleExperiment] stratified 无需下采样: "
            f"failure={n_f}, censor={n_c}, target={target_c}, k={k}",
            flush=True,
        )
        return tags, report

    scored: list[tuple[float | None, list[Any]]] = [
        (_fault_day(tag), tag) for tag in censors
    ]
    missing = [tag for day, tag in scored if day is None]
    known = [(day, tag) for day, tag in scored if day is not None]

    rng = random.Random(SAMPLE_SEED)
    selected: list[list[Any]] = []
    selected_ids: set[int] = set()
    layer_of: dict[int, str] = {}
    layer_report: list[str] = []

    def _mark_layer(bucket: list[list[Any]], layer_name: str) -> None:
        for tag in bucket:
            layer_of[id(tag)] = layer_name

    if not known:
        selected = rng.sample(censors, target_c)
        selected_ids = {id(tag) for tag in selected}
        _mark_layer(censors, "L_missing_all")
        strata_rows.append(
            {
                "分层": "L_missing_all",
                "fault_day_min": None,
                "fault_day_max": None,
                "层内原删失数N": n_c,
                "层内抽取数n": target_c,
                "理论权重N/n": (n_c / target_c) if target_c else None,
                "说明": "全部缺 fault_day，退化为简单随机抽样",
            }
        )
        layer_report.append(f"all_missing: N={n_c} -> n={target_c}")
    else:
        known_sorted = sorted(known, key=lambda item: item[0])
        layer_buckets: list[list[list[Any]]] = [[] for _ in range(strata_count)]
        layer_days: list[list[float]] = [[] for _ in range(strata_count)]
        for index, (day, tag) in enumerate(known_sorted):
            bucket = min(strata_count - 1, index * strata_count // len(known_sorted))
            layer_buckets[bucket].append(tag)
            layer_days[bucket].append(float(day))

        if missing:
            layer_buckets[-1].extend(missing)
            _mark_layer(missing, f"L{strata_count - 1}+missing")

        for idx, bucket in enumerate(layer_buckets):
            if not bucket:
                continue
            # 仅对有 day 的标 L{idx}；missing 已标
            for tag in bucket:
                if id(tag) not in layer_of:
                    layer_of[id(tag)] = f"L{idx}"

        non_empty = [(idx, bucket) for idx, bucket in enumerate(layer_buckets) if bucket]
        total_known = sum(len(bucket) for _, bucket in non_empty)
        quotas: dict[int, int] = {}
        allocated = 0
        for idx, bucket in non_empty:
            quota = int(round(target_c * len(bucket) / total_known))
            quota = max(1, min(len(bucket), quota))
            quotas[idx] = quota
            allocated += quota

        order = [idx for idx, _ in non_empty]
        guard = 0
        while allocated > target_c and guard < 10000:
            changed = False
            for idx in order:
                if allocated <= target_c:
                    break
                if quotas[idx] > 1:
                    quotas[idx] -= 1
                    allocated -= 1
                    changed = True
            if not changed:
                break
            guard += 1
        while allocated < target_c and guard < 10000:
            changed = False
            for idx in order:
                if allocated >= target_c:
                    break
                if quotas[idx] < len(layer_buckets[idx]):
                    quotas[idx] += 1
                    allocated += 1
                    changed = True
            if not changed:
                break
            guard += 1

        for idx, bucket in non_empty:
            take = quotas[idx]
            chosen = rng.sample(bucket, take) if take < len(bucket) else list(bucket)
            selected.extend(chosen)
            selected_ids.update(id(tag) for tag in chosen)
            days = layer_days[idx]
            note = f"按 fault_day 排序后第 {idx + 1}/{strata_count} 层"
            if missing and idx == strata_count - 1:
                note += f"；含缺 fault_day 的删失 {len(missing)} 条"
            strata_rows.append(
                {
                    "分层": f"L{idx}",
                    "fault_day_min": min(days) if days else None,
                    "fault_day_max": max(days) if days else None,
                    "层内原删失数N": len(bucket),
                    "层内抽取数n": take,
                    "理论权重N/n": (len(bucket) / take) if take else None,
                    "说明": note,
                }
            )
            layer_report.append(f"L{idx}: N={len(bucket)} -> n={take}")

    for tag in censors:
        layer_name = layer_of.get(id(tag), "censor")
        if id(tag) in selected_ids:
            weight = None
            for s in strata_rows:
                if s["分层"] == layer_name or (
                    layer_name.startswith(s["分层"]) and s.get("层内抽取数n")
                ):
                    weight = s.get("理论权重N/n")
                    break
            row = _tag_to_row(
                tag,
                layer=layer_name,
                decision="是",
                reason="删失分层下采样抽中",
                weight=weight,
            )
            kept_rows.append(row)
        else:
            row = _tag_to_row(
                tag,
                layer=layer_name,
                decision="否",
                reason="删失分层下采样未抽中",
                weight=None,
            )
            dropped_rows.append(row)
        all_rows.append(row if id(tag) in selected_ids else dropped_rows[-1])

    # 上面 all_rows 对未抽中用了 dropped 最后一行，抽中用了 kept；逻辑略绕，改为统一重建 all
    all_rows = list(kept_rows) + list(dropped_rows)

    result = failures + selected + others
    report["summary_rows"].extend(
        [
            {"项": "downsample", "值": "是"},
            {"项": "censor_after", "值": len(selected)},
            {
                "项": "censor_rate_after",
                "值": f"{len(selected) / max(n_f + len(selected), 1):.4%}",
            },
            {"项": "fit_sample_count", "值": len(result)},
            {"项": "dropped_censor_count", "值": len(dropped_rows)},
            {"项": "layers", "值": "; ".join(layer_report)},
        ]
    )
    report["strata_rows"] = strata_rows
    report["kept_rows"] = kept_rows
    report["dropped_rows"] = dropped_rows
    report["all_rows"] = all_rows

    print(
        f"[CensorSampleExperiment] stratified seed={SAMPLE_SEED} k={k} "
        f"failure={n_f} censor={n_c}->{len(selected)} "
        f"rate={n_c / max(n_f + n_c, 1):.1%}->{len(selected) / max(n_f + len(selected), 1):.1%} "
        f"layers=[{'; '.join(layer_report)}]",
        flush=True,
    )
    return result, report


def _age_window_days(
    online: date,
    point_a: date,
    point_b: date,
) -> tuple[float, float] | None:
    """与 forecast1 窗口口径一致的日历年龄区间 [age_a, age_b]。"""
    if online > point_b:
        return None
    if online < point_a:
        return float((point_a - online).days), float((point_b - online).days)
    return 0.0, float((point_b - online).days)


def _interval_overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    lo = max(a0, b0)
    hi = min(a1, b1)
    return max(0.0, hi - lo)


def _forecast_importance_by_layer(
    layer_day_bounds: list[tuple[float | None, float | None]],
    *,
    point_a: date,
    point_b: date,
    online_by_product: dict[str, date],
) -> list[float]:
    importance = [0.0 for _ in layer_day_bounds]
    for online in online_by_product.values():
        window = _age_window_days(online, point_a, point_b)
        if window is None:
            continue
        age_a, age_b = window
        for idx, (d_min, d_max) in enumerate(layer_day_bounds):
            if d_min is None or d_max is None:
                continue
            importance[idx] += _interval_overlap(age_a, age_b, d_min, d_max)
    return importance


def _allocate_quotas_by_weights(
    sizes: list[int],
    target: int,
    weights: list[float],
) -> list[int]:
    n = len(sizes)
    quotas = [0] * n
    if target <= 0 or n == 0:
        return quotas
    active = [i for i, size in enumerate(sizes) if size > 0]
    if not active:
        return quotas

    weight_sum = sum(max(0.0, weights[i]) for i in active)
    if weight_sum <= 0:
        total_size = sum(sizes[i] for i in active)
        for i in active:
            quotas[i] = int(round(target * sizes[i] / total_size)) if total_size else 0
    else:
        for i in active:
            quotas[i] = int(round(target * max(0.0, weights[i]) / weight_sum))

    for i in active:
        quotas[i] = max(0, min(sizes[i], quotas[i]))
    for i in active:
        if weights[i] > 0 and quotas[i] == 0 and sizes[i] > 0:
            quotas[i] = 1
    for i in active:
        quotas[i] = min(sizes[i], quotas[i])

    allocated = sum(quotas)
    guard = 0
    while allocated > target and guard < 10000:
        candidates = [i for i in active if quotas[i] > 1] or [
            i for i in active if quotas[i] > 0
        ]
        if not candidates:
            break
        candidates.sort(key=lambda i: (weights[i], -quotas[i]))
        quotas[candidates[0]] -= 1
        allocated -= 1
        guard += 1
    while allocated < target and guard < 10000:
        candidates = [i for i in active if quotas[i] < sizes[i]]
        if not candidates:
            break
        candidates.sort(key=lambda i: (-weights[i], -(sizes[i] - quotas[i])))
        quotas[candidates[0]] += 1
        allocated += 1
        guard += 1
    return quotas


def _count_failures_in_bounds(
    failures: list[list[Any]],
    bounds: list[tuple[float | None, float | None]],
) -> list[int]:
    """统计失效 fault_day 落在各层 [min,max] 内的条数（含边界）。"""
    counts = [0 for _ in bounds]
    for tag in failures:
        day = _fault_day(tag)
        if day is None:
            continue
        placed = False
        for idx, (d_min, d_max) in enumerate(bounds):
            if d_min is None or d_max is None:
                continue
            if d_min <= day <= d_max:
                counts[idx] += 1
                placed = True
                break
        if not placed:
            # 落在层间隙时归到最近层
            best_idx = None
            best_dist = None
            for idx, (d_min, d_max) in enumerate(bounds):
                if d_min is None or d_max is None:
                    continue
                if day < d_min:
                    dist = d_min - day
                elif day > d_max:
                    dist = day - d_max
                else:
                    dist = 0.0
                if best_dist is None or dist < best_dist:
                    best_dist = dist
                    best_idx = idx
            if best_idx is not None:
                counts[best_idx] += 1
    return counts


def _failure_based_downsample_censor(
    tags: list[list[Any]],
) -> tuple[list[list[Any]], dict[str, Any]]:
    """
    对照实验：fault_day 均分层后，按各层失效条数调节删失保留量（无权重）。

    FAILURE_KEEP_RULE:
      - inverse：失效多 → 少留删失（抬高该段风险，偏倚对照）
      - proportional：失效多 → 多留删失（另一对照）
    """
    rule = str(FAILURE_KEEP_RULE).strip().lower()
    if rule not in {"inverse", "proportional"}:
        rule = "inverse"

    failures = [tag for tag in tags if _is_failure(tag)]
    censors = [tag for tag in tags if _is_censor(tag)]
    others = [tag for tag in tags if not _is_failure(tag) and not _is_censor(tag)]
    n_f = len(failures)
    n_c = len(censors)
    k = max(1, int(CENSOR_TO_FAILURE_RATIO_K))
    target_c = min(n_c, int(round(k * n_f))) if n_f > 0 else n_c
    strata_count = max(1, int(CENSOR_STRATA))

    rule_desc = (
        "失效多的层少留删失（inverse，偏倚对照）"
        if rule == "inverse"
        else "失效多的层多留删失（proportional，对照）"
    )
    report = _empty_report("by_failure")
    report["summary_rows"] = [
        {"项": "mode", "值": "by_failure"},
        {"项": "FAILURE_KEEP_RULE", "值": rule},
        {"项": "对照说明", "值": rule_desc},
        {"项": "seed", "值": SAMPLE_SEED},
        {"项": "k", "值": k},
        {"项": "strata", "值": strata_count},
        {"项": "weighted", "值": False},
        {"项": "failure_count", "值": n_f},
        {"项": "censor_before", "值": n_c},
        {"项": "censor_target", "值": target_c},
        {"项": "censor_rate_before", "值": f"{n_c / max(n_f + n_c, 1):.4%}"},
        {
            "项": "抽样规则",
            "值": (
                f"失效全留；删失按 fault_day 均分层；各层配额按层内失效条数调节（{rule}）；"
                "层内无放回随机抽；无权重。本模式仅作对照，不建议作生产默认。"
            ),
        },
    ]

    kept_rows: list[dict[str, Any]] = []
    dropped_rows: list[dict[str, Any]] = []
    for tag in failures:
        kept_rows.append(
            _tag_to_row(tag, layer="failure", decision="是", reason="失效样本全留", weight=1.0)
        )
    for tag in others:
        kept_rows.append(
            _tag_to_row(
                tag,
                layer="other",
                decision="是",
                reason="非 failure/suspense，原样保留",
                weight=1.0,
            )
        )

    if n_c == 0 or target_c >= n_c:
        for tag in censors:
            kept_rows.append(
                _tag_to_row(
                    tag,
                    layer="censor_all",
                    decision="是",
                    reason="无需下采样，全部删失入选",
                    weight=1.0,
                )
            )
        report["summary_rows"].extend(
            [
                {"项": "downsample", "值": "否（删失数已不超过目标或无删失）"},
                {"项": "censor_after", "值": n_c},
                {"项": "censor_rate_after", "值": f"{n_c / max(n_f + n_c, 1):.4%}"},
                {"项": "fit_sample_count", "值": len(tags)},
            ]
        )
        report["strata_rows"] = [
            {
                "分层": "censor_all",
                "fault_day_min": None,
                "fault_day_max": None,
                "层内失效数F": n_f,
                "配额权重": None,
                "层内原删失数N": n_c,
                "层内抽取数n": n_c,
                "理论权重N/n": 1.0 if n_c else None,
                "说明": "未下采样",
            }
        ]
        report["kept_rows"] = kept_rows
        report["dropped_rows"] = dropped_rows
        report["all_rows"] = kept_rows + dropped_rows
        print(
            f"[CensorSampleExperiment] by_failure 无需下采样: failure={n_f}, censor={n_c}, k={k}",
            flush=True,
        )
        return tags, report

    scored = [(_fault_day(tag), tag) for tag in censors]
    missing = [tag for day, tag in scored if day is None]
    known = [(day, tag) for day, tag in scored if day is not None]
    rng = random.Random(SAMPLE_SEED)
    layer_of: dict[int, str] = {}
    strata_rows: list[dict[str, Any]] = []
    selected: list[list[Any]] = []
    selected_ids: set[int] = set()

    if not known:
        selected = rng.sample(censors, target_c)
        selected_ids = {id(t) for t in selected}
        for tag in censors:
            layer_of[id(tag)] = "L_missing_all"
        strata_rows.append(
            {
                "分层": "L_missing_all",
                "fault_day_min": None,
                "fault_day_max": None,
                "层内失效数F": n_f,
                "配额权重": None,
                "层内原删失数N": n_c,
                "层内抽取数n": target_c,
                "理论权重N/n": n_c / target_c if target_c else None,
                "说明": "全部缺 fault_day，退化为简单随机",
            }
        )
    else:
        known_sorted = sorted(known, key=lambda item: item[0])
        layer_buckets: list[list[list[Any]]] = [[] for _ in range(strata_count)]
        layer_days: list[list[float]] = [[] for _ in range(strata_count)]
        for index, (day, tag) in enumerate(known_sorted):
            bucket = min(strata_count - 1, index * strata_count // len(known_sorted))
            layer_buckets[bucket].append(tag)
            layer_days[bucket].append(float(day))
        if missing:
            layer_buckets[-1].extend(missing)
        for idx, bucket in enumerate(layer_buckets):
            for tag in bucket:
                layer_of[id(tag)] = f"L{idx}"

        bounds: list[tuple[float | None, float | None]] = []
        for idx in range(strata_count):
            days = layer_days[idx]
            bounds.append((min(days), max(days)) if days else (None, None))

        failure_counts = _count_failures_in_bounds(failures, bounds)
        if rule == "inverse":
            # 失效多 → 权重小 → 少留删失
            weights = [1.0 / (f + 1.0) for f in failure_counts]
            weight_note = "权重=1/(F+1)"
        else:
            # 失效多 → 权重大 → 多留删失；无失效层给极小正权重以免完全为 0
            weights = [float(f) + 0.1 for f in failure_counts]
            weight_note = "权重=F+0.1"

        sizes = [len(bucket) for bucket in layer_buckets]
        quotas = _allocate_quotas_by_weights(sizes, target_c, weights)

        for idx, bucket in enumerate(layer_buckets):
            if not bucket:
                continue
            take = quotas[idx]
            chosen = rng.sample(bucket, take) if take < len(bucket) else list(bucket)
            selected.extend(chosen)
            selected_ids.update(id(tag) for tag in chosen)
            days = layer_days[idx]
            note = (
                f"by_failure/{rule}：层内失效F={failure_counts[idx]}，{weight_note}={weights[idx]:.4f}；"
                f"均分层 {idx + 1}/{strata_count}"
            )
            if missing and idx == strata_count - 1:
                note += f"；含缺 fault_day {len(missing)} 条"
            strata_rows.append(
                {
                    "分层": f"L{idx}",
                    "fault_day_min": min(days) if days else None,
                    "fault_day_max": max(days) if days else None,
                    "层内失效数F": failure_counts[idx],
                    "配额权重": weights[idx],
                    "层内原删失数N": len(bucket),
                    "层内抽取数n": take,
                    "理论权重N/n": (len(bucket) / take) if take else None,
                    "说明": note,
                }
            )

    for tag in censors:
        layer_name = layer_of.get(id(tag), "censor")
        weight = None
        for s in strata_rows:
            if s["分层"] == layer_name:
                weight = s.get("理论权重N/n")
                break
        if id(tag) in selected_ids:
            kept_rows.append(
                _tag_to_row(
                    tag,
                    layer=layer_name,
                    decision="是",
                    reason=f"by_failure/{rule} 抽中",
                    weight=weight,
                )
            )
        else:
            dropped_rows.append(
                _tag_to_row(
                    tag,
                    layer=layer_name,
                    decision="否",
                    reason=f"by_failure/{rule} 未抽中",
                    weight=None,
                )
            )

    result = failures + selected + others
    report["summary_rows"].extend(
        [
            {"项": "downsample", "值": "是"},
            {"项": "censor_after", "值": len(selected)},
            {
                "项": "censor_rate_after",
                "值": f"{len(selected) / max(n_f + len(selected), 1):.4%}",
            },
            {"项": "fit_sample_count", "值": len(result)},
            {"项": "dropped_censor_count", "值": len(dropped_rows)},
        ]
    )
    report["strata_rows"] = strata_rows
    report["kept_rows"] = kept_rows
    report["dropped_rows"] = dropped_rows
    report["all_rows"] = kept_rows + dropped_rows

    print(
        f"[CensorSampleExperiment] by_failure rule={rule} seed={SAMPLE_SEED} k={k} "
        f"failure={n_f} censor={n_c}->{len(selected)}",
        flush=True,
    )
    return result, report


def _forecast_age_downsample_censor(
    tags: list[list[Any]],
    *,
    input_date: date | None = None,
) -> tuple[list[list[Any]], dict[str, Any]]:
    """
    E3：fault_day 均分层后，按预测窗车队年龄覆盖重要性分配各层删失配额（无权重拟合）。
    若未注入预测上下文，回退到 E1 stratified。
    """
    point_a = _forecast_age_context.get("point_a") or input_date
    point_b = _forecast_age_context.get("point_b")
    online_by_product = _forecast_age_context.get("online_by_product") or {}

    if point_a is None or point_b is None or not online_by_product:
        print(
            "[CensorSampleExperiment] forecast_age 缺少窗口/上线日上下文，回退 stratified",
            flush=True,
        )
        result, report = _stratified_downsample_censor(tags)
        report["mode"] = "forecast_age_fallback_stratified"
        report["summary_rows"].insert(
            0,
            {
                "项": "fallback",
                "值": "无 point_a/point_b/online_by_product，已按 E1 stratified 执行",
            },
        )
        return result, report

    failures = [tag for tag in tags if _is_failure(tag)]
    censors = [tag for tag in tags if _is_censor(tag)]
    others = [tag for tag in tags if not _is_failure(tag) and not _is_censor(tag)]
    n_f = len(failures)
    n_c = len(censors)
    k = max(1, int(CENSOR_TO_FAILURE_RATIO_K))
    target_c = min(n_c, int(round(k * n_f))) if n_f > 0 else n_c
    strata_count = max(1, int(CENSOR_STRATA))

    report = _empty_report("forecast_age")
    report["summary_rows"] = [
        {"项": "mode", "值": "forecast_age"},
        {"项": "seed", "值": SAMPLE_SEED},
        {"项": "k", "值": k},
        {"项": "strata", "值": strata_count},
        {"项": "weighted", "值": False},
        {"项": "point_a", "值": str(point_a)},
        {"项": "point_b", "值": str(point_b)},
        {"项": "online_units", "值": len(online_by_product)},
        {"项": "failure_count", "值": n_f},
        {"项": "censor_before", "值": n_c},
        {"项": "censor_target", "值": target_c},
        {"项": "censor_rate_before", "值": f"{n_c / max(n_f + n_c, 1):.4%}"},
        {
            "项": "抽样规则",
            "值": (
                "失效全留；删失按 fault_day 均分为多层；"
                "各层抽取数按预测窗内车队年龄与该层重叠的「车-天」重要性分配；"
                "层内无放回随机抽；当前无权重。"
            ),
        },
    ]

    kept_rows: list[dict[str, Any]] = []
    dropped_rows: list[dict[str, Any]] = []
    for tag in failures:
        kept_rows.append(
            _tag_to_row(tag, layer="failure", decision="是", reason="失效样本全留", weight=1.0)
        )
    for tag in others:
        kept_rows.append(
            _tag_to_row(
                tag,
                layer="other",
                decision="是",
                reason="非 failure/suspense，原样保留",
                weight=1.0,
            )
        )

    if n_c == 0 or target_c >= n_c:
        for tag in censors:
            kept_rows.append(
                _tag_to_row(
                    tag,
                    layer="censor_all",
                    decision="是",
                    reason="无需下采样，全部删失入选",
                    weight=1.0,
                )
            )
        report["summary_rows"].extend(
            [
                {"项": "downsample", "值": "否（删失数已不超过目标或无删失）"},
                {"项": "censor_after", "值": n_c},
                {"项": "censor_rate_after", "值": f"{n_c / max(n_f + n_c, 1):.4%}"},
                {"项": "fit_sample_count", "值": len(tags)},
            ]
        )
        report["strata_rows"] = [
            {
                "分层": "censor_all",
                "fault_day_min": None,
                "fault_day_max": None,
                "预测重要性I": None,
                "层内原删失数N": n_c,
                "层内抽取数n": n_c,
                "理论权重N/n": 1.0 if n_c else None,
                "说明": "未下采样",
            }
        ]
        report["kept_rows"] = kept_rows
        report["dropped_rows"] = dropped_rows
        report["all_rows"] = kept_rows + dropped_rows
        print(
            f"[CensorSampleExperiment] forecast_age 无需下采样: failure={n_f}, censor={n_c}, k={k}",
            flush=True,
        )
        return tags, report

    scored = [(_fault_day(tag), tag) for tag in censors]
    missing = [tag for day, tag in scored if day is None]
    known = [(day, tag) for day, tag in scored if day is not None]
    rng = random.Random(SAMPLE_SEED)
    layer_of: dict[int, str] = {}
    strata_rows: list[dict[str, Any]] = []
    selected: list[list[Any]] = []
    selected_ids: set[int] = set()

    if not known:
        selected = rng.sample(censors, target_c)
        selected_ids = {id(t) for t in selected}
        for tag in censors:
            layer_of[id(tag)] = "L_missing_all"
        strata_rows.append(
            {
                "分层": "L_missing_all",
                "fault_day_min": None,
                "fault_day_max": None,
                "预测重要性I": 0.0,
                "层内原删失数N": n_c,
                "层内抽取数n": target_c,
                "理论权重N/n": n_c / target_c if target_c else None,
                "说明": "全部缺 fault_day，退化为简单随机",
            }
        )
    else:
        known_sorted = sorted(known, key=lambda item: item[0])
        layer_buckets: list[list[list[Any]]] = [[] for _ in range(strata_count)]
        layer_days: list[list[float]] = [[] for _ in range(strata_count)]
        for index, (day, tag) in enumerate(known_sorted):
            bucket = min(strata_count - 1, index * strata_count // len(known_sorted))
            layer_buckets[bucket].append(tag)
            layer_days[bucket].append(float(day))
        if missing:
            layer_buckets[-1].extend(missing)
        for idx, bucket in enumerate(layer_buckets):
            for tag in bucket:
                layer_of[id(tag)] = f"L{idx}"

        bounds: list[tuple[float | None, float | None]] = []
        for idx in range(strata_count):
            days = layer_days[idx]
            bounds.append((min(days), max(days)) if days else (None, None))

        importance = _forecast_importance_by_layer(
            bounds,
            point_a=point_a,
            point_b=point_b,
            online_by_product=online_by_product,
        )
        sizes = [len(bucket) for bucket in layer_buckets]
        quotas = _allocate_quotas_by_weights(sizes, target_c, importance)

        for idx, bucket in enumerate(layer_buckets):
            if not bucket:
                continue
            take = quotas[idx]
            chosen = rng.sample(bucket, take) if take < len(bucket) else list(bucket)
            selected.extend(chosen)
            selected_ids.update(id(tag) for tag in chosen)
            days = layer_days[idx]
            note = (
                f"E3：配额∝预测窗年龄重叠；I={importance[idx]:.2f}；"
                f"均分层 {idx + 1}/{strata_count}"
            )
            if missing and idx == strata_count - 1:
                note += f"；含缺 fault_day {len(missing)} 条"
            strata_rows.append(
                {
                    "分层": f"L{idx}",
                    "fault_day_min": min(days) if days else None,
                    "fault_day_max": max(days) if days else None,
                    "预测重要性I": importance[idx],
                    "层内原删失数N": len(bucket),
                    "层内抽取数n": take,
                    "理论权重N/n": (len(bucket) / take) if take else None,
                    "说明": note,
                }
            )

    for tag in censors:
        layer_name = layer_of.get(id(tag), "censor")
        weight = None
        for s in strata_rows:
            if s["分层"] == layer_name:
                weight = s.get("理论权重N/n")
                break
        if id(tag) in selected_ids:
            kept_rows.append(
                _tag_to_row(
                    tag,
                    layer=layer_name,
                    decision="是",
                    reason="E3 按预测年龄重要性抽中",
                    weight=weight,
                )
            )
        else:
            dropped_rows.append(
                _tag_to_row(
                    tag,
                    layer=layer_name,
                    decision="否",
                    reason="E3 未抽中",
                    weight=None,
                )
            )

    result = failures + selected + others
    report["summary_rows"].extend(
        [
            {"项": "downsample", "值": "是"},
            {"项": "censor_after", "值": len(selected)},
            {
                "项": "censor_rate_after",
                "值": f"{len(selected) / max(n_f + len(selected), 1):.4%}",
            },
            {"项": "fit_sample_count", "值": len(result)},
            {"项": "dropped_censor_count", "值": len(dropped_rows)},
            {
                "项": "importance_sum",
                "值": sum(float(s.get("预测重要性I") or 0) for s in strata_rows),
            },
        ]
    )
    report["strata_rows"] = strata_rows
    report["kept_rows"] = kept_rows
    report["dropped_rows"] = dropped_rows
    report["all_rows"] = kept_rows + dropped_rows

    print(
        f"[CensorSampleExperiment] forecast_age seed={SAMPLE_SEED} k={k} "
        f"failure={n_f} censor={n_c}->{len(selected)} "
        f"units={len(online_by_product)} window={point_a}~{point_b}",
        flush=True,
    )
    return result, report


def _filter_min_age(
    tags: list[list[Any]],
    *,
    input_date: date | None = None,
) -> tuple[list[list[Any]], dict[str, Any]]:
    t0 = max(0, int(MIN_AGE_DAYS_T0))
    report = _empty_report("min_age")
    report["summary_rows"] = [
        {"项": "mode", "值": "min_age"},
        {"项": "T0_days", "值": t0},
        {"项": "input_date", "值": str(input_date) if input_date else ""},
        {
            "项": "抽样规则",
            "值": (
                f"保留 fault_day_1>={t0} 的样本；"
                f"若有截点日，再要求 life_cycle_time <= input_date-{t0} 天。"
            ),
        },
        {"项": "tags_before", "值": len(tags)},
    ]

    kept: list[list[Any]] = []
    kept_rows: list[dict[str, Any]] = []
    dropped_rows: list[dict[str, Any]] = []
    latest_start = (
        input_date - timedelta(days=t0) if input_date is not None else None
    )

    for tag in tags:
        day = _fault_day(tag)
        start = _parse_day(
            tag[_IDX_LIFE_CYCLE] if len(tag) > _IDX_LIFE_CYCLE else None
        )
        if day is None or day < t0:
            row = _tag_to_row(
                tag,
                layer="min_age",
                decision="否",
                reason=f"fault_day_1<{t0} 或缺失",
            )
            dropped_rows.append(row)
            continue
        if latest_start is not None and start is not None and start > latest_start:
            row = _tag_to_row(
                tag,
                layer="min_age",
                decision="否",
                reason=f"life_cycle_time晚于截点前{t0}天({latest_start})",
            )
            dropped_rows.append(row)
            continue
        kept.append(tag)
        row = _tag_to_row(
            tag,
            layer="min_age",
            decision="是",
            reason="满足最短观察期入样",
            weight=1.0,
        )
        kept_rows.append(row)

    n_f = sum(1 for tag in kept if _is_failure(tag))
    n_c = sum(1 for tag in kept if _is_censor(tag))
    report["summary_rows"].extend(
        [
            {"项": "kept", "值": len(kept)},
            {"项": "dropped", "值": len(dropped_rows)},
            {"项": "failure_kept", "值": n_f},
            {"项": "censor_kept", "值": n_c},
        ]
    )
    report["strata_rows"] = [
        {
            "分层": "min_age",
            "fault_day_min": t0,
            "fault_day_max": None,
            "层内原删失数N": len(tags),
            "层内抽取数n": len(kept),
            "理论权重N/n": None,
            "说明": f"T0={t0}, latest_start={latest_start}",
        }
    ]
    report["kept_rows"] = kept_rows
    report["dropped_rows"] = dropped_rows
    report["all_rows"] = kept_rows + dropped_rows

    print(
        f"[CensorSampleExperiment] min_age T0={t0} input_date={input_date} "
        f"kept={len(kept)} dropped={len(dropped_rows)} failure={n_f} censor={n_c}",
        flush=True,
    )
    return kept, report


def _export_sample_workbook(
    report: dict[str, Any],
    *,
    model: str | None,
    part: str | None,
    product_config_code: str | None,
    input_date: date | None,
) -> None:
    model_name = (model or "unknown_model").strip() or "unknown_model"
    part_name = (part or "unknown_part").strip() or "unknown_part"
    config = (product_config_code or "NA").strip() or "NA"
    date_part = input_date.isoformat() if input_date else "no_date"
    mode = str(report.get("mode", "unknown"))
    # by_failure 时把 inverse/proportional 写进文件名，避免和预测 Excel 手改名混淆
    mode_suffix = mode
    if mode == "by_failure":
        rule = str(FAILURE_KEEP_RULE).strip().lower() or "inverse"
        mode_suffix = f"by_failure_{rule}"

    out_dir = _OUTPUT_DIR / model_name
    out_dir.mkdir(parents=True, exist_ok=True)
    file_name = (
        f"censor_sample_{model_name}_{config}_{part_name}_{date_part}_{mode_suffix}.xlsx"
    )
    output_path = out_dir / file_name

    summary_df = pd.DataFrame(report.get("summary_rows") or [])
    # 补充上下文
    context = pd.DataFrame(
        [
            {"项": "model", "值": model_name},
            {"项": "product_config_code", "值": config},
            {"项": "part", "值": part_name},
            {"项": "input_date", "值": date_part},
            {"项": "export_path", "值": str(output_path)},
        ]
    )
    summary_df = pd.concat([context, summary_df], ignore_index=True)

    strata_df = pd.DataFrame(report.get("strata_rows") or [])
    kept_df = pd.DataFrame(report.get("kept_rows") or [])
    dropped_df = pd.DataFrame(report.get("dropped_rows") or [])
    all_df = pd.DataFrame(report.get("all_rows") or [])

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        summary_df.to_excel(writer, sheet_name="抽样说明", index=False)
        strata_df.to_excel(writer, sheet_name="分层配额", index=False)
        kept_df.to_excel(writer, sheet_name="入选拟合样本", index=False)
        dropped_df.to_excel(writer, sheet_name="落选样本", index=False)
        all_df.to_excel(writer, sheet_name="全部样本标记", index=False)

    log.info("[CensorSampleExperiment] 已导出抽样明细 {}", output_path)
    print(f"[CensorSampleExperiment] 抽样明细已写入 {output_path}", flush=True)
