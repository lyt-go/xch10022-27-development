"""入柜凭据领域服务：保留签收当时有效的环境读数快照，供历史回查。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.custody import (
    RECEIPT_MODULE,
    TRANSFER_MODULE,
    same_key,
    text,
)


class CabinetReceiptService(BaseModuleService):
    MODULE = RECEIPT_MODULE
    ENTITY = "入柜凭据"
    OPERATION_TERM = "复核凭据"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "凭据编号", "转存请求编号", "器物箱号", "柜位编号", "保管人", "签收数量",
        "签收时间", "依据类型", "是否缺测", "入库资格", "温度读数", "湿度读数",
        "环境状态", "读数来源", "环境记录编号", "记录时间", "依据说明", "备注说明",
    ]
    REQUIRED_FIELDS = ["转存请求编号", "器物箱号", "柜位编号"]
    STATUS_ORDER = ["有效", "无效", "已复核", "已作废"]
    ACTION_RULES = {"复核凭据": "已复核", "作废凭据": "已作废"}
    NEGATIVE_ACTIONS = []

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        from app.store import store

        missing = [field for field in self.REQUIRED_FIELDS if not text(values.get(field))]
        if missing:
            return None, missing
        code = text(values.get("转存请求编号"))
        transfer = next(
            (row for row in store.rows(TRANSFER_MODULE) if text(row.get("转存请求编号")) == code),
            None,
        )
        if transfer is None:
            return None, ["转存请求不存在"]
        rows = store.rows(self.MODULE)
        if any(
            text(row.get("转存请求编号")) == code and text(row.get("status")) in ("有效", "已复核")
            for row in rows
        ):
            return None, ["该转存请求已有有效凭据"]
        entry = {
            "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
            "凭据编号": text(values.get("凭据编号")) or f"RC-{len(rows) + 1:04d}",
        }
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = text(values.get("status")) or "有效"
        entry["pending"] = entry["status"] == "无效"
        entry["abnormal"] = entry["status"] == "无效"
        rows.append(entry)
        return entry, []

    def apply_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str, bool]:
        from app.store import store

        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档", False
            if action not in self.ACTION_RULES:
                return None, f"动作「{action}」不属于{self.MODULE}可执行范围", False
            status = text(entry.get("status"))
            if action == "复核凭据":
                if status != "有效":
                    return None, f"凭据当前为{status or '未知'}，只有有效凭据可以复核", False
                entry["status"] = "已复核"
                entry["pending"] = False
                entry["abnormal"] = False
                return entry, "入柜凭据已复核", True
            if action == "作废凭据":
                if status == "已作废":
                    return None, "凭据已作废", False
                entry["status"] = "已作废"
                entry["pending"] = False
                entry["abnormal"] = True
                return entry, "入柜凭据已作废，历史读数快照保留可回查", True
            return None, "未知凭据动作", False


__all__ = ["CabinetReceiptService"]


def lookup_receipt_by_request(code: Any) -> dict[str, Any] | None:
    from app.store import store

    return next(
        (
            row for row in store.rows(RECEIPT_MODULE)
            if same_key(row.get("转存请求编号")) == same_key(code)
        ),
        None,
    )
