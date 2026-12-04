"""采收记录领域服务：校验地块已确认后才允许采收，撤销时区分鲜料是否已加工。

撤回记录升级为办理撤销：
- 撤销前产地加工已经用掉鲜料的，撤销状态记为「已撤销（鲜料已加工）」，并签发
  一张需要补登的鲜料撤销回执；
- 没动过鲜料的，记为「已撤销（鲜料未加工）」，回执无需补登。

撤销只针对本次采收编号：同地块其他采收批次（含第二天确认的）不受影响。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.workflow import (
    append_history,
    first_value,
    format_number,
    now_iso,
    time_after,
    to_number,
)
from app.store import store


def _processing_rows(harvest_id: str) -> list[dict[str, Any]]:
    return [
        row for row in store.rows("processing")
        if str(row.get("关联采收批次")) == str(harvest_id)
    ]


def _valid_processing_rows(harvest_id: str) -> list[dict[str, Any]]:
    """写入该采收批次的加工记录：已撤回的补登回执不算有效加工。"""
    return [
        row for row in _processing_rows(harvest_id)
        if row.get("status") != "已撤回" and not row.get("补登回执")
    ]


def used_fresh_before(harvest: dict[str, Any], at: Any) -> float:
    """统计撤销时间点之前、该采收批次实际已经用掉的鲜料。"""
    total = 0.0
    for row in _valid_processing_rows(harvest.get("登记编号") or ""):
        if time_after(row.get("加工日期") or row.get("加工开始时间"), at):
            continue
        amount = to_number(row.get("耗用鲜料公斤"))
        if amount:
            total += amount
    return total


def cutting_started_after(harvest: dict[str, Any], at: Any) -> list[dict[str, Any]]:
    """撤销之后才开始的切制，即便挂在原批次上也不得写入有效加工。"""
    started = []
    for row in _processing_rows(harvest.get("登记编号") or ""):
        if time_after(row.get("加工日期") or row.get("加工开始时间"), at):
            started.append(row)
    return started


class HarvestService(BaseModuleService):
    MODULE = "harvest"
    ENTITY = "采收批次"
    OPERATION_TERM = "登记采收"
    LIST_FIELDS = [
        "采收日期", "采收部位", "鲜重公斤", "采收方法", "登记编号", "负责人",
        "生效版本", "备注说明", "撤销状态", "撤销时间", "撤销后鲜料去向", "办理摘要",
    ]
    REQUIRED_FIELDS = ["采收日期", "采收部位", "鲜重公斤"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "登记采收": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "办理撤销": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录", "办理撤销"]
    RECORD_ACTIONS: list[str] = ["登记撤销回执"]
    ACTION_ALIASES = {
        "撤销采收": "办理撤销",
        "办理撤回": "办理撤销",
        "登记鲜料撤销回执": "登记撤销回执",
        "登记回执": "登记撤销回执",
    }
    ACTION_HOLD = None
    RELATED_MODULES = ("fresh_receipt", "processing", "annual_output")
    CODE_PREFIX = "HARV"
    EXTRA_FIELDS = ["关联地块", "种源编号", "撤销状态", "撤销时间", "关联撤销回执"]

    def _normalize_values(self, values: dict[str, Any]) -> dict[str, Any]:
        alias = {
            "地块": "关联地块",
            "地块编号": "关联地块",
            "种源": "种源编号",
            "种源档案": "种源编号",
            "鲜重": "鲜重公斤",
            "鲜料公斤": "鲜重公斤",
            "采收重量": "鲜重公斤",
        }
        for source, target in alias.items():
            if target not in values or not str(values.get(target) or "").strip():
                if source in values:
                    values[target] = values[source]
                values.pop(source, None)
        return values

    def _validate_entry(self, values: dict[str, Any]) -> list[str]:
        errors = []
        # 校验关联地块存在且为已确认状态
        plot_id = values.get("关联地块")
        if plot_id:
            plot = store.find_by_field("plot", "登记编号", plot_id)
            if plot is None:
                errors.append(f"地块编号 {plot_id} 不存在")
            elif plot.get("status") != "已确认":
                errors.append(f"地块 {plot_id} 状态为 {plot.get('status')}，需先确认地块")
        return errors

    def _validate_action(self, entry: dict[str, Any], action: str) -> str | None:
        if action in ("登记采收", "提交确认"):
            plot_id = entry.get("关联地块")
            if plot_id:
                plot = store.find_by_field("plot", "登记编号", plot_id)
                if plot and plot.get("status") != "已确认":
                    return f"地块 {plot_id} 状态为 {plot.get('status')}，无法{action}"
            return None
        if action in ("办理撤销", "撤回记录"):
            if entry.get("status") == "已撤回" or entry.get("撤销状态"):
                return "该采收批次已经办理撤销，不能重复撤销"
            harvest_id = entry.get("登记编号")
            if not harvest_id:
                return "缺少登记编号，无法办理撤销"
            return None
        return None

    def _validate_action_values(
        self, entry: dict[str, Any], action: str, values: dict[str, Any]
    ) -> str | None:
        if action != "登记撤销回执":
            return None
        harvest_id = entry.get("登记编号")
        if not harvest_id:
            return "缺少登记编号，无法登记撤销回执"
        if not entry.get("撤销状态"):
            return "尚未办理撤销，不能登记鲜料撤销回执"
        return None

    def _after_action(
        self, entry: dict[str, Any], action: str, values: dict[str, Any], previous: str | None
    ) -> str | None:
        from app.services.fresh_receipt import find_receipt

        if action in ("办理撤销", "撤回记录"):
            exists = find_receipt(entry.get("登记编号") or "")
            if exists:
                # 回执已签发时，重复动作只补办理经过，不再新建回执。
                entry["关联撤销回执"] = exists.get("回执编号")
                append_history(entry, action, entry.get("撤销状态") or "", "沿用已签发回执")
                return f"鲜料撤销回执 {exists.get('回执编号')} 已存在"
            return self._withdraw(entry, action, values)
        if action == "登记撤销回执":
            receipt = self._issue_receipt(entry, values)
            entry["关联撤销回执"] = receipt["回执编号"]
            append_history(entry, action, entry.get("撤销状态") or "", receipt["回执编号"])
            return f"鲜料撤销回执 {receipt['回执编号']} 已登记"
        append_history(entry, action, entry.get("status") or "")
        return None

    def _withdraw(self, entry: dict[str, Any], action: str, values: dict[str, Any]) -> str:
        at = first_value(values, "撤销时间", "办理时间") or now_iso()
        harvest_id = entry.get("登记编号")
        used = used_fresh_before(entry, at)
        explicit = to_number(first_value(values, "已用鲜料公斤", "已切制鲜料公斤"))
        if explicit and explicit > 0:
            used = explicit
        mixed_foreign = str(first_value(values, "混入外地鲜料", "是否混入外地鲜料") or "").strip()
        mixed = mixed_foreign in ("是", "有", "混入", "true", "True", "1")

        # 撤销后开始的切制不能留在原批次的有效加工里，挂起等待改登到其他批次。
        held = []
        for row in _processing_rows(harvest_id):
            if time_after(row.get("加工日期") or row.get("加工开始时间"), at):
                row["有效加工"] = False
                row["状态说明"] = "撤销后开始，未写入原批次有效加工"
                held.append(row.get("登记编号"))

        entry["撤销时间"] = at
        entry["撤销办理人"] = first_value(values, "办理人", "负责人") or entry.get("负责人")
        entry["撤销原因"] = first_value(values, "撤销原因", "备注说明") or ""

        if used > 0:
            entry["撤销状态"] = "已撤销（鲜料已加工）"
            entry["撤销后鲜料去向"] = "凭回执补登已切制鲜料"
            receipt_values = {
                "关联采收批次": harvest_id,
                "撤销状态": "鲜料已加工",
                "回执状态": "待核对",
                "已用鲜料公斤": format_number(used),
                "已切制鲜料公斤": format_number(used),
                "受影响成品": "、".join(dict.fromkeys(
                    str(row.get("成品名称") or "") for row in _valid_processing_rows(harvest_id)
                    if not time_after(row.get("加工日期"), at)
                )),
                "受影响箱": "、".join(dict.fromkeys(
                    str(row.get("关联箱号") or "") for row in _valid_processing_rows(harvest_id)
                    if row.get("关联箱号") and not time_after(row.get("加工日期"), at)
                )),
                "关联补报申请": "",
                "负责人": entry["撤销办理人"],
                "生效版本": entry.get("生效版本") or "V1.0",
                "备注说明": "混入外地鲜料，需凭回执补登撤销前已切制鲜料" if mixed else "撤销前已切制鲜料",
            }
            receipt = self._issue_receipt(entry, receipt_values)
            entry["关联撤销回执"] = receipt["回执编号"]
            note = f"鲜料已加工，已签发回执 {receipt['回执编号']}"
        else:
            entry["撤销状态"] = "已撤销（鲜料未加工）"
            entry["撤销后鲜料去向"] = "无需补登"
            receipt = self._issue_receipt(entry, {
                "关联采收批次": harvest_id,
                "撤销状态": "鲜料未加工",
                "回执状态": "无需补登",
                "已用鲜料公斤": "0",
                "已切制鲜料公斤": "0",
                "受影响成品": "",
                "受影响箱": "",
                "关联补报申请": "",
                "负责人": entry["撤销办理人"],
                "生效版本": entry.get("生效版本") or "V1.0",
                "备注说明": "撤销时鲜料未加工",
            })
            entry["关联撤销回执"] = receipt["回执编号"]
            note = f"鲜料未加工，已签发回执 {receipt['回执编号']}"

        if mixed:
            entry["混入外地鲜料"] = "是"
        if held:
            note += f"；撤销后开始的切制 {len(held)} 笔未写入有效加工"
        append_history(entry, action, entry["撤销状态"], note, at)
        return f"{entry['撤销状态']}：{note}"

    def _issue_receipt(self, entry: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
        from app.services.fresh_receipt import find_receipt

        harvest_id = entry.get("登记编号")
        existing = find_receipt(harvest_id)
        if existing:
            return existing
        rows = store.rows("fresh_receipt")
        from app.services.workflow import next_code as generate_code

        code = generate_code("fresh_receipt", "FR", rows)
        receipt = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        for field in RECEIPT_FIELDS:
            receipt[field] = values.get(field)
        receipt["回执编号"] = values.get("回执编号") or code
        receipt["登记编号"] = receipt["回执编号"]
        state = str(values.get("撤销状态") or "")
        receipt["撤销状态"] = state
        receipt["回执状态"] = values.get("回执状态") or ("无需补登" if state == "鲜料未加工" else "待核对")
        receipt["核对状态"] = receipt["回执状态"]
        receipt["status"] = "无需补登" if state == "鲜料未加工" else "待核对"
        receipt["pending"] = state != "鲜料未加工"
        receipt["abnormal"] = False
        receipt["复核状态"] = "待提交" if state == "鲜料已加工" else None
        receipt["办理经过"] = [{
            "时间": entry.get("撤销时间") or now_iso(),
            "动作": "签发回执",
            "状态": receipt["回执状态"],
            "说明": values.get("备注说明") or "",
        }]
        rows.append(receipt)
        return receipt


RECEIPT_FIELDS = [
    "关联采收批次", "撤销状态", "回执状态", "已用鲜料公斤", "已切制鲜料公斤",
    "受影响成品", "受影响箱", "关联补报申请", "负责人", "生效版本", "备注说明",
]
