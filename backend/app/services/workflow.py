"""鲜料撤销流转的共享工具：时间解析、办理经过、箱号拆分与数值换算。

采收撤销后会签发「鲜料撤销回执」，产地加工凭回执补登撤销前已经切制的鲜料，
补报申请再从「待证」走到「可确认」。这些规则横跨采收、加工、回执与补报四个
模块，具体字段校验仍留在各自的领域服务里。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

# 箱号可能用中英文逗号、顿号或分号分隔。
_BOX_SEPARATORS = ("、", "，", ",", ";", "；", " ")


def now_iso() -> str:
    """当前办理时间，精确到秒，便于按时间先后比较撤销与切制。"""
    return datetime.now().isoformat(timespec="seconds")


def parse_time(value: Any) -> datetime | None:
    """把业务日期/时间解析成 datetime，兼容日期、空格分隔和 ISO 格式。"""
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("T", " ").replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def time_after(left: Any, right: Any) -> bool:
    """判断 left 是否晚于 right；无法解析时退回字符串比较，空值视为不晚于。"""
    left_time, right_time = parse_time(left), parse_time(right)
    if left_time and right_time:
        return left_time > right_time
    left_text, right_text = str(left or "").strip(), str(right or "").strip()
    if not left_text or not right_text:
        return False
    return left_text > right_text


def to_number(value: Any) -> float | None:
    """把公斤等数值字段转成数字；空值或无法解析时返回 None。"""
    text = str(value or "").strip().replace("公斤", "").replace("kg", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def format_number(value: float) -> str:
    """整数公斤去掉多余小数位，其余保留两位。"""
    return str(int(value)) if float(value).is_integer() else f"{value:.2f}"


def first_value(values: dict[str, Any], *keys: str) -> Any:
    """按候选字段名取第一个非空值，兼容不同登记习惯。"""
    for key in keys:
        value = values.get(key)
        if value is not None and str(value).strip():
            return value
    return None


def is_withdrawn(status: Any) -> bool:
    """判断采收是否已经进入撤销/撤回状态。"""
    return str(status or "") in {
        "已撤回", "已撤销",
        "已撤销（鲜料未加工）", "已撤销（鲜料已加工）",
    }


def receipt_status_of(receipt: dict[str, Any]) -> str:
    """回执的「核对状态」优先，其次看主状态。"""
    return str(receipt.get("核对状态") or receipt.get("status") or "")


def receipt_verified(receipt: dict[str, Any]) -> bool:
    return receipt_status_of(receipt) in {"已核对", "无需补登"}


def next_code(module: str, prefix: str, rows: list[dict[str, Any]] | None = None) -> str:
    """生成稳定的业务编号：前缀 + 序号，并避开已被占用的编号。"""
    from app.store import store

    items = rows if rows is not None else store.rows(module)
    used = {str(row.get("登记编号") or "") for row in items}
    index = len(items) + 1
    while f"{prefix}-{index}" in used:
        index += 1
    return f"{prefix}-{index}"



def split_boxes(value: Any) -> list[str]:
    """拆分箱号列表并去重，保持登记时的先后顺序。"""
    text = str(value or "").strip()
    if not text:
        return []
    for separator in _BOX_SEPARATORS[1:]:
        text = text.replace(separator, _BOX_SEPARATORS[0])
    boxes = [item.strip() for item in text.split(_BOX_SEPARATORS[0])]
    return list(dict.fromkeys(item for item in boxes if item))


def join_boxes(boxes: list[str]) -> str:
    return "、".join(boxes)


def append_history(entry: dict[str, Any], action: str, status: str,
                   note: str = "", at: str | None = None) -> None:
    """在「办理经过」里追加一条记录，保留从待证到可确认的全过程。"""
    history = entry.get("办理经过")
    if not isinstance(history, list):
        history = []
        entry["办理经过"] = history
    history.append({
        "时间": at or now_iso(),
        "动作": action,
        "状态": status,
        "说明": note,
    })
    entry["办理摘要"] = "；".join(
        f"{item.get('动作')}→{item.get('状态')}" for item in history
    )
