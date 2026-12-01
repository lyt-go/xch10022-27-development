"""柜位领域服务：计量临时占用和已入库，两类占位各自记账、不重复扣减。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.custody import (
    SLOT_MODULE,
    apply_slot_state,
    now_text,
    same_key,
    text,
    to_int,
)


class CabinetSlotService(BaseModuleService):
    MODULE = "cabinet_slot"
    ENTITY = "柜位"
    OPERATION_TERM = "登记柜位"
    ACTION_HOLD = None
    LIST_FIELDS = ["柜位编号", "保存空间", "柜位类型", "总容量", "临时占用", "已入库", "保管人", "备注说明"]
    REQUIRED_FIELDS = ["柜位编号", "保存空间"]
    STATUS_ORDER = ["空闲", "已预留", "已入库", "已停用"]
    ACTION_RULES = {"预留柜位": "已预留", "确认入库": "已入库", "释放柜位": "空闲", "停用柜位": "已停用"}
    NEGATIVE_ACTIONS = []

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        from app.store import store

        missing = [field for field in self.REQUIRED_FIELDS if not text(values.get(field))]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        if any(same_key(row.get("柜位编号")) == same_key(values.get("柜位编号")) for row in rows):
            return None, ["柜位编号重复"]
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["柜位类型"] = text(values.get("柜位类型")) or "正常柜"
        entry["总容量"] = to_int(values.get("总容量"), 1)
        entry["临时占用"] = max(to_int(values.get("临时占用")), 0)
        entry["已入库"] = max(to_int(values.get("已入库")), 0)
        apply_slot_state(entry)
        return entry, []

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = super().get_entry(entry_id)
        if entry is not None:
            apply_slot_state(entry)
        return entry

    def list_entries(self, *args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        items, total = super().list_entries(*args, **kwargs)
        for entry in items:
            apply_slot_state(entry)
        return items, total

    def apply_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str, bool]:
        from app.store import store

        values = values or {}
        with store.edit_many(self.MODULE, "storage_transfer", "cabinet_receipt"):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档", False
            if action not in self.ACTION_RULES:
                return None, f"动作「{action}」不属于{self.MODULE}可执行范围", False

            if action == "预留柜位":
                if entry.get("停用"):
                    return None, "柜位已停用，不能预留", False
                if text(entry.get("status")) == "已入库":
                    return None, "柜位已入库，不能再单独预留", False
                amount = max(to_int(values.get("数量"), 1), 1)
                if entry["总容量"] - to_int(entry.get("临时占用")) - to_int(entry.get("已入库")) < amount:
                    return None, "柜位可用容量不足，不能重复占用", False
                entry["临时占用"] = to_int(entry.get("临时占用")) + amount
                apply_slot_state(entry)
                self._sync_transfer_reservation(entry, amount, text(values.get("转存请求编号")))
                return entry, f"柜位已预留 {amount} 个容量", True

            if action == "确认入库":
                if entry.get("停用"):
                    return None, "柜位已停用，不能确认入库", False
                amount = max(to_int(values.get("数量"), 0), 0)
                if amount == 0:
                    return None, "确认入库必须给出数量，不能凭空扣减", False
                if to_int(entry.get("临时占用")) < amount:
                    return None, "柜位没有对应的临时占用，已入库不能凭空重复扣减", False
                entry["临时占用"] = to_int(entry.get("临时占用")) - amount
                entry["已入库"] = to_int(entry.get("已入库")) + amount
                apply_slot_state(entry)
                return entry, f"柜位已入库 {amount} 个容量，临时占用同步冲销", True

            if action == "释放柜位":
                entry["临时占用"] = 0
                if to_int(entry.get("已入库")) <= 0:
                    entry["status"] = "空闲"
                apply_slot_state(entry)
                return entry, "柜位临时占用已释放，已入库数量保持不变", True

            if action == "停用柜位":
                entry["停用"] = True
                apply_slot_state(entry)
                return entry, "柜位已停用", True

            return None, "未知柜位动作", False

    @staticmethod
    def _sync_transfer_reservation(
        slot: dict[str, Any], amount: int, request_code: str
    ) -> None:
        """柜位预留成功后，把对应请求标为已预留并记下占用量，便于释放时对账。"""
        from app.store import store

        code = same_key(slot.get("柜位编号"))
        for row in store.rows("storage_transfer"):
            if same_key(row.get("目标柜位")) != code:
                continue
            if text(row.get("status")) != "待移交":
                continue
            if request_code and text(row.get("转存请求编号")) != text(request_code):
                continue
            row["status"] = "已预留"
            row["预留数量"] = amount
            row["预留时间"] = text(row.get("预留时间")) or now_text()


__all__ = ["CabinetSlotService", "SLOT_MODULE"]
