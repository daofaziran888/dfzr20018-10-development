"""鲜料撤销补报申请领域服务。

负责人撤销混入外地鲜料的采收后，代班为关联成品提交补报，记录撤销前已经切制的
鲜料。申请状态保留「待证 → 可确认」的完整办理经过：

- 提交补报：申请进入「待证」，此时称重回执尚未回传，只能核对现场发现，
  未经核对的重量不能算到受影响成品上；
- 回传称重：称重补传后原申请记录实际锁定的箱，申请转为「可确认」；
- 交班确认：复核已提交而称重未回传时，班长只能先放行该车无争议箱，
  整张交班仍等待本次复核；疑似受影响的成品不能交给车队。
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from app.services.base import BaseModuleService
from app.services.workflow import (
    append_history,
    first_value,
    join_boxes,
    now_iso,
    receipt_status_of,
    split_boxes,
)
from app.store import store

STATUS_TO_VERIFY = "待证"
STATUS_VERIFIABLE = "可确认"
STATUS_HANDED_OVER = "已交班"
STATUS_WITHDRAWN = "已撤回"

HANDOVER_WAITING = "整张交班仍等待本次复核"
HANDOVER_UNDISPUTED = "无争议箱已允许交班"
HANDOVER_DONE = "已交班"
HANDOVER_NONE = "尚未交班"


class FreshSupplementService(BaseModuleService):
    MODULE = "fresh_supplement"
    ENTITY = "鲜料撤销补报申请"
    OPERATION_TERM = "提交补报"
    LIST_FIELDS = [
        "关联采收批次", "关联加工记录", "关联成品", "同名成品组", "代班人",
        "撤销前已切制鲜料公斤", "疑似受影响箱", "无争议箱", "实际锁定箱",
        "称重回执状态", "交班车辆", "该车箱号", "交班状态", "申请状态",
        "登记编号", "负责人", "生效版本", "备注说明", "办理摘要",
    ]
    REQUIRED_FIELDS = ["关联采收批次", "关联成品"]
    STATUS_ORDER = [STATUS_TO_VERIFY, STATUS_VERIFIABLE, STATUS_HANDED_OVER, STATUS_WITHDRAWN]
    ACTION_RULES = {
        "提交补报": STATUS_TO_VERIFY,
        "回传称重": STATUS_VERIFIABLE,
        "交班确认": STATUS_HANDED_OVER,
        "撤回补报": STATUS_WITHDRAWN,
    }
    NEGATIVE_ACTIONS = ["撤回补报"]
    RECORD_ACTIONS = ["登记现场发现"]
    ACTION_ALIASES = {
        "提交补报申请": "提交补报",
        "代班补报": "提交补报",
        "称重回传": "回传称重",
        "回传称重回执": "回传称重",
        "补传称重": "回传称重",
        "补传称重回执": "回传称重",
        "交班": "交班确认",
        "发交班确认": "交班确认",
        "发交班": "交班确认",
        "允许交班": "交班确认",
        "放行无争议箱": "交班确认",
        "撤回申请": "撤回补报",
    }
    ACTION_HOLD = None
    RELATED_MODULES = ("processing", "fresh_receipt")
    CODE_PREFIX = "FS"
    # 补报针对的正是已撤销采收，不能再用上游「已确认」级联校验拦下。
    SKIP_CASCADE = True
    EXTRA_FIELDS = [
        "关联鲜料撤销回执", "称重回执编号", "复核状态", "复核人",
        "复核提交时间", "复核确认时间", "现场发现",
    ]

    # ---------------------------------------------------------------- 登记

    def _normalize_values(self, values: dict[str, Any]) -> dict[str, Any]:
        alias = {
            "切片鲜料公斤": "撤销前已切制鲜料公斤",
            "已切制鲜料公斤": "撤销前已切制鲜料公斤",
            "切制鲜料公斤": "撤销前已切制鲜料公斤",
            "受影响箱": "疑似受影响箱",
            "待证箱": "疑似受影响箱",
            "疑似箱": "疑似受影响箱",
            "隔离箱": "无争议箱",
            "另一组箱号": "无争议箱",
            "已隔开箱": "无争议箱",
            "车辆": "交班车辆",
            "车牌": "交班车辆",
            "承运车辆": "交班车辆",
            "箱号": "该车箱号",
            "本次箱号": "该车箱号",
            "关联采收批次": "关联采收批次",
            "关联采收": "关联采收批次",
            "采收批次": "关联采收批次",
            "加工记录": "关联加工记录",
            "成品": "关联成品",
            "同名成品": "同名成品组",
            "成品组": "同名成品组",
            "补报人": "代班人",
        }
        for source, target in alias.items():
            if target not in values or not str(values.get(target) or "").strip():
                if source in values:
                    values[target] = values[source]
                values.pop(source, None)
        return values

    def _validate_entry(self, values: dict[str, Any]) -> list[str]:
        harvest_id = values.get("关联采收批次")
        if not harvest_id:
            return []
        harvest = store.find_by_field("harvest", "登记编号", harvest_id)
        if harvest is None:
            return [f"采收批次 {harvest_id} 不存在"]
        if not harvest.get("撤销状态"):
            return [f"采收批次 {harvest_id} 尚未办理撤销，不能提交补报申请"]
        receipt = self._receipt_for(harvest_id, values.get("关联鲜料撤销回执"))
        if receipt and receipt.get("撤销状态") != "鲜料已加工":
            return ["该撤销回执为「鲜料未加工」，没有已切制鲜料需要补报"]
        if not receipt:
            values["关联鲜料撤销回执"] = (harvest.get("关联撤销回执") or "")
            if not values["关联鲜料撤销回执"]:
                return [f"采收批次 {harvest_id} 没有鲜料撤销回执，无法提交补报"]
        return []

    def _validate_action_values(
        self, entry: dict[str, Any], action: str, values: dict[str, Any]
    ) -> str | None:
        if action == "回传称重":
            if entry.get("status") == STATUS_WITHDRAWN:
                return "补报申请已撤回，不能再回传称重"
            if not first_value(values, "称重回执编号", "称重凭证"):
                return "回传称重须填写称重回执编号"
        if action == "交班确认":
            return self._validate_handover(entry, values)
        return None

    def _validate_handover(self, entry: dict[str, Any], values: dict[str, Any]) -> str | None:
        if entry.get("status") == STATUS_WITHDRAWN:
            return "补报申请已撤回，不能交班确认"
        vehicle_boxes = split_boxes(first_value(values, "该车箱号", "交班箱号") or entry.get("该车箱号"))
        disputed = split_boxes(entry.get("疑似受影响箱"))
        undisputed = split_boxes(entry.get("无争议箱"))
        if not vehicle_boxes:
            return "缺少该车箱号，无法核对无争议箱"
        if entry.get("称重回执状态") == "已回传":
            return self._validate_weighed_handover(entry, vehicle_boxes, disputed, undisputed)
        # 复核已提交而称重未回传时，班长不能把疑似受影响的成品交给车队。
        processing = self._processing_of(entry)
        if not self._review_submitted(entry, processing):
            if entry.get("复核状态") != "已提交":
                return "本次复核尚未提交，不能交班确认"
        suspected_on_truck = [box for box in vehicle_boxes if box in disputed]
        if suspected_on_truck:
            return (
                f"{HANDOVER_WAITING}：箱 {'、'.join(suspected_on_truck)} 疑似受本次撤销影响，"
                "称重回执未回传前不能交给车队"
            )
        if not undisputed:
            return f"{HANDOVER_WAITING}：该车没有登记无争议箱，无法先行放行"
        if not all(box in undisputed for box in vehicle_boxes):
            return f"{HANDOVER_WAITING}：该车仍有箱未列入无争议箱"
        values["仅交无争议箱"] = "是"
        return None

    @staticmethod
    def _validate_weighed_handover(entry: dict[str, Any], vehicle_boxes: list[str],
                                   disputed: list[str], undisputed: list[str]) -> str | None:
        locked = split_boxes(entry.get("实际锁定箱"))
        if not locked:
            return "称重已回传但未锁定任何箱，请先核对实际锁定箱"
        if any(box in locked for box in vehicle_boxes) and not all(
            box in undisputed for box in vehicle_boxes
        ):
            return f"{HANDOVER_WAITING}：箱 {'、'.join(locked)} 已被本次复核锁定"
        return None

    def _initial_status(self, values: dict[str, Any]) -> str:
        return STATUS_TO_VERIFY

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        values = self._normalize_values(dict(values))
        result = super()._create_entry(values)
        entry, errors = result
        if entry is None:
            return result
        harvest = store.find_by_field("harvest", "登记编号", entry.get("关联采收批次") or "")
        receipt = self._receipt_for(entry.get("关联采收批次") or "",
                                    entry.get("关联鲜料撤销回执"))
        entry["称重回执状态"] = entry.get("称重回执状态") or "未回传"
        entry["交班状态"] = entry.get("交班状态") or HANDOVER_NONE
        entry["申请状态"] = STATUS_TO_VERIFY
        entry["代班人"] = entry.get("代班人") or entry.get("负责人")
        entry["复核结果"] = "等待本次复核"
        if harvest and harvest.get("撤销时间"):
            entry["撤销时间"] = harvest.get("撤销时间")
        if receipt:
            entry["关联鲜料撤销回执"] = receipt.get("回执编号")
            receipt["关联补报申请"] = entry.get("登记编号")
            if not entry.get("撤销前已切制鲜料公斤") and receipt.get("已切制鲜料公斤"):
                entry["撤销前已切制鲜料公斤"] = receipt.get("已切制鲜料公斤")
            append_history(receipt, "提交补报", receipt.get("回执状态") or "",
                           f"补报申请 {entry.get('登记编号')}")
        if not entry.get("撤销前已切制鲜料公斤") and entry.get("关联加工记录"):
            proc = store.find_by_field("processing", "登记编号", entry.get("关联加工记录"))
            if proc and proc.get("耗用鲜料公斤"):
                entry["撤销前已切制鲜料公斤"] = proc.get("耗用鲜料公斤")
        history = entry.get("办理经过")
        if isinstance(history, list) and history and history[-1].get("说明") == "":
            history[-1]["说明"] = (
                f"代班 {entry.get('代班人') or '—'} 为 {entry.get('关联成品')} 提交补报"
            )
            entry["办理摘要"] = "；".join(
                f"{item.get('动作')}→{item.get('状态')}" for item in history
            )
        entry.pop("登记方式", None)
        return result

    # ---------------------------------------------------------------- 动作

    def _after_action(
        self, entry: dict[str, Any], action: str, values: dict[str, Any], previous: str | None
    ) -> str | None:
        entry.pop("登记方式", None)
        if action == "回传称重":
            receipt_no = first_value(values, "称重回执编号", "称重凭证")
            entry["称重回执编号"] = receipt_no
            entry["称重回执状态"] = "已回传"
            entry["称重回传时间"] = first_value(values, "回传时间") or now_iso()
            locked = self._resolve_locked_boxes(entry, values)
            entry["实际锁定箱"] = join_boxes(locked)
            entry["锁定依据"] = "称重补传回执"
            entry["复核结果"] = "称重已回传，复核可确认"
            processing = self._processing_of(entry)
            if processing:
                processing["称重回执状态"] = "已回传"
                processing["称重回执编号"] = receipt_no
                append_history(processing, "称重回传", processing.get("status") or "",
                               f"称重回执 {receipt_no} 已回传")
            receipt = self._receipt_for(entry.get("关联采收批次") or "", entry.get("关联鲜料撤销回执"))
            if receipt:
                receipt["称重回执状态"] = "已回传"
                receipt["锁定箱"] = entry["实际锁定箱"]
                receipt["锁定依据"] = "称重补传回执"
                append_history(receipt, "称重回传", receipt.get("回执状态") or "",
                               f"实际锁定箱 {entry['实际锁定箱']}")
            append_history(entry, action, entry.get("status") or "",
                           f"称重补传，实际锁定箱 {entry['实际锁定箱']}；{STATUS_TO_VERIFY}→{STATUS_VERIFIABLE}")
            return f"称重已补传，申请从「{STATUS_TO_VERIFY}」转为「{STATUS_VERIFIABLE}」"
        if action == "交班确认":
            boxes = split_boxes(first_value(values, "该车箱号", "交班箱号") or entry.get("该车箱号"))
            entry["交班车辆"] = first_value(values, "交班车辆", "车辆") or entry.get("交班车辆")
            entry["该车箱号"] = join_boxes(boxes)
            if values.get("仅交无争议箱") == "是":
                entry["交班状态"] = HANDOVER_UNDISPUTED
                entry["本次放行箱"] = join_boxes(
                    [box for box in boxes if box in split_boxes(entry.get("无争议箱"))]
                )
                entry["待复核箱"] = join_boxes(
                    [box for box in boxes if box not in split_boxes(entry.get("无争议箱"))]
                )
                entry["复核结果"] = "本次复核完成后整张交班"
                # 只放行无争议箱时，申请本身仍停留在待证，继续等本次复核。
                entry["status"] = STATUS_TO_VERIFY
                entry["pending"] = True
                entry["abnormal"] = False
                append_history(entry, action, STATUS_TO_VERIFY,
                               f"车辆 {entry.get('交班车辆') or '—'}："
                               f"{HANDOVER_UNDISPUTED}（{'、'.join(split_boxes(entry['本次放行箱']))}），"
                               f"{HANDOVER_WAITING}")
                return f"{HANDOVER_UNDISPUTED}，{HANDOVER_WAITING}"
            entry["交班状态"] = HANDOVER_DONE
            entry["本次放行箱"] = join_boxes(boxes)
            entry["待复核箱"] = ""
            entry["复核结果"] = "称重回传，整张交班已确认"
            append_history(entry, action, entry.get("status") or "",
                           f"车辆 {entry.get('交班车辆') or '—'}：{HANDOVER_DONE}")
            return f"整张交班已确认，放行箱 {entry['本次放行箱']}"
        append_history(entry, action, entry.get("status") or "", values.get("备注说明") or "")
        return None

    # ---------------------------------------------------------------- 读取

    def _enrich_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        copy = deepcopy(entry)
        processing = self._processing_of(copy)
        receipt = self._receipt_for(copy.get("关联采收批次") or "", copy.get("关联鲜料撤销回执"))
        copy["加工复核状态"] = (processing or {}).get("复核状态")
        copy["加工复核结论"] = (processing or {}).get("复核结论")
        copy["回执核对状态"] = receipt_status_of(receipt) if receipt else None
        copy["称重回执状态"] = copy.get("称重回执状态") or "未回传"
        if copy["称重回执状态"] == "已回传" and not copy.get("实际锁定箱"):
            copy["实际锁定箱"] = join_boxes(split_boxes(copy.get("疑似受影响箱")))
        copy["无争议箱是否允许交班"] = self._undisputed_allowed(copy)
        copy["整张交班等待复核"] = self._whole_shift_waiting(copy)
        return copy

    @staticmethod
    def _undisputed_allowed(entry: dict[str, Any]) -> bool:
        boxes = split_boxes(entry.get("无争议箱"))
        return bool(boxes)

    @staticmethod
    def _whole_shift_waiting(entry: dict[str, Any]) -> bool:
        if entry.get("称重回执状态") == "已回传":
            return False
        return entry.get("交班状态") != HANDOVER_DONE

    # ---------------------------------------------------------------- 工具

    def _processing_of(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        rows = self._related_processing(entry)
        for row in rows:
            if row.get("补登") or row.get("补登回执"):
                return row
        return rows[0] if rows else None

    def _related_processing(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        """该补报涉及的加工记录：补登的那一笔，以及原始加工记录。"""
        receipt = self._receipt_for(entry.get("关联采收批次") or "", entry.get("关联鲜料撤销回执"))
        harvest_id = entry.get("关联采收批次")
        rows = []
        if receipt:
            for row in store.rows("processing"):
                if str(row.get("关联鲜料撤销回执")) == str(receipt.get("回执编号")) and row.get("status") != STATUS_WITHDRAWN:
                    rows.append(row)
            if receipt.get("补登加工记录"):
                row = store.find_by_field("processing", "登记编号", receipt.get("补登加工记录"))
                if row and row not in rows:
                    rows.append(row)
        proc_id = entry.get("关联加工记录")
        if proc_id:
            row = store.find_by_field("processing", "登记编号", proc_id)
            if row and row not in rows:
                rows.append(row)
        return rows

    @staticmethod
    def _receipt_for(harvest_id: str, receipt_id: str | None) -> dict[str, Any] | None:
        from app.services.fresh_receipt import find_receipt

        return find_receipt(harvest_id, receipt_id)

    @staticmethod
    def _weighing_returned(entry: dict[str, Any]) -> bool:
        return str(entry.get("称重回执状态") or "") == "已回传"

    def _review_submitted(self, entry: dict[str, Any], processing: dict[str, Any] | None) -> bool:
        if entry.get("复核状态") == "已提交":
            return True
        return any(
            row.get("复核状态") in ("已提交", "已确认")
            for row in self._related_processing(entry)
        )

    def _resolve_locked_boxes(self, entry: dict[str, Any], values: dict[str, Any]) -> list[str]:
        supplied = split_boxes(first_value(values, "实际锁定箱", "锁定箱"))
        if supplied:
            return supplied
        receipt = self._receipt_for(entry.get("关联采收批次") or "", entry.get("关联鲜料撤销回执"))
        if receipt and receipt.get("锁定箱"):
            return split_boxes(receipt.get("锁定箱"))
        # 称重核对后，疑似受影响的箱就是实际被锁定的箱。
        return split_boxes(entry.get("疑似受影响箱"))
