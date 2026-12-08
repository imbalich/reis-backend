#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
整机策略：打标与零部件 Aaron 非必换件路径对齐。

与零部件的差异：
  1) BOM 固定为 1（不算 EBOM）
  2) 强制不走必换件（replace_data 恒为空）
"""

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from backend.app.datamanage.crud.crud_despatch import despatch_dao
from backend.app.datamanage.crud.crud_failure import failure_dao
from backend.app.datamanage.crud.crud_product import product_dao
from backend.app.datamanage.crud.crud_repair_interval import repair_interval_dao
from backend.app.fit.schema.base_param import DespatchParam, EbomParam, ProductParam
from backend.app.fit.utils.convert_model import (
    convert_dict_to_pydantic_model,
    convert_to_pydantic_model,
    convert_to_pydantic_models,
)
from backend.app.fit.utils.data_check_utils import datacheckutils
from backend.app.fit.utils.time_utils import dateutils
from backend.app.fit_aaron.service.aaron_part_data_service import (
    aaron_part_data_service,
    apply_new_build_despatch_offset,
    objects_to_dataframe,
)
from backend.app.fit_aaron.service.aaron_warranty_service import build_is_zhibao_dataframe
from backend.app.fit_aaron.service.calibration_exposure_experiment import (
    get_effective_despatch_offset_days,
)
from backend.common.exception import errors
from backend.common.log import log
from backend.common.product_config import normalize_product_config_code
from backend.database.db import async_db_session

PRODUCT_PART_KEY = "整机"

_ZHIBAO_OUTPUT_DIR = (
    Path(__file__).resolve().parents[2] / "forecast" / "script" / "zhibao"
)


def _export_is_zhibao_csv(
    is_zhibao: pd.DataFrame,
    *,
    model: str,
    product_config_code: str | None,
    input_date: date,
) -> None:
    if is_zhibao is None or is_zhibao.empty:
        return
    output_dir = _ZHIBAO_OUTPUT_DIR / str(model).strip()
    output_dir.mkdir(parents=True, exist_ok=True)
    cfg = product_config_code or "ALL"
    file_name = (
        f"is_zhibao_{model}_{cfg}_{PRODUCT_PART_KEY}_{input_date.isoformat()}.csv"
    )
    output_path = output_dir / file_name
    is_zhibao.to_csv(output_path, index=False, encoding="utf_8_sig")
    log.info("[Aaron质保-整机] 已导出 {}", output_path)


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, pd.Timestamp):
        return value
    try:
        ts = pd.to_datetime(value, errors="coerce")
    except (TypeError, ValueError):
        return None
    if pd.isna(ts):
        return None
    return ts.date()


def _resolve_product_config_code(product_config_code: str | None) -> str | None:
    """
    None/空：整机默认不按派生码过滤（全型号）。
    显式传入：与零部件一致 normalize（空串→PS00）。
    """
    if product_config_code is None:
        return None
    if str(product_config_code).strip() == "":
        return None
    return normalize_product_config_code(product_config_code)


class ProductStrategyService:
    @staticmethod
    async def model_tag_process(
        model: str,
        input_date: str | date = None,
        product_config_code: str | None = None,
        is_consider_zhibao: bool = True,
    ) -> list[list]:
        """
        整机 Aaron 打标（对齐零部件非必换件）：
        - 新造发运偏移、出质保、process_fault_data_rowwise1 与零部件相同
        - BOM=1；replace_data=[]（不走必换件）
        - 故障取型号级（不按物料码）
        """
        input_date = dateutils.validate_and_parse_date(input_date)
        config_code = _resolve_product_config_code(product_config_code)

        product_check = await datacheckutils.check_model_in_product(model)
        if not product_check:
            raise errors.DataValidationError(msg=f"型号{model}的产品信息不存在")
        run_time_check = await datacheckutils.check_model_in_despatch(model)
        if not run_time_check:
            raise errors.DataValidationError(msg=f"型号{model}的发运信息不存在")
        fault_check = await datacheckutils.check_model_in_failure(model)
        if not fault_check:
            raise errors.FailureCheckError(msg=f"型号{model}的故障信息数量不足")

        async with async_db_session() as db:
            try:
                raw_despatch_data = await despatch_dao.get_despatchs_by_model(
                    db,
                    model,
                    product_config_code=config_code,
                    before_date=input_date,
                )
                raw_failure_data = list(
                    await failure_dao.get_by_model(
                        db,
                        model,
                        product_config_code=config_code,
                    )
                )
                # 与零部件 get_by_model_and_part(input_date=...) 对齐：截到拟合截止日
                filtered_failures = []
                for row in raw_failure_data:
                    disc = _as_date(getattr(row, "discovery_date", None))
                    if disc is None or disc > input_date:
                        continue
                    filtered_failures.append(row)
                if not filtered_failures:
                    raise errors.FailureCheckError(
                        msg=f"型号{model}在截止日{input_date}前无可用故障"
                    )

                raw_product_data = await product_dao.get_by_model(
                    db,
                    model,
                    product_config_code=config_code,
                )
                if not raw_product_data:
                    raise errors.DataValidationError(msg=f"型号{model}的产品信息不存在")

                despatch_data = apply_new_build_despatch_offset(
                    convert_to_pydantic_models(raw_despatch_data, DespatchParam),
                    offset_days=get_effective_despatch_offset_days(for_fit=True),
                    input_date=input_date,
                )
                product_data = convert_to_pydantic_model(raw_product_data, ProductParam)

                # 整机：不算 BOM，用量固定 1
                ebom_data = convert_dict_to_pydantic_model(
                    {
                        "prd_no": model,
                        "y8_matbnum1": PRODUCT_PART_KEY,
                        "y8_matname": PRODUCT_PART_KEY,
                        "bl_quantity": "1",
                    },
                    EbomParam,
                )

                is_zhibao = pd.DataFrame()
                consider_zhibao = is_consider_zhibao
                if consider_zhibao:
                    repair_interval_rows = await repair_interval_dao.get_by_model(
                        db, model
                    )
                    all_despatch_rows = await despatch_dao.get_all_despatchs_by_model(
                        db,
                        model,
                        product_config_code=config_code,
                    )
                    repair_interval_df = objects_to_dataframe(
                        list(repair_interval_rows)
                    )
                    despatch_repair_df = objects_to_dataframe(list(all_despatch_rows))
                    is_zhibao = build_is_zhibao_dataframe(
                        product=raw_product_data,
                        repair_interval_df=repair_interval_df,
                        despatch_repair_df=despatch_repair_df,
                        input_date=input_date,
                    )
                    _export_is_zhibao_csv(
                        is_zhibao,
                        model=model,
                        product_config_code=config_code,
                        input_date=input_date,
                    )
                    if is_zhibao.empty:
                        consider_zhibao = False

                # 强制非必换件：replace/repair 一律不传
                tags = await aaron_part_data_service.build_tags(
                    model=model,
                    part=PRODUCT_PART_KEY,
                    despatch_data=despatch_data,
                    failure_data=filtered_failures,
                    product_data=product_data,
                    ebom_data=ebom_data,
                    replace_data=[],
                    repair_data=None,
                    repair_despatch_data=None,
                    input_date=input_date,
                    is_zhibao=is_zhibao,
                    is_consider_zhibao=consider_zhibao,
                )
                log.info(
                    "[Aaron标签构建-整机] 型号{} 派生码{} tags数量{}",
                    model,
                    config_code,
                    len(tags) if tags else 0,
                )
                return tags
            except errors.FailureCheckError:
                raise
            except errors.DataValidationError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise errors.DataValidationError(
                    msg=f"型号{model}整机打标失败,失败原因：{str(exc)}"
                )

    @staticmethod
    async def models_tag_process(
        models: list[str], input_date: str | date = None
    ) -> dict[str, Any]:
        input_date = dateutils.validate_and_parse_date(input_date)
        async with async_db_session():
            pass
        return {"result": "处理完成", "date": input_date.isoformat()}


product_strategy_service: ProductStrategyService = ProductStrategyService()
