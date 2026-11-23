#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
@Project : fastapi-base-backend
@File    : crud_fit_part.py
@IDE     : PyCharm
@Author  : imbalich
@Time    : 2025/3/18 10:55
"""

from datetime import date
from typing import Sequence, Any

from sqlalchemy import and_, asc, case, desc, distinct, literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy_crud_plus import CRUDPlus

from backend.app.fit.model.fit_part import FitPart
from backend.app.fit.schema.fit_param import FitCheckType, FitMethodType
from backend.common.product_config import (
    apply_product_config_code_filter,
    build_product_config_code_filter,
)


class CRUDFitPart(CRUDPlus[FitPart]):
    async def get_last(
        self,
        db: AsyncSession,
        model: str,
        part: str,
        input_date: date = None,
        method: FitMethodType = FitMethodType.MLE,
        product_config_code: str | None = None,
    ) -> FitPart | None:
        """
        获取单零部件最后的一条分布信息


        :param db: 数据库会话
        :param model: 产品型号
        :param part: 零部件物料编码
        :param input_date: 输入日期
        :param method: 拟合方法
        :return: 最新的 FitProduct 记录或 None
        """
        stmt = (
            select(self.model)
            .where(self.model.model == model)
            .where(self.model.part == part)
            .where(self.model.method == method)
            # created_time 仅到日：同日多组时用 id 降序取最新写入
            .order_by(desc(self.model.created_time), desc(self.model.id))
        )
        product_config_filter = build_product_config_code_filter(
            self.model.product_config_code, product_config_code
        )
        if product_config_filter is not None:
            stmt = stmt.where(product_config_filter)
        where_list = []
        if input_date:
            where_list.append(self.model.input_date == input_date)
        if where_list:
            stmt = stmt.where(and_(*where_list))
        result = await db.execute(stmt)
        return result.scalars().first()

    async def get_by_model(self, db: AsyncSession, model: str, product_config_code: str | None = None) -> Sequence[str]:
        """
        根据型号查询所有零部件
        :param db:
        :param model:
        :return:
        """
        stmt = select(distinct(self.model.part))
        where_list = []
        where_list.append(self.model.model == model)
        apply_product_config_code_filter(
            where_list, self.model.product_config_code, product_config_code
        )
        if where_list:
            stmt = stmt.where(*where_list)
        result = await db.execute(stmt)
        return result.scalars().all()

    async def create(self, db: AsyncSession, obj) -> None:
        """
        创建单型号单零部件一条分布信息
        :param db:
        :param obj:
        :return:
        """
        await self.create_model(db, obj)

    async def creates(self, db: AsyncSession, objs) -> None:
        """
        创建单型号单零部件多条分布信息
        :param db:
        :param objs:
        :return:
        """
        await self.create_models(db, objs)

    async def get_by_model_and_part(
        self,
        db: AsyncSession,
        model: str,
        part: str,
        input_date: date = None,
        method: FitMethodType = FitMethodType.MLE,
        check: FitCheckType = FitCheckType.BIC,
        source: bool = False,
        product_config_code: str | None = None,
        industry: str | None = None,
    ) -> Sequence[FitPart]:
        """
        根据型号和零部件查询拟合信息:查询最新的拟合信息,以一组的形式出现

        :param db: 数据库会话
        :param model: 型号
        :param part: 零部件物料编码
        :param input_date: 输入日期
        :param method: 拟合方法
        :param check: 拟合优度检验
        :param source: False为系统默认,True为用户自定义
        :return: 符合条件的最新拟合信息列表
        """
        # 定义排序列
        order_column = case(
            (
                literal(FitCheckType.Log.value) == literal(check),
                self.model.log_likelihood,
            ),
            (literal(FitCheckType.AICc.value) == literal(check), self.model.aicc),
            (literal(FitCheckType.BIC.value) == literal(check), self.model.bic),
            (literal(FitCheckType.AD.value) == literal(check), self.model.ad),
        )

        # 基本查询条件
        base_conditions = [
            self.model.model == model,
            self.model.part == part,
            self.model.method == method,
            self.model.source == source,
        ]
        apply_product_config_code_filter(
            base_conditions, self.model.product_config_code, product_config_code
        )
        if industry:
            base_conditions.append(self.model.industry == industry)


        # 如果提供了 input_date，添加到查询条件中
        if input_date:
            base_conditions.append(self.model.input_date == input_date)

        # 子查询：获取最新的group_id（同日多组用 id 降序）
        latest_group_subquery = (
            select(self.model.group_id)
            .where(and_(*base_conditions))
            .order_by(desc(self.model.created_time), desc(self.model.id))
            .limit(1)
            .scalar_subquery()
        )

        # 主查询：获取最新group的所有记录并排序
        stmt = (
            select(self.model)
            .where(and_(*base_conditions, self.model.group_id == latest_group_subquery))
            .order_by(asc(order_column))
        )

        result = await db.execute(stmt)
        return result.scalars().all()

    async def get_by_model_and_part_ignore_source(
        self,
        db: AsyncSession,
        model: str,
        part: str,
        input_date: date = None,
        method: FitMethodType = FitMethodType.MLE,
        check: FitCheckType = FitCheckType.BIC,
        product_config_code: str | None = None,
    ) -> Sequence[FitPart]:
        """
        根据型号和零部件查询拟合信息（忽略 source 字段，查询所有 source 值）
        查询最新的拟合信息,以一组的形式出现

        :param db: 数据库会话
        :param model: 型号
        :param part: 零部件物料编码
        :param input_date: 输入日期
        :param method: 拟合方法
        :param check: 拟合优度检验
        :return: 符合条件的最新拟合信息列表
        """
        # 定义排序列
        order_column = case(
            (
                literal(FitCheckType.Log.value) == literal(check),
                self.model.log_likelihood,
            ),
            (literal(FitCheckType.AICc.value) == literal(check), self.model.aicc),
            (literal(FitCheckType.BIC.value) == literal(check), self.model.bic),
            (literal(FitCheckType.AD.value) == literal(check), self.model.ad),
        )

        # 基本查询条件（不包含 source）
        base_conditions = [
            self.model.model == model,
            self.model.part == part,
            self.model.method == method,
        ]
        apply_product_config_code_filter(
            base_conditions, self.model.product_config_code, product_config_code
        )

        # 如果提供了 input_date，添加到查询条件中
        if input_date:
            base_conditions.append(self.model.input_date == input_date)

        # 子查询：获取最新的group_id
        latest_group_subquery = (
            select(self.model.group_id)
            .where(and_(*base_conditions))
            .order_by(desc(self.model.created_time), desc(self.model.id))
            .limit(1)
            .scalar_subquery()
        )

        # 主查询：获取最新group的所有记录并排序
        stmt = (
            select(self.model)
            .where(and_(*base_conditions, self.model.group_id == latest_group_subquery))
            .order_by(asc(order_column))
        )

        result = await db.execute(stmt)
        return result.scalars().all()

    async def get_by_model_and_part_and_distribution(
        self,
        db: AsyncSession,
        model: str,
        part: str,
        distribution: str,
        input_date: date = None,
        method: FitMethodType = FitMethodType.MLE,
        check: FitCheckType = FitCheckType.BIC,
        source: bool = False,
        product_config_code: str | None = None,
    ) -> FitPart:
        """
        根据型号和零部件查询拟合信息:查询最新的拟合信息,只选取一个

        :param db: 数据库会话
        :param model: 型号
        :param part: 零部件
        :param distribution: 分布
        :param input_date: 计算截止期
        :param method: 拟合方法
        :param check: 拟合优度检验
        :param source: False为系统默认,True为用户自定义
        :return: 符合条件的最新拟合信息列表
        """
        # 定义排序列
        order_column = case(
            (
                literal(FitCheckType.Log.value) == literal(check),
                self.model.log_likelihood,
            ),
            (literal(FitCheckType.AICc.value) == literal(check), self.model.aicc),
            (literal(FitCheckType.BIC.value) == literal(check), self.model.bic),
            (literal(FitCheckType.AD.value) == literal(check), self.model.ad),
        )

        # 基本查询条件
        base_conditions = [
            self.model.model == model,
            self.model.part == part,
            self.model.distribution == distribution,
            self.model.method == method,
            self.model.source == source,
        ]
        apply_product_config_code_filter(
            base_conditions, self.model.product_config_code, product_config_code
        )

        # 如果提供了 input_date，添加到查询条件中
        if input_date:
            base_conditions.append(self.model.input_date == input_date)

        # 子查询：获取最新的group_id（同日多组用 id 降序）
        latest_group_subquery = (
            select(self.model.group_id)
            .where(and_(*base_conditions))
            .order_by(desc(self.model.created_time), desc(self.model.id))
            .limit(1)
            .scalar_subquery()
        )

        # 主查询：获取最新group的所有记录并排序
        stmt = (
            select(self.model)
            .where(and_(*base_conditions, self.model.group_id == latest_group_subquery))
            .order_by(asc(order_column))
        )

        result = await db.execute(stmt)
        return result.scalars().first()

    async def get_all_models_for_opt(self, db: AsyncSession) -> Sequence[str]:
        """
        获取所有型号:获取所有能够计算opt的型号
        """
        stmt = select(distinct(self.model.model)).where(
            self.model.distribution == "Weibull_2P"
        )
        result = await db.execute(stmt)
        return result.scalars().all()

    async def get_all_parts_for_opt(
        self, db: AsyncSession, model: str
    ) -> Sequence[str]:
        """
        获取所有零部件:获取所有能够计算opt的零部件
        """
        stmt = select(distinct(self.model.part)).where(
            self.model.model == model, self.model.distribution == "Weibull_2P"
        )
        result = await db.execute(stmt)
        return result.scalars().all()

    async def get_parts_for_opt_by_model(
        self, db: AsyncSession, model: str
    ) -> Sequence[str]:
        """
        获取指定型号下所有能够计算opt的零部件物料编码
        """
        stmt = select(distinct(self.model.part)).where(
            self.model.model == model, self.model.distribution == "Weibull_2P"
        )
        result = await db.execute(stmt)
        return result.scalars().all()

    async def get_parts_for_lifetime_by_model(self, db: AsyncSession, model: str) -> Sequence[str]:
        """
        获取指定型号下所有能够计算等寿命设计的零部件物料编码
        """
        stmt = (
            select(distinct(self.model.part))
            .where(
                self.model.model == model,
                self.model.source == 0
            )
        )
        result = await db.execute(stmt)
        return result.scalars().all()

    async def get_parts_for_lifetime_by_model1(self, db: AsyncSession, model: str) -> Sequence[str]:
        """
        获取指定型号下所有能够计算等寿命设计的零部件物料编码
        """
        stmt = (
            select(distinct(self.model.part))
            .where(
                self.model.model == model,
                self.model.source == 0
            )
        )
        result = await db.execute(stmt)
        return result.scalars().all()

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


fit_part_dao: CRUDFitPart = CRUDFitPart(FitPart)
