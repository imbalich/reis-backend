#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""删失寿命对数似然（与 reliability MLE 同构）。"""
from __future__ import annotations

import math

import numpy as np

from backend.app.fit_aaron.service.joint_mle.distributions import (
    build_distribution,
    pdf_at,
    sf_at,
)


def life_loglik(
    distribution: str,
    theta: np.ndarray,
    failures: np.ndarray,
    suspensions: np.ndarray,
) -> float:
    """
    ℓ_life = Σ_fail log f(t) + Σ_susp log S(t)

    数值保护：PDF/SF 截断到极小正数，避免 log(0)。
    """
    dist = build_distribution(distribution, theta)
    ll = 0.0
    fail = np.asarray(failures, dtype=float)
    susp = np.asarray(suspensions, dtype=float)

    if fail.size:
        pdf = np.clip(pdf_at(dist, fail), 1e-300, None)
        ll += float(np.sum(np.log(pdf)))
    if susp.size:
        sf = np.clip(sf_at(dist, susp), 1e-300, None)
        ll += float(np.sum(np.log(sf)))
    if not math.isfinite(ll):
        return -1e300
    return ll


def split_tags_to_life_samples(tags: list) -> tuple[np.ndarray, np.ndarray]:
    """
    Aaron tags → (failures, suspensions)。
    约定与 part_fit_service.tag_fit 一致：item[-1] 状态，item[-2] 时长。
    """
    failures: list[float] = []
    suspensions: list[float] = []
    for item in tags or []:
        if not item or len(item) < 2:
            continue
        state = str(item[-1]).strip().lower()
        try:
            t = float(item[-2])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(t) or t <= 0:
            continue
        if state in {"suspense", "suspension", "censored", "right_censored"}:
            suspensions.append(t)
        else:
            failures.append(t)
    return np.asarray(failures, dtype=float), np.asarray(suspensions, dtype=float)
