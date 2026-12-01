"""转存交接的共享判定：环境证据分级、器物箱解析和柜位计量都在这里。"""
from __future__ import annotations

from datetime import datetime
import re
from typing import Any

from app.store import store

ENV_MODULE = "conservation_env"
ARTIFACT_MODULE = "artifact_register"
SLOT_MODULE = "cabinet_slot"
TRANSFER_MODULE = "storage_transfer"
RECEIPT_MODULE = "cabinet_receipt"

EVIDENCE_STABLE = "实际稳定"
EVIDENCE_OUTAGE = "停电空档"
EVIDENCE_MANUAL = "人工复核"

QUALIFICATION_NORMAL = "正常柜"
QUALIFICATION_ISOLATION = "隔离转存"

NORMAL_CABINET_TYPES = ("正常柜", "备用柜")
ISOLATION_CABINET_TYPES = ("隔离柜",)

def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def to_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def parse_number(value: Any) -> float | None:
    """读数必须是真实数值；占位文字或空值不算实测，不能据此推定稳定。"""
    raw = text(value)
    if not raw:
        return None
    if not re.fullmatch(r"[+-]?[0-9]+(\.[0-9]+)?\s*(℃|°C|C|c|%|RH|rh)?", raw):
        return None
    try:
        return float(re.match(r"[+-]?[0-9]+(\.[0-9]+)?", raw).group(0))
    except (AttributeError, ValueError):
        return None


def same_key(value: Any) -> str:
    """空间名、柜位号、箱号按去掉空白后的大小写无关值比对。"""
    return re.sub(r"\s+", "", text(value)).casefold()


def has_reading(record: dict[str, Any]) -> bool:
    return parse_number(record.get("温度读数")) is not None and parse_number(
        record.get("湿度读数")
    ) is not None


def parse_refs(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [text(item) for item in value if text(item)]
    return [part for part in re.split(r"[、,，;；/\s|]+", text(value)) if part]


def artifact_key(row: dict[str, Any]) -> str:
    return text(row.get("遗物编号")) or f"id:{row.get('id')}"


def find_slot(code: Any) -> dict[str, Any] | None:
    expected = same_key(code)
    return next(
        (row for row in store.rows(SLOT_MODULE) if same_key(row.get("柜位编号")) == expected),
        None,
    )


def slot_numbers(slot: dict[str, Any]) -> tuple[int, int, int]:
    total = max(to_int(slot.get("总容量"), 1), 1)
    reserved = max(to_int(slot.get("临时占用"), 0), 0)
    stored = max(to_int(slot.get("已入库"), 0), 0)
    return total, reserved, stored


def slot_available(slot: dict[str, Any]) -> int:
    total, reserved, stored = slot_numbers(slot)
    return max(total - reserved - stored, 0)


def apply_slot_state(slot: dict[str, Any]) -> None:
    """柜位计数只有一个口径：总量 = 临时占用 + 已入库 + 可用。"""
    total, reserved, stored = slot_numbers(slot)
    slot["总容量"] = total
    slot["临时占用"] = reserved
    slot["已入库"] = stored
    slot["可用容量"] = max(total - reserved - stored, 0)
    if text(slot.get("柜位类型")) == "":
        slot["柜位类型"] = "正常柜"
    if slot.get("停用"):
        slot["status"] = "已停用"
    elif reserved > 0:
        slot["status"] = "已预留"
    elif stored > 0:
        slot["status"] = "已入库"
    else:
        slot["status"] = "空闲"


def env_records_for(space: Any) -> list[dict[str, Any]]:
    expected = same_key(space)
    rows = [
        row for row in store.rows(ENV_MODULE)
        if expected and same_key(row.get("保存空间")) == expected
    ]
    return sorted(
        rows,
        key=lambda row: (text(row.get("记录时间")), to_int(row.get("id"))),
    )


def env_evidence(space: Any) -> dict[str, Any]:
    """取来源保存空间当时最新的一条环境记录，并判断凭据能证明什么。

    - 停电空档：记录缺测或温湿度不是可解析的实测值，不能记成正常/稳定。
    - 人工复核：人工补测形成的读数，单独标记，不与自动稳定混同。
    - 实际稳定：有可解析温湿度，且状态为正常。
    """
    records = env_records_for(space)
    if not records:
        return {
            "type": EVIDENCE_OUTAGE,
            "valid": False,
            "missing": True,
            "reason": "来源保存空间没有环境记录，缺测不能推定稳定",
            "record": None,
            "temperature": "",
            "humidity": "",
            "recorded_at": "",
        }

    record = records[-1]
    status = text(record.get("status"))
    source = text(record.get("读数来源"))
    missing = status == "缺测" or not has_reading(record)

    snapshot = {
        "record": record,
        "temperature": text(record.get("温度读数")),
        "humidity": text(record.get("湿度读数")),
        "recorded_at": text(record.get("记录时间")) or text(record.get("记录日期")),
    }

    if missing:
        return {
            **snapshot,
            "type": EVIDENCE_OUTAGE,
            "valid": False,
            "missing": True,
            "reason": "环境记录缺测（停电空档），不能记成正常或推定稳定",
        }
    if source in ("人工补测", "人工复核") or status == "人工复核":
        return {
            **snapshot,
            "type": EVIDENCE_MANUAL,
            "valid": True,
            "missing": False,
            "reason": "人工测温复核，读数与自动记录分开留痕",
        }
    if status == "正常":
        return {
            **snapshot,
            "type": EVIDENCE_STABLE,
            "valid": True,
            "missing": False,
            "reason": "自动读数连续且未缺测，按实测稳定签收",
        }
    return {
        **snapshot,
        "type": "非稳定",
        "valid": False,
        "missing": False,
        "reason": f"环境状态为{status or '未知'}，不是实测稳定，不能按正常柜签收",
    }


def cabinet_qualification(slot: dict[str, Any], evidence: dict[str, Any]) -> str:
    """正常柜只认实测稳定；隔离柜承接停电空档或人工复核，但如实留痕。

    - 实际稳定：自动读数连续无缺测，可进正常柜。
    - 人工复核：人工补测，与自动稳定区分，只能按隔离转存接收。
    - 停电空档：记录缺测，不能记成正常或推定稳定，只能按隔离转存接收。
    连环境记录都没有时，没有当时的依据可回查，任何柜位都不能签收。
    """
    record = evidence.get("record")
    if record is None:
        return ""
    cabinet_type = text(slot.get("柜位类型"))
    if cabinet_type in NORMAL_CABINET_TYPES:
        return QUALIFICATION_NORMAL if evidence.get("type") == EVIDENCE_STABLE else ""
    if cabinet_type in ISOLATION_CABINET_TYPES:
        return QUALIFICATION_ISOLATION
    return ""


def receipt_snapshot_fields(
    *,
    evidence: dict[str, Any],
    slot: dict[str, Any],
    qualification: str,
) -> dict[str, Any]:
    record = evidence.get("record") or {}
    return {
        "依据类型": evidence.get("type", EVIDENCE_OUTAGE),
        "是否缺测": "是" if evidence.get("missing") else "否",
        "依据说明": evidence.get("reason", ""),
        "环境记录编号": record.get("id", ""),
        "环境状态": text(record.get("status")),
        "读数来源": text(record.get("读数来源")),
        "供电状态": text(record.get("供电状态")),
        "温度读数": evidence.get("temperature", ""),
        "湿度读数": evidence.get("humidity", ""),
        "记录时间": evidence.get("recorded_at", ""),
        "柜位类型": text(slot.get("柜位类型")),
        "入库资格": qualification,
    }


def box_artifacts(box: Any) -> list[dict[str, Any]]:
    expected = same_key(box)
    if not expected:
        return []
    return [
        row for row in store.rows(ARTIFACT_MODULE)
        if same_key(row.get("器物箱号")) == expected
    ]
