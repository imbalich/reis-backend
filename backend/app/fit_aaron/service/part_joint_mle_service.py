# -*- coding: utf-8 -*-
"""
零部件级联合 MLE 优化与部署α落库服务。
复用 forecast_joint_mle_sf_export 算法：
1. 取出 Fit_Everything 拟合落库的候选分布，选出 BIC 最优分布；
2. 联合近三年故障与寿命样本优化 theta 部署；
3. 将部署方案的部署α写入 scale_a（用于 R(t)^a 放缩）；
4. 覆盖更新 fit_part 中对应记录，标记 optimizer='joint_mle'，写入 scale_a 并置顶 BIC。
"""

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Sequence

import numpy as np
import pandas as pd
from sqlalchemy import func, select, text

from backend.app.datamanage.model import FailureModel
from backend.app.fit.crud.crud_fit_part import fit_part_dao
from backend.app.fit.crud.crud_fit_product import fit_product_dao
from backend.app.fit.schema.fit_param import FitCheckType, FitMethodType
from backend.app.fit_aaron.service.product_strategy_service import PRODUCT_PART_KEY
from backend.app.fit_aaron.service.joint_mle import (
    JointMleResult,
    enable_joint_mle,
    fit_joint_mle,
)
from backend.app.fit_aaron.service.joint_mle.count_likelihood import (
    YearExposure,
    year_weight,
)
from backend.app.fit_aaron.service.joint_mle.distributions import (
    downgrade_3p_name,
    theta_to_param_dict,
)
from backend.app.fit_aaron.service.joint_mle.life_likelihood import (
    split_tags_to_life_samples,
)
from backend.app.fit_aaron.service.joint_mle.thin_alpha import (
    expected_count_with_alpha,
    select_thin_alpha,
)
from backend.app.fit_aaron.utils.time_utils import dateutils
from backend.app.forecast.schema.forecast_param import PartCurveResult
from backend.app.forecast.service.part_forecast_service import part_forecast_service
from backend.common.log import log
from backend.common.product_config import (
    apply_product_config_code_filter,
    normalize_product_config_code,
)
from backend.database.db import async_db_session

YEAR_DECAY = 0.05
MIN_REL_IMPROVE = 0.02
KAPPA_MULTS = (0.1, 1.0, 10.0, 100.0)
MAX_LIFE_WORSEN_REL = 0.10
GAMMA_MAX = 2000.0
ALPHA_SAFE_MIN = 0.2
ALPHA_SAFE_MAX = 3.0
ALPHA_SEARCH_MAX = 2.5
ALPHA_IMPROVE_REL = 0.02
APPLY_AGING_ALPHA1_AFTER_SELECT = True
AGING_PRED_OVER_EXPOSURE_MAX = 1.5
AGING_PRED_YOY_MIN = 0.20


def resolve_cutoff_year(cutoff: str | date | None) -> int:
    if not cutoff:
        return date.today().year
    if isinstance(cutoff, date):
        return cutoff.year
    try:
        return dateutils.validate_and_parse_date(cutoff).year
    except Exception:
        return date.today().year


def build_count_tune_windows(cutoff: str | date | None) -> list[tuple[str, str, str]]:
    y = resolve_cutoff_year(cutoff)
    return [
        (str(y - 1), f"{y - 1}-01-01", f"{y}-01-01"),
        (str(y - 2), f"{y - 2}-01-01", f"{y - 1}-01-01"),
        (str(y - 3), f"{y - 3}-01-01", f"{y - 2}-01-01"),
    ]


def build_forward_window(cutoff: str | date | None) -> tuple[str, str, str]:
    y = resolve_cutoff_year(cutoff)
    return (str(y), f"{y}-01-01", f"{y + 1}-01-01")


def _window_year(label: str) -> int:
    return int(str(label)[:4])


def exposure_hours(exp: YearExposure) -> float:
    if exp.start_hours.size == 0:
        return 0.0
    delta = np.clip(
        np.asarray(exp.end_hours, dtype=float) - np.asarray(exp.start_hours, dtype=float),
        0.0,
        None,
    )
    return float(exp.bom_quantity) * float(np.sum(delta))


def predict_exposure(
    distribution: str,
    theta: np.ndarray,
    exp: YearExposure,
    alpha: float = 1.0,
) -> float:
    return expected_count_with_alpha(distribution, theta, exp, alpha)


def aging_overshoot(
    dist_name: str,
    theta: np.ndarray,
    alpha: float,
    tune_last: YearExposure,
    forward: YearExposure,
) -> tuple[bool, str]:
    p0 = predict_exposure(dist_name, theta, tune_last, alpha)
    p1 = predict_exposure(dist_name, theta, forward, alpha)
    e0 = exposure_hours(tune_last)
    e1 = exposure_hours(forward)
    if p0 <= 1e-9 or e0 <= 1e-9:
        return False, ""
    pred_g = float(p1) / float(p0)
    exp_g = float(e1) / float(e0)
    if pred_g - 1.0 < AGING_PRED_YOY_MIN:
        return False, ""
    ratio = pred_g / max(exp_g, 1e-9)
    if ratio > AGING_PRED_OVER_EXPOSURE_MAX:
        msg = (
            f"老化外推: 预测×{pred_g:.2f}/暴露×{exp_g:.2f}={ratio:.2f}"
            f">{AGING_PRED_OVER_EXPOSURE_MAX:g}"
            f"（{tune_last.label}→{forward.label}）"
        )
        return True, msg
    return False, ""


def _tune_wape(
    dist_name: str,
    theta: np.ndarray,
    alpha: float,
    exposures: list[YearExposure],
    *,
    year_decay: float = YEAR_DECAY,
) -> float | None:
    if not exposures:
        return None
    ref_year = max(int(exp.year) for exp in exposures)
    num = 0.0
    den = 0.0
    for exp in exposures:
        w = year_weight(exp.year, ref_year=ref_year, decay=year_decay)
        pred = predict_exposure(dist_name, theta, exp, alpha)
        act = float(exp.actual)
        num += w * abs(float(pred) - act)
        den += w * abs(act)
    if den <= 0:
        return None
    return float(num / den)


def pick_deploy_by_tune(
    dist_name: str,
    theta0: np.ndarray,
    theta_joint: np.ndarray,
    a0: float,
    aj: float,
    tune_exps: list[YearExposure],
) -> tuple[str, np.ndarray, float, float | None]:
    cands = [
        ("θ0+α1", theta0, 1.0),
        ("θ0+薄α", theta0, float(a0)),
        ("θ联合+α1", theta_joint, 1.0),
        ("θ联合+薄α", theta_joint, float(aj)),
    ]
    uniq: list[tuple[str, np.ndarray, float]] = []
    seen: set[tuple[str, float]] = set()
    for name, th, al in cands:
        key = (name.split("+")[0], round(float(al), 6))
        if key in seen:
            continue
        seen.add(key)
        uniq.append((name, th, al))
    scored: list[tuple[float, str, np.ndarray, float]] = []
    for name, th, al in uniq:
        w = _tune_wape(dist_name, th, al, tune_exps)
        if w is None:
            continue
        scored.append((w, name, th, al))
    if not scored:
        return "θ联合+薄α", theta_joint, float(aj), None
    scored.sort(key=lambda x: x[0])
    w, name, th, al = scored[0]
    return name, th, al, w


def find_fallback_2p(
    curve: PartCurveResult,
    curves: list[PartCurveResult],
) -> PartCurveResult | None:
    name_2p = downgrade_3p_name(curve.distribution)
    if not name_2p:
        return None
    for c in curves:
        if str(c.distribution) == name_2p:
            return c
    return None


@dataclass
class DeployResult:
    seed_distribution: str
    seed_bic: float | None
    result: JointMleResult
    dist_name: str
    theta0: np.ndarray
    theta_joint: np.ndarray
    deploy_name: str
    theta_deploy: np.ndarray
    alpha_deploy: float
    deploy_wape: float | None
    gate_msg: str
    a0: float
    aj: float


def _finite_or_none(v) -> float | None:
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x):
        return None
    return x


def fit_everything_results_to_curves(
    fit_results: pd.DataFrame,
    *,
    model: str,
    part: str,
    input_date: date,
    product_config_code: str | None = None,
) -> list[PartCurveResult]:
    """把 Fit_Everything.results 转成 PartCurveResult，供内存联合 MLE 使用。"""
    curves: list[PartCurveResult] = []
    for _, row in fit_results.iterrows():
        dist = str(row.get("Distribution", "")).strip()
        if not dist:
            continue
        curves.append(
            PartCurveResult(
                group_id=f"mem-{model}-{part}-{input_date.isoformat()}",
                model=model,
                product_config_code=product_config_code,
                part=part,
                input_date=input_date,
                method="MLE",
                distribution=dist,
                alpha=_finite_or_none(row.get("Alpha")),
                beta=_finite_or_none(row.get("Beta")),
                gamma=_finite_or_none(row.get("Gamma")),
                alpha_1=_finite_or_none(row.get("Alpha 1")),
                beta_1=_finite_or_none(row.get("Beta 1")),
                alpha_2=_finite_or_none(row.get("Alpha 2")),
                beta_2=_finite_or_none(row.get("Beta 2")),
                proportion_1=_finite_or_none(row.get("Proportion 1")),
                ds=_finite_or_none(row.get("DS")),
                mu=_finite_or_none(row.get("Mu")),
                sigma=_finite_or_none(row.get("Sigma")),
                lambda_=_finite_or_none(row.get("Lambda")),
                log_likelihood=_finite_or_none(row.get("Log-likelihood")),
                aicc=_finite_or_none(row.get("AICc")),
                bic=_finite_or_none(row.get("BIC")),
                ad=_finite_or_none(row.get("AD")),
                optimizer=None,
                source=True,
            )
        )
    return curves


def fit_and_deploy(
    curve: PartCurveResult,
    curves: list[PartCurveResult],
    *,
    failures: np.ndarray,
    suspensions: np.ndarray,
    tune_exps: list[YearExposure],
    forward_exps: list[YearExposure],
) -> DeployResult:
    fallback_2p = find_fallback_2p(curve, curves)
    result = fit_joint_mle(
        curve,
        failures,
        suspensions,
        tune_exps,
        year_decay=YEAR_DECAY,
        kappa="auto",
        kappa_mults=KAPPA_MULTS,
        gamma_max=GAMMA_MAX,
        max_life_worsen_rel=MAX_LIFE_WORSEN_REL,
        require_tune_improve=True,
        min_rel_improve=MIN_REL_IMPROVE,
        fallback_2p_curve=fallback_2p,
        allow_downgrade_3p=True,
    )
    dist_name = result.distribution
    theta0 = result.theta0
    theta_joint = result.theta_star
    alpha0 = select_thin_alpha(
        dist_name,
        theta0,
        tune_exps,
        year_decay=YEAR_DECAY,
        alpha_max=ALPHA_SEARCH_MAX,
        safe_min=ALPHA_SAFE_MIN,
        safe_max=ALPHA_SAFE_MAX,
        improve_rel=ALPHA_IMPROVE_REL,
    )
    alpha_j = select_thin_alpha(
        dist_name,
        theta_joint,
        tune_exps,
        year_decay=YEAR_DECAY,
        alpha_max=ALPHA_SEARCH_MAX,
        safe_min=ALPHA_SAFE_MIN,
        safe_max=ALPHA_SAFE_MAX,
        improve_rel=ALPHA_IMPROVE_REL,
    )
    a0 = float(alpha0.alpha_online)
    aj = float(alpha_j.alpha_online)
    deploy_name, theta_deploy, alpha_deploy, deploy_wape = pick_deploy_by_tune(
        dist_name, theta0, theta_joint, a0, aj, tune_exps
    )
    gate_msg = ""
    if (
        APPLY_AGING_ALPHA1_AFTER_SELECT
        and forward_exps
        and tune_exps
        and abs(float(alpha_deploy) - 1.0) > 1e-12
    ):
        tune_last = max(tune_exps, key=lambda e: int(e.year))
        over, aging_msg = aging_overshoot(
            dist_name,
            theta_deploy,
            float(alpha_deploy),
            tune_last,
            forward_exps[0],
        )
        if over:
            old_a = float(alpha_deploy)
            if "联合" in deploy_name:
                deploy_name, theta_deploy = "θ联合+α1", theta_joint
            else:
                deploy_name, theta_deploy = "θ0+α1", theta0
            alpha_deploy = 1.0
            gate_msg = f"选型后老化α→1(原α={old_a:g})←{aging_msg}"
            deploy_wape = _tune_wape(dist_name, theta_deploy, 1.0, tune_exps)

    return DeployResult(
        seed_distribution=str(curve.distribution),
        seed_bic=None if curve.bic is None else float(curve.bic),
        result=result,
        dist_name=dist_name,
        theta0=theta0,
        theta_joint=theta_joint,
        deploy_name=deploy_name,
        theta_deploy=theta_deploy,
        alpha_deploy=float(alpha_deploy),
        deploy_wape=deploy_wape,
        gate_msg=gate_msg,
        a0=a0,
        aj=aj,
    )


async def count_window_failures(
    model: str,
    product_config_code: str | None,
    part: str | None,
    start: str,
    end: str,
) -> int:
    """部件按物料码计数；整机(part 为空或整机键)按型号级计数。"""
    async with async_db_session() as db:
        where_list = [
            FailureModel.product_model == model,
            FailureModel.is_zero_distance == 0,
            FailureModel.manufacturing_date.isnot(None),
            FailureModel.discovery_date >= start,
            FailureModel.discovery_date <= end,
        ]
        if part and part != PRODUCT_PART_KEY:
            where_list.append(FailureModel.fault_material_code == part)
        apply_product_config_code_filter(
            where_list, FailureModel.product_config_code, product_config_code
        )
        count = await db.scalar(
            select(func.count()).select_from(FailureModel).where(*where_list)
        )
        return int(count or 0)


async def build_part_year_exposures(
    model: str,
    product_config_code: str | None,
    part: str,
    windows: list[tuple[str, str, str]],
    *,
    hours_per_day: float,
    online_by_product: dict,
    bom_quantity: float,
) -> list[YearExposure]:
    out: list[YearExposure] = []
    for label, start, end in windows:
        point_a = dateutils.validate_and_parse_date(start)
        point_b = dateutils.validate_and_parse_date(end)
        _units, start_hours, end_hours = part_forecast_service._classify_units1(
            online_by_product, point_a, point_b, hours_per_day
        )
        actual = await count_window_failures(model, product_config_code, part, start, end)
        out.append(
            YearExposure(
                label=label,
                year=_window_year(label),
                actual=float(actual),
                bom_quantity=float(bom_quantity),
                start_hours=np.asarray(start_hours, dtype=float),
                end_hours=np.asarray(end_hours, dtype=float),
            )
        )
    return out


async def _ensure_scale_a_columns() -> None:
    async with async_db_session() as db:
        for tbl in ("fit_part", "fit_product"):
            try:
                await db.execute(
                    text(f"ALTER TABLE {tbl} ADD COLUMN scale_a FLOAT NOT NULL DEFAULT 1.0 COMMENT '缩放因子a (用于R(t)^a放缩)' AFTER optimizer")
                )
                await db.commit()
            except Exception:
                pass
            try:
                await db.execute(
                    text(f"UPDATE {tbl} SET scale_a = 1.0 WHERE scale_a IS NULL")
                )
                await db.commit()
            except Exception:
                pass


class PartJointMleService:
    @staticmethod
    async def optimize_part_fit_in_memory(
        model: str,
        part: str,
        input_date: date | str,
        tags: list[list],
        curves: list[PartCurveResult],
        product_config_code: str | None = None,
    ) -> DeployResult | None:
        """
        部件级联合 MLE（内存）：返回部署方案 DeployResult，不读写 fit_part。
        供科学库存测试口径 / 诊断脚本复用。
        """
        input_date_obj = dateutils.validate_and_parse_date(input_date)
        norm_config = normalize_product_config_code(product_config_code)
        input_date_str = input_date_obj.isoformat()

        if not tags:
            log.warning(f"[联合MLE-内存] {model} {part} tags为空，跳过优化")
            return None
        if not curves:
            log.warning(f"[联合MLE-内存] {model} {part} 候选曲线为空，跳过优化")
            return None

        failures, suspensions = split_tags_to_life_samples(tags)
        if failures.size == 0:
            log.warning(f"[联合MLE-内存] {model} {part} 故障样本为0，跳过优化")
            return None

        try:
            bic_curve = part_forecast_service.select_curve(curves)
        except Exception as exc:
            log.warning(f"[联合MLE-内存] {model} {part} 无法选出BIC最优曲线: {exc}")
            return None

        tune_windows = build_count_tune_windows(input_date_str)
        forward_window = build_forward_window(input_date_str)
        hours_per_day = await part_forecast_service._hours_per_day(model, norm_config)
        online_by_product = await part_forecast_service._product_online_dates1(
            model, norm_config
        )
        bom = float(await part_forecast_service._bom_quantity(model, norm_config, part))

        tune_exps = await build_part_year_exposures(
            model,
            norm_config,
            part,
            tune_windows,
            hours_per_day=hours_per_day,
            online_by_product=online_by_product,
            bom_quantity=bom,
        )
        forward_exps = await build_part_year_exposures(
            model,
            norm_config,
            part,
            [forward_window],
            hours_per_day=hours_per_day,
            online_by_product=online_by_product,
            bom_quantity=bom,
        )

        enable_joint_mle()
        dep = fit_and_deploy(
            bic_curve,
            curves,
            failures=failures,
            suspensions=suspensions,
            tune_exps=tune_exps,
            forward_exps=forward_exps,
        )
        log.info(
            f"[联合MLE-内存] {model} {part} 部署={dep.deploy_name} dist={dep.dist_name} "
            f"scale_a={float(dep.alpha_deploy):g} (=部署α，不落库)"
        )
        return dep

    @staticmethod
    async def optimize_and_save_part_fit(
        model: str,
        part: str,
        input_date: date | str,
        tags: list[list],
        product_config_code: str | None = None,
        method: FitMethodType = FitMethodType.MLE,
    ) -> DeployResult | None:
        """
        执行部件级联合 MLE 优化，将 θ部署 与部署α(scale_a) 覆盖更新落库 fit_part。
        """
        input_date_obj = dateutils.validate_and_parse_date(input_date)
        norm_config = normalize_product_config_code(product_config_code)

        if not tags:
            log.warning(f"[联合MLE] {model} {part} tags为空，跳过优化")
            return None

        # 1. 查找刚刚落库的最新候选拟合组
        async with async_db_session() as db:
            rows = await fit_part_dao.get_by_model_and_part_ignore_source(
                db=db,
                model=model,
                part=part,
                input_date=input_date_obj,
                method=method,
                product_config_code=norm_config,
            )
            if not rows:
                log.warning(f"[联合MLE] {model} {part} 未找到基础拟合结果")
                return None
            curves = [PartCurveResult.model_validate(r) for r in rows]

        dep = await PartJointMleService.optimize_part_fit_in_memory(
            model=model,
            part=part,
            input_date=input_date_obj,
            tags=tags,
            curves=curves,
            product_config_code=norm_config,
        )
        if dep is None:
            return None

        scale_a = float(dep.alpha_deploy)
        log.info(
            f"[联合MLE-部件] {model} {part} 部署={dep.deploy_name} dist={dep.dist_name} "
            f"scale_a={scale_a:g} (=部署α)"
        )

        # 覆盖更新落库 fit_part
        param_dict = theta_to_param_dict(dep.dist_name, dep.theta_deploy)
        await _ensure_scale_a_columns()

        async with async_db_session() as db:
            async with db.begin():
                group_rows = await fit_part_dao.get_by_model_and_part_ignore_source(
                    db=db,
                    model=model,
                    part=part,
                    input_date=input_date_obj,
                    method=method,
                    product_config_code=norm_config,
                )
                target_row = None
                if group_rows:
                    for row in group_rows:
                        if str(row.distribution) == dep.dist_name:
                            target_row = row
                            break
                    if target_row is None and dep.result.downgraded_from_3p:
                        for row in group_rows:
                            if str(row.distribution) == dep.dist_name:
                                target_row = row
                                break

                if target_row:
                    target_row.alpha = param_dict.get("alpha")
                    target_row.beta = param_dict.get("beta")
                    target_row.gamma = param_dict.get("gamma")
                    target_row.mu = param_dict.get("mu")
                    target_row.sigma = param_dict.get("sigma")
                    target_row.lambda_ = param_dict.get("lambda_")
                    target_row.optimizer = "joint_mle"
                    target_row.scale_a = float(scale_a)
                    min_bic = min((r.bic for r in group_rows if r.bic is not None), default=None)
                    if min_bic is not None and (target_row.bic is None or target_row.bic > min_bic):
                        target_row.bic = min_bic - 0.001
                    log.info(
                        f"[联合MLE-部件] 覆盖更新 fit_part 成功: id={target_row.id} dist={dep.dist_name} scale_a={scale_a:.4f}"
                    )

        return dep

    @staticmethod
    async def optimize_and_save_product_fit(
        model: str,
        input_date: date | str,
        tags: list[list],
        product_config_code: str | None = None,
        method: FitMethodType = FitMethodType.MLE,
    ) -> DeployResult | None:
        """
        整机联合 MLE：型号级计数、BOM=1，将 θ部署 与部署α(scale_a) 覆盖更新 fit_product。
        """
        input_date_obj = dateutils.validate_and_parse_date(input_date)
        input_date_str = input_date_obj.isoformat()

        if not tags:
            log.warning(f"[联合MLE-整机] {model} tags为空，跳过优化")
            return None

        failures, suspensions = split_tags_to_life_samples(tags)
        if failures.size == 0:
            log.warning(f"[联合MLE-整机] {model} 故障样本为0，跳过优化")
            return None

        async def _load_product_curves(source: bool):
            async with async_db_session() as db:
                return list(
                    await fit_product_dao.get_by_model(
                        db=db,
                        model=model,
                        input_date=input_date_obj,
                        method=method,
                        check=FitCheckType.BIC,
                        source=source,
                        product_config_code=product_config_code,
                    )
                )

        # 指定截止日拟合会写 source=True；取两侧中 created_time 最新的一组
        candidates = [r for r in (await _load_product_curves(False), await _load_product_curves(True)) if r]
        if not candidates:
            log.warning(f"[联合MLE-整机] {model} 未找到基础拟合结果")
            return None
        rows = max(
            candidates,
            key=lambda rs: max(
                (getattr(r, "created_time", None) or datetime.min for r in rs)
            ),
        )

        curves: list[PartCurveResult] = []
        for r in rows:
            curves.append(
                PartCurveResult(
                    group_id=str(r.group_id),
                    model=str(r.model),
                    product_config_code=getattr(r, "product_config_code", None),
                    part=PRODUCT_PART_KEY,
                    input_date=r.input_date,
                    method=str(r.method),
                    distribution=str(r.distribution),
                    alpha=r.alpha,
                    beta=r.beta,
                    gamma=r.gamma,
                    alpha_1=r.alpha_1,
                    beta_1=r.beta_1,
                    alpha_2=r.alpha_2,
                    beta_2=r.beta_2,
                    proportion_1=r.proportion_1,
                    ds=r.ds,
                    mu=r.mu,
                    sigma=r.sigma,
                    lambda_=r.lambda_,
                    log_likelihood=r.log_likelihood,
                    aicc=r.aicc,
                    bic=r.bic,
                    ad=r.ad,
                    optimizer=r.optimizer,
                    scale_a=float(getattr(r, "scale_a", 1.0) or 1.0),
                    source=bool(r.source),
                )
            )

        try:
            bic_curve = part_forecast_service.select_curve(curves)
        except Exception as exc:
            log.warning(f"[联合MLE-整机] {model} 无法选出BIC最优曲线: {exc}")
            return None

        tune_windows = build_count_tune_windows(input_date_str)
        forward_window = build_forward_window(input_date_str)
        hours_per_day = await part_forecast_service._hours_per_day(
            model, product_config_code
        )
        online_by_product = await part_forecast_service._product_online_dates1(
            model, product_config_code
        )

        tune_exps = await build_part_year_exposures(
            model,
            product_config_code,
            PRODUCT_PART_KEY,
            tune_windows,
            hours_per_day=hours_per_day,
            online_by_product=online_by_product,
            bom_quantity=1.0,
        )
        forward_exps = await build_part_year_exposures(
            model,
            product_config_code,
            PRODUCT_PART_KEY,
            [forward_window],
            hours_per_day=hours_per_day,
            online_by_product=online_by_product,
            bom_quantity=1.0,
        )

        enable_joint_mle()
        dep = fit_and_deploy(
            bic_curve,
            curves,
            failures=failures,
            suspensions=suspensions,
            tune_exps=tune_exps,
            forward_exps=forward_exps,
        )

        scale_a = float(dep.alpha_deploy)
        log.info(
            f"[联合MLE-整机] {model} 部署={dep.deploy_name} dist={dep.dist_name} "
            f"scale_a={scale_a:g} (=部署α)"
        )

        param_dict = theta_to_param_dict(dep.dist_name, dep.theta_deploy)
        await _ensure_scale_a_columns()

        async with async_db_session() as db:
            async with db.begin():
                cand_false = list(
                    await fit_product_dao.get_by_model(
                        db=db,
                        model=model,
                        input_date=input_date_obj,
                        method=method,
                        check=FitCheckType.BIC,
                        source=False,
                        product_config_code=product_config_code,
                    )
                )
                cand_true = list(
                    await fit_product_dao.get_by_model(
                        db=db,
                        model=model,
                        input_date=input_date_obj,
                        method=method,
                        check=FitCheckType.BIC,
                        source=True,
                        product_config_code=product_config_code,
                    )
                )
                save_cands = [r for r in (cand_false, cand_true) if r]
                group_rows = (
                    max(
                        save_cands,
                        key=lambda rs: max(
                            (getattr(r, "created_time", None) or datetime.min for r in rs)
                        ),
                    )
                    if save_cands
                    else []
                )

                target_row = None
                for row in group_rows:
                    if str(row.distribution) == dep.dist_name:
                        target_row = row
                        break

                if target_row:
                    target_row.alpha = param_dict.get("alpha")
                    target_row.beta = param_dict.get("beta")
                    target_row.gamma = param_dict.get("gamma")
                    target_row.mu = param_dict.get("mu")
                    target_row.sigma = param_dict.get("sigma")
                    target_row.lambda_ = param_dict.get("lambda_")
                    target_row.optimizer = "joint_mle"
                    target_row.scale_a = float(scale_a)
                    min_bic = min(
                        (r.bic for r in group_rows if r.bic is not None), default=None
                    )
                    if min_bic is not None and (
                        target_row.bic is None or target_row.bic > min_bic
                    ):
                        target_row.bic = min_bic - 0.001
                    log.info(
                        f"[联合MLE-整机] 覆盖更新 fit_product 成功: id={target_row.id} "
                        f"dist={dep.dist_name} scale_a={scale_a:g} group={target_row.group_id}"
                    )

        return dep


part_joint_mle_service: PartJointMleService = PartJointMleService()

