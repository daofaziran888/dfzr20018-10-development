"""模块服务基类：共享查询、登记、动作和统计骨架，业务差异留在各模块文件。

支持跨模块引用校验 CROSS_REF_VALIDATE 钩子，子类可重写 _validate_entry 添加业务规则。
"""
from __future__ import annotations

from typing import Any

from app.services.workflow import (  # noqa: F401
    next_code,
    now_iso as _now,
)
from app.store import store


class BaseModuleService:
    MODULE = ""
    ENTITY = ""
    LIST_FIELDS: list[str] = []
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER: list[str] = []
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []
    RECORD_ACTIONS: list[str] = []  # 只记录办理经过、不改变主状态的动作
    ACTION_HOLD = None
    ACTION_ALIASES: dict[str, str] = {}  # 同一办理动作的常见叫法，统一到标准动作名
    CROSS_REF_FIELDS: list[str] = []  # Fields whose values should be validated as cross-refs
    RELATED_MODULES: tuple[str, ...] = ()  # Modules written by this service's actions
    EXTRA_FIELDS: list[str] = []  # 不在列表展示里、但需要原样保存的字段
    CODE_PREFIX = ""  # 登记编号缺省时自动生成的前缀
    SKIP_CASCADE: bool = False  # 允许在撤销后补登时绕过上游「已确认」级联校验

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = list(store.rows(self.MODULE))
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [
                    row for row in rows
                    if expected.casefold() in str(row.get(field, "")).casefold()
                ]
        if keyword and self.LIST_FIELDS:
            field = self.LIST_FIELDS[0]
            rows = [row for row in rows if keyword.casefold() in str(row.get(field, "")).casefold()]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        return self._enrich_entry(entry)

    def _enrich_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Hook for adding computed fields to a read-only copy of an entry."""
        return entry

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        with store.edit(self.MODULE, *self.RELATED_MODULES):
            return self._create_entry(values)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        values = self._normalize_values(values)
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        # Cross-module reference validation (existence check)
        ref_errors = store.validate_cross_ref(self.MODULE, values)
        if ref_errors:
            return None, [f"跨模块引用校验失败: {'; '.join(ref_errors)}"]

        # Domain-specific business validation (hook for subclasses)
        biz_errors = self._validate_entry(values)
        if biz_errors:
            create_error = self._create_error(values)
            if create_error is not None:
                raise ValueError(create_error)
            return None, biz_errors

        # Cascade integrity check (upstream status validation)
        if not self._skip_cascade(values):
            from app.chain import validate_cascade
            cascade_errors = validate_cascade(self.MODULE, values)
            if cascade_errors:
                return None, [f"上游依赖校验失败: {'; '.join(cascade_errors)}"]

        rows = store.rows(self.MODULE)
        if self.CODE_PREFIX and "登记编号" in self.LIST_FIELDS and not str(values.get("登记编号") or "").strip():
            values["登记编号"] = next_code(self.MODULE, self.CODE_PREFIX, rows)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        # Save cross-reference fields that are not in LIST_FIELDS
        for field, target_module in store.get_cross_ref_targets(self.MODULE).items():
            if field not in entry and field in values:
                entry[field] = values[field]
        for field in self.EXTRA_FIELDS:
            if field not in entry and field in values:
                entry[field] = values[field]
        entry["status"] = self._initial_status(values)
        entry["pending"] = True
        entry["abnormal"] = False
        entry["办理经过"] = [{
            "时间": _now(),
            "动作": self.OPERATION_TERM,
            "状态": entry["status"],
            "说明": values.get("备注说明") or "",
        }]
        rows.append(entry)
        return entry, []

    def _normalize_values(self, values: dict[str, Any]) -> dict[str, Any]:
        """Hook to map field aliases before required/validation checks."""
        return values

    def _skip_cascade(self, values: dict[str, Any]) -> bool:
        """Hook to waive upstream confirmation for withdrawal-driven registrations."""
        return self.SKIP_CASCADE

    def _initial_status(self, values: dict[str, Any]) -> str:
        return self.STATUS_ORDER[0]

    def _create_error(self, values: dict[str, Any]) -> str | None:
        """Optional single-sentence error raised instead of the missing-field format."""
        return None

    def _validate_entry(self, values: dict[str, Any]) -> list[str]:
        """Hook for domain-specific business validation. Override in subclasses."""
        return []

    def run_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE, *self.RELATED_MODULES):
            return self._run_action(entry_id, action, values or {})

    def _run_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        values = values or {}
        action = self.ACTION_ALIASES.get(action, action)
        record_only = action in self.RECORD_ACTIONS
        target = entry.get("status") if record_only else self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # Business validation for action transitions
        action_error = self._validate_action(entry, action)
        if action_error:
            return None, action_error
        values_error = self._validate_action_values(entry, action, values)
        if values_error:
            return None, values_error

        hold = self.ACTION_HOLD
        if hold and action == hold['action']:
            field = hold['match_field']
            if not entry.get(field):
                return None, f"缺少{field}，无法核验"
            if any(row.get(field) == entry[field] and row['status'] == hold['source_status']
                   for row in store.rows(hold['source'])):
                return None, hold['message']
        previous = entry.get("status")
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        message = self._after_action(entry, action, values, previous)
        return entry, message or f"{self.ENTITY}已{action}"

    def _validate_action(self, entry: dict[str, Any], action: str) -> str | None:
        """Hook for validating action transitions. Override in subclasses."""
        return None

    def _validate_action_values(
        self, entry: dict[str, Any], action: str, values: dict[str, Any]
    ) -> str | None:
        """Hook for validating the optional values submitted with an action."""
        return None

    def _after_action(
        self, entry: dict[str, Any], action: str, values: dict[str, Any], previous: str | None
    ) -> str | None:
        """Hook invoked after the entry status changed; may return a custom message.

        Side effects that touch other modules go here. Override in subclasses.
        """
        return None

    def domain_snapshot(self) -> dict[str, Any]:
        """返回本模块的状态统计与业务对象，供其他模块读取。"""
        rows = store.rows(self.MODULE)
        by_status = {
            status: sum(1 for row in rows if row.get("status") == status)
            for status in self.STATUS_ORDER
        }
        return {
            "module": self.MODULE,
            "entity": self.ENTITY,
            "artifact": f"{self.ENTITY}状态记录",
            "count": len(rows),
            "by_status": by_status,
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }
