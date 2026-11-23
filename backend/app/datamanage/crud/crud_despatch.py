#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""
@Project ：fastapi-base-backend
@File    ：crud_despatch.py
@IDE     ：PyCharm
@Author  ：imbalich
@Date    ：2024/12/26 16:51
"""

from datetime import date
from typing import Any, Sequence

from sqlalchemy import Select, asc, desc, distinct, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy_crud_plus import CRUDPlus

from backend.app.datamanage.model import Despatch
from backend.common.product_config import apply_product_config_code_filter


class CRUDDespatch(CRUDPlus[Despatch]):
    async def get_distinct_column_values(
        self, db: AsyncSession, column_name: str
    ) -> Sequence[Any]:
        """
        获取指定列的所有唯一值
        :param db: 数据库会话
        :param column_name: 列名
        :return: 唯一值列表
        """
        # 确保列名存在于模型中
        if not hasattr(self.model, column_name):
            raise ValueError(
                f"Column {column_name} does not exist in model {self.model.__name__}"
            )

        # 构建查询
        column = getattr(self.model, column_name)
        stmt = select(distinct(column)).order_by(column)
        # 执行查询
        result = await db.execute(stmt)

        # 返回结果
        return result.scalars().all()

    async def get_list(
        self,
        model: str = None,
        identifier: str = None,
        repair_level: str = None,
        time_range: list[str] = None,
    ) -> Select:
        """
        获取数据列表
        :param model: 产品型号
        :param identifier: 产品标识
        :param repair_level: 修造级别
        :param time_range: 时间范围
        :return: 查询语句
        """
        stmt = select(self.model).order_by(desc(self.model.model))
        where_list = []
        if model:
            where_list.append(self.model.model == model)
        if identifier is not None:
            where_list.append(self.model.identifier == identifier)
        if repair_level is not None:
            where_list.append(self.model.repair_level == repair_level)
        if time_range:
            where_list.append(
                self.model.life_cycle_time.between(time_range[0], time_range[1])
            )
        if where_list:
            stmt = stmt.where(*where_list)
        return stmt

    async def get_by_model(self, db: AsyncSession, model: str) -> Despatch:
        """
        根据 model 获取单个despatch:做检测用，不用考虑是不是新造条件
        :param db: 数据库会话
        :param model: 产品型号
        :return: 查询结果
        """
        return await self.select_model_by_column(db, model=model)

    async def get_despatchs_by_model(
        self,
        db: AsyncSession,
        model: str,
        product_config_code: str | None = None,
        before_date: date | None = None,
    ) -> Sequence[Despatch]:
        """
        取型号下新造发运（排除 0000 开头）。
        before_date 有值时仅保留 life_cycle_time <= before_date（拟合截点预过滤）。
        """
        stmt = select(self.model)
        where_list = [
            self.model.model == model,
            self.model.repair_level == "新造",
            ~self.model.identifier.like("0000%"),
        ]
        apply_product_config_code_filter(
            where_list, self.model.product_config_code, product_config_code
        )
        if before_date is not None:
            where_list.append(self.model.life_cycle_time <= before_date)
        stmt = stmt.where(*where_list)
        results = await db.execute(stmt)
        return results.scalars().all()

    async def get_all_despatchs_by_model(
        self,
        db: AsyncSession,
        model: str,
        product_config_code: str | None = None,
    ) -> Sequence[Despatch]:
        """
        按型号取全部发运（含各修级），排除 0000 开头编号。
        供 Aaron 质保计算，对齐 demo get_despatchs_only_by_model。
        """
        stmt = select(self.model).order_by(asc(self.model.life_cycle_time))
        where_list = [
            self.model.model == model,
            ~self.model.identifier.like("0000%"),
        ]
        apply_product_config_code_filter(
            where_list, self.model.product_config_code, product_config_code
        )
        stmt = stmt.where(*where_list)
        results = await db.execute(stmt)
        return results.scalars().all()

    async def get_by_model_exclude_repair_level(
        self, db: AsyncSession, model: str
    ) -> Sequence[Despatch]:
        """
        根据 model 批量获取修造级别不为['新造', '故障修']的数据
        :param db: 数据库会话
        :param model: 产品型号
        :return: 查询结果
        """
        exclude_repair_level = ["新造", "故障修"]

        stmt = select(self.model).order_by(asc(self.model.life_cycle_time))
        where_list = []
        where_list.append(self.model.model == model)
        where_list.append(self.model.repair_level.notin_(exclude_repair_level))
        # 过滤掉identifier以4个连续0开头的记录
        where_list.append(~self.model.identifier.like("0000%"))
        if where_list:
            stmt = stmt.where(*where_list)
        results = await db.execute(stmt)
        return results.scalars().all()

    async def get_models_by_despatch(self, db: AsyncSession) -> Sequence[str]:
        """
        获取所有产品型号，repair_level 为 '新造'
        :param db: 数据库会话
        :return: 产品型号列表
        """
        stmt = select(distinct(self.model.model)).order_by(self.model.model)
        where_list = []
        where_list.append(self.model.repair_level == "新造")
        if where_list:
            stmt = stmt.where(*where_list)
        result = await db.execute(stmt)
        models = result.scalars().all()
        return models
    
    async def get_life_cycle_time_by_model(
        self, db: AsyncSession, model: str
    ) -> list:
        """
        获取指定型号的repair_level为'新造'的life_cycle_time列表
        :param db: 数据库会话
        :param model: 产品型号
        :return: life_cycle_time列表
        """
        stmt = select(self.model.life_cycle_time)
        where_list = []
        where_list.append(self.model.model == model)
        where_list.append(self.model.repair_level == "新造")
        if where_list:
            stmt = stmt.where(*where_list)
        result = await db.execute(stmt)
        models = result.scalars().all()
        return models


despatch_dao: CRUDDespatch = CRUDDespatch(Despatch)
