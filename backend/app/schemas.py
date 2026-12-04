"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    model_config = {"extra": "allow"}

    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None

    def merged_values(self) -> dict[str, Any]:
        """允许把字段直接放在请求体顶层，与 values 合并。"""
        merged = dict(self.values)
        for key, value in (self.model_extra or {}).items():
            merged.setdefault(key, value)
        return merged


class ActionPayload(BaseModel):
    model_config = {"extra": "allow"}

    action: str
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None

    def merged_values(self) -> dict[str, Any]:
        merged = dict(self.values)
        for key, value in (self.model_extra or {}).items():
            merged.setdefault(key, value)
        if self.remark:
            merged.setdefault("备注说明", self.remark)
        return merged
