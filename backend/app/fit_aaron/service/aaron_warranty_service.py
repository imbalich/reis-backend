#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""从 weibull-dome/weibull 移植的质保期判定。供 Aaron 打标在 is_consider_zhibao=True 时生成 is_zhibao。"""

from datetime import date
from typing import Any

import pandas as pd

from backend.common.log import log


def _standardize_repair_levels(repair_levels_list):
    """与 aaron_part_data_service.standardize_repair_levels / demo stand_repair_level 一致。"""
    mapping_dict = {
        "三级修": "首轮三级修",
        "首轮三级修改制": "首轮三级修",
        "次轮三级修改制": "次轮三级修",
        "三级三级修": "三轮三级修",
        "三次三级修": "三轮三级修",
        "三轮三级修改制": "三轮三级修",
        "首轮四级修改制": "首轮四级修",
        "次轮四级修改制": "次轮四级修",
        "首轮五级修改制": "首轮五级修",
        "次轮五级修改制": "次轮五级修",
        "四轮五级修改制": "四轮五级修",
        "首轮C4修": "C4",
        "C4扩大": "C4",
        "二年检": "C4",
        "次轮C4修": "2C4",
        "二次二年检": "2C4",
        "首轮C5修": "C5",
        "四年检": "C5",
        "架修": "架修-1",
        "大修": "大修-1",
    }
    return [mapping_dict.get(level, level) for level in repair_levels_list]


def resolve_zhibao_level(large_class: str | None, repair_priod: str | None) -> str | None:
    """按产品大类与维修周期字符串确定质保对照修级，逻辑对齐 main_new.py。"""
    rp = str(repair_priod or "")
    large_class = large_class or ""
    if large_class == "电力电子装置":
        if "C" in rp:
            return "C6"
        if "D" in rp:
            return "D5"
        if "级修" in rp:
            return "首轮四级修"
        return None
    if large_class == "电机":
        if "C" in rp:
            return "C5"
        # D 系电机（如 D4/D5/D6）：与电力电子一致取 D5 作质保基数修级
        if "D" in rp:
            return "D5"
        if "级修" in rp:
            return "首轮三级修"
        return None
    return None


def filter_repair_interval_for_zhibao(
    repair_interval: pd.DataFrame,
    zhibao_level: str | None,
) -> pd.DataFrame:
    """按质保修级过滤理论修程表：保留基数年整数倍阶段，并保留新造。"""
    if repair_interval is None or repair_interval.empty:
        return pd.DataFrame(columns=["repair_levels", "repair_years"])

    frame = repair_interval.copy()
    if zhibao_level is None:
        return frame[frame["repair_levels"] == "新造"].copy()

    base_year_row = frame[frame["repair_levels"] == zhibao_level]
    if base_year_row.empty:
        return frame[frame["repair_levels"] == "新造"].copy()

    base_years = float(base_year_row.iloc[0]["repair_years"])
    if base_years == 0:
        return frame[frame["repair_levels"] == "新造"].copy()

    return frame[
        (frame["repair_years"] % base_years == 0) | (frame["repair_levels"] == "新造")
    ].copy()


def pick_repair_inter(filtered_repair: pd.DataFrame) -> float | None:
    """
    demo 取 filtered_repair['repair_years'].iloc[1] 作为跳修间隔年。
    通常第 0 行是新造(0)，第 1 行是首个质保修级年数。
    """
    if filtered_repair is None or len(filtered_repair) < 2:
        return None
    value = filtered_repair["repair_years"].iloc[1]
    if pd.isna(value):
        return None
    return float(value)


def analyze_all_identifiers1(
    repair_inter: float,
    despatch_data: pd.DataFrame,
    filtered_repair: pd.DataFrame,
    input_date: date | str | None = None,
) -> pd.DataFrame:
    """
    批量质保分析。从 weibull-dome/weibull/is_warranty_period.py 迁移，去掉调试 print。
    """
    now = pd.to_datetime(input_date) if input_date else pd.Timestamp.now()
    theory_list = filtered_repair.to_dict("records")

    despatch_data = despatch_data.copy()
    despatch_data["life_cycle_time"] = pd.to_datetime(
        despatch_data["life_cycle_time"], errors="coerce"
    )

    all_final_rows: list[dict[str, Any]] = []

    for identifier, group in despatch_data.groupby("identifier"):
        history = dict(zip(group["repair_level"], group["life_cycle_time"]))
        current_id_results: list[dict[str, Any]] = []
        last_legal_actual_time = None

        for i, item in enumerate(theory_list):
            lvl = item["repair_levels"]
            theory_yr = item["repair_years"]
            actual_time = history.get(lvl)

            if actual_time is not None and pd.notna(last_legal_actual_time):
                if actual_time < last_legal_actual_time:
                    actual_time = None

            if actual_time is not None and pd.notna(actual_time):
                last_legal_actual_time = actual_time

            prev_actual_time, prev_theory_yr = None, 0
            for j in range(i - 1, -1, -1):
                p_lvl = theory_list[j]["repair_levels"]
                if p_lvl in history and pd.notna(history[p_lvl]):
                    prev_actual_time = history[p_lvl]
                    prev_theory_yr = theory_list[j]["repair_years"]
                    break

            deadline = None
            if prev_actual_time is not None and pd.notna(prev_actual_time):
                interval_yr = float(theory_yr) - float(prev_theory_yr)
                deadline = prev_actual_time + pd.Timedelta(days=interval_yr * 365.25)

            status, reason = "", ""

            if lvl == "新造":
                status, reason = "在保", "初始修程强制在保"
            elif actual_time is not None and pd.notna(actual_time):
                status, reason = "在保", "有发运记录"
            else:
                later_theory = theory_list[i + 1 :]
                next_hit = next(
                    (t for t in later_theory if t["repair_levels"] in history),
                    None,
                )

                if next_hit:
                    next_actual_time = history[next_hit["repair_levels"]]
                    last_stage_is_expired = False
                    if i > 0 and current_id_results:
                        if current_id_results[i - 1]["status"] == "出质保":
                            last_stage_is_expired = True

                    if (
                        last_stage_is_expired
                        and current_id_results[i - 1]["deadline"] is not None
                    ):
                        base_time = current_id_results[i - 1]["deadline"]
                    else:
                        base_time = prev_actual_time

                    if base_time is not None and pd.notna(base_time):
                        actual_gap = (next_actual_time - base_time).days / 365.25
                        if actual_gap < repair_inter:
                            status = "不适用"
                            reason = (
                                f"修程合并/覆盖 (实际间隔{actual_gap:.2f}年 < {repair_inter}年)"
                            )
                        else:
                            status, reason = "出质保", "跳修"
                    else:
                        status, reason = "不适用", "前置记录缺失导致的跳修"
                elif deadline is not None and now > (
                    deadline + pd.Timedelta(days=180)
                ):
                    status, reason = "出质保", "已超过维修期限"
                else:
                    break

            current_id_results.append(
                {
                    "identifier": identifier,
                    "repair_level": lvl,
                    "theory_years": theory_yr,
                    "actual_time": actual_time,
                    "deadline": deadline,
                    "status": status,
                    "reason": reason,
                    "repair_interval": repair_inter,
                }
            )

        for res in current_id_results:
            formatted_res = res.copy()
            if formatted_res["actual_time"] is not None and pd.notna(
                formatted_res["actual_time"]
            ):
                formatted_res["actual_time"] = formatted_res["actual_time"].strftime(
                    "%Y/%m/%d"
                )
            else:
                formatted_res["actual_time"] = None
            if formatted_res["deadline"] is not None and pd.notna(
                formatted_res["deadline"]
            ):
                formatted_res["deadline"] = formatted_res["deadline"].strftime("%Y/%m/%d")
            else:
                formatted_res["deadline"] = None
            all_final_rows.append(formatted_res)

    return pd.DataFrame(all_final_rows)


def build_is_zhibao_dataframe(
    *,
    product: Any,
    repair_interval_df: pd.DataFrame,
    despatch_repair_df: pd.DataFrame,
    input_date: date,
) -> pd.DataFrame:
    """
    对齐 main_new.py：选质保修级 → 过滤修程表 → 批量分析 → 只保留 status==出质保。
    失败或数据不足时返回空表，调用方可继续按不考虑质保处理。
    """
    empty = pd.DataFrame(
        columns=[
            "identifier",
            "repair_level",
            "theory_years",
            "actual_time",
            "deadline",
            "status",
            "reason",
            "repair_interval",
        ]
    )
    if product is None:
        return empty
    if repair_interval_df is None or repair_interval_df.empty:
        log.warning("[Aaron质保] 修程间隔表为空，跳过质保计算")
        return empty
    if despatch_repair_df is None or despatch_repair_df.empty:
        log.warning("[Aaron质保] 发运修程数据为空，跳过质保计算")
        return empty

    large_class = getattr(product, "large_class", None)
    repair_priod = getattr(product, "repair_priod", None)
    zhibao_level = resolve_zhibao_level(large_class, repair_priod)
    filtered_repair = filter_repair_interval_for_zhibao(repair_interval_df, zhibao_level)
    if filtered_repair.empty:
        log.warning(
            "[Aaron质保] 过滤后修程为空 large_class={} repair_priod={} level={}",
            large_class,
            repair_priod,
            zhibao_level,
        )
        return empty

    filtered_repair = filtered_repair.sort_values("repair_years").reset_index(drop=True)
    repair_inter = pick_repair_inter(filtered_repair)
    if repair_inter is None:
        log.warning("[Aaron质保] 无法取得 repair_inter，跳过质保计算")
        return empty

    despatch_data = despatch_repair_df.copy()
    if "repair_level" in despatch_data.columns:
        despatch_data["repair_level"] = _standardize_repair_levels(
            despatch_data["repair_level"].tolist()
        )

    is_zhibao = analyze_all_identifiers1(
        repair_inter,
        despatch_data,
        filtered_repair,
        input_date=input_date,
    )
    if is_zhibao is None or is_zhibao.empty:
        return empty

    out = is_zhibao[is_zhibao["status"] == "出质保"].copy()
    log.info(
        "[Aaron质保] large_class={} level={} repair_inter={} 出质保行数={}",
        large_class,
        zhibao_level,
        repair_inter,
        len(out),
    )
    return out
