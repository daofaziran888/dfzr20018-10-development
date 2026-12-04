"""产地加工领域服务：校验采收批次已确认后才允许加工登记。

采收办理撤销后，撤销前已经切制的鲜料只能凭「鲜料撤销回执」补登：
- 补登必须绑定原称重凭证，同一笔补登只生成/沿用原加工回执，不新建有效加工批次；
- 撤销之后才开始切制的，不得写入原采收批次的有效加工；
- 原称重回执未回传前允许登记现场发现，但未经核对的重量不能算到受影响成品上。

补登完成后，加工经办人为该班次提交复核，申请从「待证」走到「可确认」，
复核过程完整留在「办理经过」里，供班长据此决定是否发交班确认。
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from app.services.base import BaseModuleService
from app.services.fresh_receipt import find_receipt
from app.services.workflow import (
    append_history,
    first_value,
    format_number,
    is_withdrawn,
    now_iso,
    receipt_verified,
    time_after,
    to_number,
)
from app.store import store

STATUS_DRAFT = "草稿"
STATUS_PENDING = "待确认"        # 已登记，等待复核
STATUS_CONFIRMED = "已确认"      # 有效加工
STATUS_SITE_FIND = "现场发现已登记"
STATUS_TO_VERIFY = "待证"        # 补登后提交复核
STATUS_VERIFIABLE = "可确认"     # 称重已回传，复核可确认
STATUS_WITHDRAWN = "已撤回"


class ProcessingService(BaseModuleService):
    MODULE = "processing"
    ENTITY = "加工记录"
    OPERATION_TERM = "登记加工"
    LIST_FIELDS = [
        "加工方法", "加工日期", "成品名称", "出品率", "耗用鲜料公斤",
        "原称重凭证", "关联箱号", "登记编号", "负责人", "生效版本",
        "备注说明", "办理摘要",
    ]
    REQUIRED_FIELDS = ["加工方法", "加工日期", "成品名称"]
    STATUS_ORDER = [
        STATUS_DRAFT, STATUS_PENDING, STATUS_CONFIRMED, STATUS_TO_VERIFY,
        STATUS_VERIFIABLE, STATUS_SITE_FIND, STATUS_WITHDRAWN,
    ]
    ACTION_RULES = {
        "登记加工": STATUS_CONFIRMED,
        "提交确认": STATUS_PENDING,
        "撤回记录": STATUS_WITHDRAWN,
        # 补登撤销鲜料不按普通加工推进状态，交给复核动作决定。
        "补登撤销鲜料": STATUS_CONFIRMED,
        "复核现场发现": STATUS_SITE_FIND,
        "提交复核": STATUS_TO_VERIFY,
        "确认复核": STATUS_VERIFIABLE,
    }
    NEGATIVE_ACTIONS = ["撤回记录"]
    RECORD_ACTIONS = ["补登撤销鲜料"]
    ACTION_ALIASES = {
        "补登鲜料": "补登撤销鲜料",
        "凭回执补登": "补登撤销鲜料",
        "补登已切制鲜料": "补登撤销鲜料",
        "登记现场发现": "登记现场发现",
        "现场发现登记": "登记现场发现",
        "提交加工复核": "提交复核",
        "复核提交": "提交复核",
        "确认加工复核": "确认复核",
        "复核确认": "确认复核",
        "登记切制": "登记加工",
        "切制登记": "登记加工",
    }
    ACTION_HOLD = None
    RELATED_MODULES = ("fresh_receipt",)
    CODE_PREFIX = "PROC"
    EXTRA_FIELDS = [
        "关联鲜料撤销回执", "称重回执状态", "称重凭证", "现场发现",
        "有效加工", "补登回执", "受影响成品", "涉及受影响成品", "加工时间",
    ]

    # ---------------------------------------------------------------- 登记

    def _normalize_values(self, values: dict[str, Any]) -> dict[str, Any]:
        alias = {
            "使用鲜料公斤": "耗用鲜料公斤",
            "切制鲜料公斤": "耗用鲜料公斤",
            "已切制鲜料公斤": "耗用鲜料公斤",
            "称重凭证": "原称重凭证",
            "称重凭证编号": "原称重凭证",
            "称重单号": "原称重凭证",
            "箱号": "关联箱号",
            "切制时间": "加工时间",
            "开始切制时间": "加工时间",
            "加工批次": "关联采收批次",
            "采收批次": "关联采收批次",
            "撤销回执": "关联鲜料撤销回执",
            "鲜料撤销回执": "关联鲜料撤销回执",
            "回执编号": "关联鲜料撤销回执",
        }
        for source, target in alias.items():
            if target not in values or not str(values.get(target) or "").strip():
                if source in values:
                    values[target] = values[source]
                values.pop(source, None)
        if values.get("加工日期") and not str(values.get("加工时间") or "").strip():
            values["加工时间"] = values["加工日期"]
        return values

    def _mode_for(self, values: dict[str, Any], harvest: dict[str, Any] | None) -> str:
        """登记方式未显式给出时，按采收状态和随附字段推断补登或现场发现。"""
        mode = str(values.get("登记方式") or "").strip()
        if mode:
            return mode
        if not harvest or not (is_withdrawn(harvest.get("status")) or harvest.get("撤销状态")):
            return ""
        if first_value(values, "关联鲜料撤销回执", "鲜料撤销回执", "关联回执", "原称重凭证"):
            return "补登撤销鲜料"
        return ""

    def _validate_entry(self, values: dict[str, Any]) -> list[str]:
        harvest_id = values.get("关联采收批次")
        if not harvest_id:
            return []
        harvest = store.find_by_field("harvest", "登记编号", harvest_id)
        if harvest is None:
            return [f"采收批次 {harvest_id} 不存在"]

        mode = self._mode_for(values, harvest)
        if mode == "补登撤销鲜料":
            return self._validate_supplement(values, harvest)
        if mode == "登记现场发现":
            return self._validate_find(values, harvest)

        if harvest.get("status") != "已确认":
            if is_withdrawn(harvest.get("status")) or harvest.get("撤销状态"):
                return [
                    f"采收批次 {harvest_id} 已撤销；撤销前已切制的请走「补登撤销鲜料」，"
                    "撤销后开始的切制不能写入原批次有效加工"
                ]
            return [f"采收批次 {harvest_id} 状态为 {harvest.get('status')}，需先确认采收"]
        return []

    def _validate_supplement(self, values: dict[str, Any], harvest: dict[str, Any]) -> list[str]:
        errors = []
        harvest_id = harvest.get("登记编号")
        if not (is_withdrawn(harvest.get("status")) or harvest.get("撤销状态")):
            errors.append(f"采收批次 {harvest_id} 尚未撤销，无需补登撤销鲜料")
        receipt_id = first_value(values, "关联鲜料撤销回执", "鲜料撤销回执", "关联回执")
        receipt = find_receipt(harvest_id, receipt_id)
        if receipt is None:
            errors.append(f"采收批次 {harvest_id} 没有可用的鲜料撤销回执，无法补登")
            return errors
        if receipt.get("撤销状态") != "鲜料已加工":
            errors.append("该撤销回执为「鲜料未加工」，没有已切制鲜料需要补登")
            return errors
        at = first_value(values, "加工时间", "加工开始时间") or values.get("加工日期")
        if not at:
            errors.append("补登撤销前已切制的鲜料必须填写原加工时间")
        elif time_after(at, harvest.get("撤销时间")):
            errors.append("补登的加工时间晚于撤销时间，不能计入原批次已切制鲜料")
        if receipt_verified(receipt):
            errors.append("该回执已经核对，不能再次补登")
        # 同一笔只生成原加工回执：该回执已被补登过就不再新建记录。
        if any(
            str(row.get("关联鲜料撤销回执")) == str(receipt.get("回执编号"))
            and (row.get("补登回执") or row.get("补登"))
            and row.get("status") != STATUS_WITHDRAWN
            and not time_after(row.get("加工时间"), harvest.get("撤销时间"))
            for row in store.rows("processing")
        ):
            errors.append(
                f"回执 {receipt.get('回执编号')} 已经补登，同一笔只生成原加工回执"
            )
        # 确实发生在撤销前的加工必须绑定原称重凭证
        if not first_value(values, "原称重凭证", "称重凭证", "称重凭证编号"):
            errors.append("补登撤销前已切制的鲜料必须绑定原称重凭证")
        amount = to_number(first_value(values, "耗用鲜料公斤", "使用鲜料公斤", "切制鲜料公斤"))
        if amount is None:
            errors.append("补登撤销鲜料须填写实际用掉的鲜料公斤")
        elif amount <= 0:
            errors.append("补登的鲜料公斤必须大于 0")
        else:
            already = sum(
                to_number(row.get("耗用鲜料公斤")) or 0
                for row in store.rows("processing")
                if str(row.get("关联鲜料撤销回执")) == str(receipt.get("回执编号"))
                and row.get("status") != STATUS_WITHDRAWN
            )
            limit = receipt.get("已用鲜料公斤")
            if limit and already + amount > (to_number(limit) or 0):
                errors.append(
                    f"补登累计 {format_number(already + amount)} 公斤"
                    f"超过回执已用鲜料 {limit} 公斤"
                )
        return errors

    def _validate_find(self, values: dict[str, Any], harvest: dict[str, Any]) -> list[str]:
        errors = []
        if not (is_withdrawn(harvest.get("status")) or harvest.get("撤销状态")):
            errors.append("只有已撤销的采收批次才能登记撤销现场发现")
        if str(first_value(values, "称重回执状态", "称重状态") or "") == "已回传":
            errors.append("称重回执已经回传，请核对重量后补登，不再走现场发现登记")
        if str(first_value(values, "涉及受影响成品", "位于受影响成品", "影响受影响成品") or "") in ("是", "true", "True", "1"):
            errors.append("未经核对的重量不能算到受影响成品上")
        if to_number(first_value(values, "耗用鲜料公斤", "使用鲜料公斤")):
            errors.append("现场发现登记不能填写未经核对的鲜料重量")
        return errors

    def _skip_cascade(self, values: dict[str, Any]) -> bool:
        harvest = store.find_by_field("harvest", "登记编号", str(values.get("关联采收批次") or ""))
        return self._mode_for(values, harvest) in ("补登撤销鲜料", "登记现场发现")

    def _initial_status(self, values: dict[str, Any]) -> str:
        harvest = store.find_by_field("harvest", "登记编号", str(values.get("关联采收批次") or ""))
        if self._mode_for(values, harvest) == "登记现场发现":
            return STATUS_SITE_FIND
        return self.STATUS_ORDER[0]

    def _create_error(self, values: dict[str, Any]) -> str | None:
        errors = self._validate_entry(values)
        return "；".join(errors) if errors else None

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        values = self._normalize_values(dict(values))
        harvest = store.find_by_field("harvest", "登记编号", str(values.get("关联采收批次") or ""))
        mode = self._mode_for(values, harvest)
        values["登记方式"] = mode
        if mode == "补登撤销鲜料":
            receipt = find_receipt(
                str(values.get("关联采收批次") or ""),
                first_value(values, "关联鲜料撤销回执", "鲜料撤销回执", "关联回执"),
            )
            if receipt and not receipt_verified(receipt):
                values.setdefault("关联鲜料撤销回执", receipt.get("回执编号"))
                values.setdefault("耗用鲜料公斤", receipt.get("已用鲜料公斤"))
                values.setdefault("关联箱号", receipt.get("受影响箱"))
        result = super()._create_entry(values)
        entry, errors = result
        if entry is None:
            return result
        if mode == "补登撤销鲜料":
            receipt = find_receipt(
                str(entry.get("关联采收批次") or ""),
                entry.get("关联鲜料撤销回执"),
            )
            # 补登只生成原加工回执，随后由该班次提交复核进入「待证」。
            entry["status"] = STATUS_TO_VERIFY
            entry["pending"] = True
            entry["abnormal"] = False
            entry["补登"] = True
            entry["有效加工"] = False
            entry["补登回执"] = receipt.get("回执编号") if receipt else entry.get("关联鲜料撤销回执")
            if receipt:
                receipt["补登"] = True
                receipt["补登加工记录"] = entry.get("登记编号")
                receipt["补登时间"] = now_iso()
                receipt["复核状态"] = receipt.get("复核状态") or "待提交"
                append_history(
                    receipt, "凭回执补登", receipt.get("回执状态") or "",
                    f"补登加工记录 {entry.get('登记编号')}，沿用原加工回执",
                )
            append_history(entry, "补登撤销鲜料", STATUS_TO_VERIFY,
                           "沿用原加工回执，补登完成，等待本班次提交复核")
        elif mode == "登记现场发现":
            entry["现场发现"] = True
            entry["有效加工"] = False
            entry["耗用鲜料公斤"] = None
            receipt = find_receipt(str(entry.get("关联采收批次") or ""), entry.get("关联鲜料撤销回执"))
            if receipt:
                receipt["现场发现"] = str(receipt.get("现场发现") or "")
                receipt["现场发现"] = "、".join(
                    filter(None, [receipt.get("现场发现"), str(entry.get("登记编号"))])
                )
                append_history(receipt, "登记现场发现", receipt.get("回执状态") or "",
                               "未经核对，不计入受影响成品重量")
        entry.pop("登记方式", None)
        return result

    # ---------------------------------------------------------------- 动作

    def _validate_action(self, entry: dict[str, Any], action: str) -> str | None:
        harvest_id = entry.get("关联采收批次")
        harvest = store.find_by_field("harvest", "登记编号", harvest_id) if harvest_id else None

        if action == "登记加工":
            if harvest and is_withdrawn(harvest.get("status")):
                return f"采收批次 {harvest_id} 已撤销，不能直接{action}"
            if harvest and harvest.get("status") != "已确认":
                return f"采收批次 {harvest_id} 未确认，无法{action}"
        if action == "补登撤销鲜料":
            if entry.get("补登回执"):
                return f"加工记录 {entry.get('登记编号')} 同一笔补登只生成原加工回执，不能重复补登"
            if not harvest or not (is_withdrawn(harvest.get("status")) or harvest.get("撤销状态")):
                return "只有已撤销的采收批次才能补登撤销鲜料"
            if not entry.get("原称重凭证"):
                return "补登撤销鲜料必须绑定原称重凭证"
            if entry.get("status") == STATUS_WITHDRAWN:
                return "加工记录已撤回，不能补登"
            return "该加工记录已经完成补登受理，请走「提交复核」办理后续复核"
        if action in ("提交复核", "确认复核"):
            if entry.get("补登") is not True and not entry.get("补登回执"):
                return "只有凭鲜料撤销回执补登的加工记录才需要提交复核"
            if entry.get("status") == STATUS_WITHDRAWN:
                return "加工记录已撤回，不能提交复核"
        if action == "提交复核" and entry.get("复核状态") in ("已提交", "已确认"):
            return "该班次已经提交复核，正在等待称重回执"
        if action == "确认复核":
            if entry.get("复核状态") != "已提交":
                return "复核尚未提交，不能直接确认"
            if not self._weighing_returned(entry):
                return "称重回执尚未回传，不能确认复核"
        return None

    def _validate_action_values(
        self, entry: dict[str, Any], action: str, values: dict[str, Any]
    ) -> str | None:
        if action == "确认复核" and str(values.get("复核结论") or "") == "退回":
            return "复核结论为退回，不能确认"
        return None

    def _after_action(
        self, entry: dict[str, Any], action: str, values: dict[str, Any], previous: str | None
    ) -> str | None:
        entry.pop("登记方式", None)
        if action == "提交复核":
            operator = first_value(values, "复核人", "加工经办人", "经办人") or entry.get("负责人")
            entry["复核人"] = operator
            entry["复核提交时间"] = now_iso()
            entry["复核状态"] = "已提交"
            entry["复核结论"] = None
            append_history(entry, action, entry.get("status") or "",
                           f"加工经办人 {operator or '未署名'} 已提交复核")
            receipt = find_receipt(entry.get("关联采收批次") or "", entry.get("关联鲜料撤销回执"))
            if receipt:
                receipt["复核状态"] = "已提交"
                append_history(receipt, action, receipt.get("回执状态") or "", "关联补登加工已提交复核")
            return f"{self.ENTITY}已提交复核，等待称重回执"
        if action == "确认复核":
            entry["复核结论"] = "通过"
            entry["复核确认时间"] = now_iso()
            entry["复核状态"] = "已确认"
            entry["有效加工"] = True
            append_history(entry, action, entry.get("status") or "",
                           f"称重回执已回传，锁定箱 {entry.get('关联箱号') or '—'}")
            receipt = find_receipt(entry.get("关联采收批次") or "", entry.get("关联鲜料撤销回执"))
            if receipt:
                receipt["复核状态"] = "已确认"
                # 复核通过只是让回执可以核对受影响成品，核对本身仍走回执的核对动作。
                receipt["核对状态"] = "待核对"
                receipt["回执状态"] = "待核对"
                receipt["status"] = "待核对"
                receipt["pending"] = True
                append_history(receipt, action, "待核对", "确认复核，回执可核对受影响成品")
            return "复核可确认，称重回执已回传"
        if action == "补登撤销鲜料":
            entry["补登"] = True
            entry["有效加工"] = False
            append_history(entry, action, entry.get("status") or "", values.get("备注说明") or "")
            return None
        append_history(entry, action, entry.get("status") or "", values.get("备注说明") or "")
        return None

    @staticmethod
    def _weighing_returned(entry: dict[str, Any]) -> bool:
        return str(entry.get("称重回执状态") or "") == "已回传"

    # ---------------------------------------------------------------- 读取

    def _enrich_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        copy = deepcopy(entry)
        harvest = store.find_by_field("harvest", "登记编号", copy.get("关联采收批次") or "")
        if harvest:
            copy["采收状态"] = harvest.get("status")
            copy["采收撤销状态"] = harvest.get("撤销状态")
            withdrawn_at = harvest.get("撤销时间")
            at = copy.get("加工时间") or copy.get("加工开始时间") or copy.get("加工日期")
            if withdrawn_at and time_after(at, withdrawn_at):
                copy["有效加工"] = False
                copy["撤销后切制"] = True
            elif copy.get("status") != STATUS_WITHDRAWN:
                copy.setdefault("有效加工", True)
        receipt = find_receipt(copy.get("关联采收批次") or "", copy.get("关联鲜料撤销回执"))
        if receipt:
            copy["回执核对状态"] = receipt.get("核对状态") or receipt.get("回执状态")
        return copy


def effective_processing(harvest_id: str) -> list[dict[str, Any]]:
    """该采收批次的全部有效加工：非撤回、非补登、且不在撤销之后开始。"""
    harvest = store.find_by_field("harvest", "登记编号", harvest_id)
    withdrawn_at = harvest.get("撤销时间") if harvest else None
    result = []
    for row in store.rows("processing"):
        if str(row.get("关联采收批次")) != str(harvest_id):
            continue
        if row.get("status") == STATUS_WITHDRAWN or row.get("补登") or row.get("现场发现"):
            continue
        at = row.get("加工时间") or row.get("加工开始时间") or row.get("加工日期")
        if withdrawn_at and time_after(at, withdrawn_at):
            continue
        result.append(row)
    return result
