#!/usr/bin/env python
# -*- coding: UTF-8 -*-

from typing import Annotated

from fastapi import APIRouter, Query

from backend.app.fit.schema.fit_param import (
    CreateFitAllProductInParam,
    CreateFitProductInParam,
    FitCheckType,
    FitMethodType,
)
from backend.app.fit_aaron.service.product_fit_service import product_fit_service
from backend.app.fit_aaron.service.product_strategy_service import product_strategy_service
from backend.app.task.tasks.fit_task.tasks import (
    product_fit_aaron_task,
    product_fit_all_aaron_task,
)
from backend.common.response.response_schema import response_base

router = APIRouter()


@router.get("/tag", summary="整机打标-Aaron")
async def product_tag_aaron(
    model: str = Query(..., description="产品型号"),
    product_config_code: Annotated[str | None, Query(description="派生码")] = None,
    input_date: Annotated[str | None, Query(description="拟合截止日")] = None,
):
    tags = await product_strategy_service.model_tag_process(
        model,
        input_date,
        product_config_code=product_config_code,
    )
    return response_base.success(data=tags)


@router.post("/fit/swagger", summary="整机拟合-Aaron（同步）")
async def product_create_fit_aaron(obj: CreateFitProductInParam):
    await product_fit_service.create(obj=obj)
    return response_base.success()


@router.post("/fit", summary="整机拟合-Aaron（异步）")
async def product_create_fit_task_aaron(obj: CreateFitProductInParam):
    task = product_fit_aaron_task.delay(
        obj.model,
        obj.input_date,
        obj.method,
        obj.product_config_code,
    )
    return response_base.success(
        data={
            "task_id": task.id,
            "task_name": product_fit_aaron_task.name,
            "message": "任务已提交",
        }
    )


@router.post("/fit-all", summary="整机全量拟合-Aaron（异步）")
async def product_create_fit_all_task_aaron(obj: CreateFitAllProductInParam):
    task = product_fit_all_aaron_task.delay(obj.input_date, obj.method)
    return response_base.success(
        data={
            "task_id": task.id,
            "task_name": product_fit_all_aaron_task.name,
            "message": "任务已提交",
        }
    )


@router.get("/fit", summary="查询整机拟合结果-Aaron")
async def product_get_fits_aaron(
    model: str = Query(..., description="产品型号"),
    product_config_code: Annotated[str | None, Query(description="派生码")] = None,
    method: Annotated[FitMethodType | None, Query(description="拟合方法")] = FitMethodType.MLE,
    input_date: Annotated[str | None, Query(description="拟合截止日")] = None,
    check: Annotated[FitCheckType | None, Query(description="优度准则")] = FitCheckType.BIC,
    source: Annotated[bool, Query(description="False系统默认 True用户指定")] = False,
):
    results = await product_fit_service.get_by_model(
        model,
        input_date,
        method,
        check,
        source,
        product_config_code=product_config_code,
    )
    return response_base.success(data=results)


@router.get("/fit/best-one", summary="查询整机最优拟合-Aaron")
async def product_get_best_fit_aaron(
    model: str = Query(..., description="产品型号"),
    product_config_code: Annotated[str | None, Query(description="派生码")] = None,
    input_date: Annotated[str | None, Query(description="拟合截止日")] = None,
    method: Annotated[FitMethodType | None, Query(description="拟合方法")] = FitMethodType.MLE,
    check: Annotated[FitCheckType | None, Query(description="优度准则")] = FitCheckType.BIC,
    source: Annotated[bool, Query(description="False系统默认 True用户指定")] = False,
):
    results = await product_fit_service.get_best_by_model(
        model,
        input_date,
        method,
        check,
        source,
        product_config_code=product_config_code,
    )
    return response_base.success(data=results)
