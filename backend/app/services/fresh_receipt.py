"""鲜料撤销回执领域服务：采收办理撤销后签发，产地加工凭回执补登已切制鲜料。

回执区分「鲜料未加工」和「鲜料已加工」两种撤销状态：
- 未加工：回执无需补登，核对完成即可。
- 已加工：产地加工必须凭回执补登撤销前实际用掉的鲜料，回执核对后才算办结。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.workflow import (
    append_history,
    first_value,
    now_iso,
    receipt_status_of,
)
from app.store import store

class FreshReceiptService(BaseModuleService):
    MODULE = "fresh_receipt"
    ENTITY = "鲜料撤销回执"
    OPERATION_TERM = "补录回执"
    LIST_FIELDS = [
        "回执编号", "关联采收批次", "撤销状态", "回执状态", "核对状态", "已用鲜料公斤",
        "已切制鲜料公斤", "受影响成品", "受影响箱", "锁定箱", "关联补报申请",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["关联采收批次", "撤销状态"]
    STATUS_ORDER = ["待核对", "已核对", "无需补登", "已撤回"]
    # 签发回执只做登记，回执状态由核对动作推进。
    ACTION_RULES = {"核对回执": "已核对", "回执可核对": "待核对", "撤回回执": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回回执"]
    RECORD_ACTIONS: list[str] = []
    ACTION_ALIASES = {
        "登记核对": "核对回执",
        "凭回执核对": "核对回执",
        "核对受影响成品": "核对回执",
        "标记待核对": "回执可核对",
        "开启核对": "回执可核对",
    }
    ACTION_HOLD = None
    RELATED_MODULES = ("processing", "fresh_supplement")
    CODE_PREFIX = "FR"
    # 采收办理撤销后其主状态已不是「已确认」，回执由撤销动作签发，不走级联校验。
    SKIP_CASCADE = True

    def _validate_entry(self, values: dict[str, Any]) -> list[str]:
        errors = []
        harvest_id = first_value(values, "关联采收批次")
        if not harvest_id:
            return errors
        harvest = store.find_by_field("harvest", "登记编号", harvest_id)
        if harvest is None:
            errors.append(f"采收批次 {harvest_id} 不存在")
        elif not harvest.get("撤销状态") and harvest.get("status") != "已撤回":
            errors.append(f"采收批次 {harvest_id} 尚未办理撤销，不能签发鲜料撤销回执")
        else:
            existing = [
                row for row in store.rows(self.MODULE)
                if str(row.get("关联采收批次")) == str(harvest_id)
                and row.get("status") != "已撤回"
            ]
            if existing:
                errors.append(f"采收批次 {harvest_id} 已有鲜料撤销回执 {existing[-1].get('回执编号')}")
        state = str(values.get("撤销状态") or "")
        if state and state not in ("鲜料未加工", "鲜料已加工"):
            errors.append("撤销状态须为「鲜料未加工」或「鲜料已加工」")
        return errors

    def _initial_status(self, values: dict[str, Any]) -> str:
        return "无需补登" if str(values.get("撤销状态")) == "鲜料未加工" else "待核对"

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        values = dict(values)
        values.setdefault("回执状态", self._initial_status(values))
        values.setdefault("核对状态", self._initial_status(values))
        result = super()._create_entry(values)
        entry, errors = result
        if entry is None:
            return result
        entry["回执编号"] = entry.get("回执编号") or entry.get("登记编号")
        entry["登记编号"] = entry["回执编号"]
        entry["pending"] = entry.get("status") != "无需补登"
        return result

    def _validate_action_values(
        self, entry: dict[str, Any], action: str, values: dict[str, Any]
    ) -> str | None:
        if action == "核对回执" and receipt_status_of(entry) == "已核对":
            return "回执已经核对，不可重复办理"
        if action == "核对回执":
            state = entry.get("核对状态") or entry.get("回执状态") or entry.get("status")
            if state == "无需补登":
                return "该回执为「鲜料未加工」，无需补登也无需核对"
            if entry.get("补登") is not True:
                return "回执尚未凭鲜料补登，不能核对受影响成品"
            if entry.get("复核状态") != "已确认":
                return "本次复核尚未确认，回执不能核对受影响成品"
        if action == "回执可核对" and entry.get("撤销状态") != "鲜料已加工":
            return "只有「鲜料已加工」的回执才需要核对"
        return None

    def _after_action(
        self, entry: dict[str, Any], action: str, values: dict[str, Any], previous: str | None
    ) -> str | None:
        if action == "核对回执":
            entry["核对状态"] = "已核对"
            entry["核对时间"] = now_iso()
            entry["核对人"] = first_value(values, "核对人", "负责人") or entry.get("负责人")
            self._lock_affected_boxes(entry)
        elif action == "撤回回执":
            entry["核对状态"] = "已撤回"
        elif action == "回执可核对":
            entry["核对状态"] = "待核对"
            entry["补登完成"] = True
        append_history(entry, action, entry.get("status") or "", values.get("备注说明") or "")
        return None

    @staticmethod
    def _lock_affected_boxes(entry: dict[str, Any]) -> None:
        """称重补传后回执记录实际锁定的箱，供原补报申请核对交班范围。"""
        if entry.get("撤销状态") != "鲜料已加工":
            return
        supplement_id = entry.get("关联补报申请")
        supplement = store.find_by_field("fresh_supplement", "登记编号", supplement_id) if supplement_id else None
        boxes = [
            item for item in str(entry.get("受影响箱") or "").replace("、", ",").split(",")
            if item.strip()
        ]
        if supplement and supplement.get("称重回执状态") == "已回传":
            entry["锁定箱"] = str(supplement.get("实际锁定箱") or entry.get("受影响箱") or "")
            entry["锁定依据"] = "称重补传回执"
        elif boxes:
            entry["锁定箱"] = str(entry.get("受影响箱"))
            entry["锁定依据"] = "待称重回执"

    def list_receipts_for_harvest(self, harvest_id: str) -> list[dict[str, Any]]:
        return [row for row in store.rows(self.MODULE) if str(row.get("关联采收批次")) == str(harvest_id)]

    def latest_receipt(self, harvest_id: str) -> dict[str, Any] | None:
        receipts = self.list_receipts_for_harvest(harvest_id)
        return receipts[-1] if receipts else None


def find_receipt(harvest_id: str, receipt_id: str | None = None) -> dict[str, Any] | None:
    """供产地加工查找指定回执，未指定时取该采收最近一张有效回执。"""
    from app.store import store

    rows = store.rows("fresh_receipt")
    if receipt_id:
        return next((row for row in rows if str(row.get("回执编号")) == str(receipt_id)), None)
    for row in reversed(rows):
        if str(row.get("关联采收批次")) == str(harvest_id) and row.get("status") != "已撤回":
            return row
    return None


def used_amount(receipt: dict[str, Any]) -> float | None:
    from app.services.workflow import to_number

    value = to_number(receipt.get("已用鲜料公斤"))
    return value if value and value > 0 else None


def processing_after_withdrawal(harvest: dict[str, Any], at: Any) -> list[dict[str, Any]]:
    """找出撤销之后才开始、却仍写入原采收批次的加工记录。"""
    from app.services.workflow import time_after

    withdrawn_at = harvest.get("撤销时间") or ""
    return [
        row for row in store.rows("processing")
        if str(row.get("关联采收批次")) == str(harvest.get("登记编号"))
        and time_after(at, withdrawn_at)
    ]
