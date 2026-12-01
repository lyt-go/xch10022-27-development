"""保存环境领域服务：管理读数记录，区分自动稳定、停电缺测和人工复核。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.custody import (
    EVIDENCE_MANUAL,
    EVIDENCE_OUTAGE,
    EVIDENCE_STABLE,
    has_reading,
    same_key,
    text,
)


class ConservationEnvService(BaseModuleService):
    MODULE = "conservation_env"
    ENTITY = "环境记录"
    OPERATION_TERM = "记录数据"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "保存空间", "温度读数", "湿度读数", "光照强度", "空气质量",
        "供电状态", "读数来源", "记录人", "记录日期", "记录时间", "备注说明",
    ]
    REQUIRED_FIELDS = ["保存空间", "温度读数", "湿度读数"]
    STATUS_ORDER = ["正常", "已超标", "已调整", "持续异常", "人工复核", "缺测"]
    ACTION_RULES = {
        "记录数据": "正常",
        "标记超标": "已超标",
        "调整环境": "已调整",
        "人工测温": "人工复核",
        "登记缺测": "缺测",
    }
    NEGATIVE_ACTIONS = []

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """缺测也是事实，允许建单留痕；但不能填假读数冒充稳定。"""
        from app.store import store

        rows = store.rows(self.MODULE)
        explicit = text(values.get("status"))
        outage = explicit == "缺测" or text(values.get("供电状态")) in ("已停电", "停电")

        if outage:
            values.setdefault("温度读数", "")
            values.setdefault("湿度读数", "")
        if not text(values.get("读数来源")):
            values["读数来源"] = "人工补测" if text(values.get("供电状态")) == "已复电" else "自动采集"

        if not outage:
            missing = [field for field in self.REQUIRED_FIELDS if not text(values.get(field))]
            if missing:
                return None, missing

        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = "缺测" if outage else (explicit or self.STATUS_ORDER[0])
        if not outage and text(entry.get("读数来源")) in ("人工补测", "人工复核"):
            entry["status"] = "人工复核"
        entry["pending"] = True
        entry["abnormal"] = entry["status"] in ("缺测", "已超标", "持续异常")
        rows.append(entry)
        self._attach_evidence(entry)
        return entry, []

    def apply_create(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, str, bool]:
        from app.store import store

        with store.edit_many(self.MODULE, "storage_transfer"):
            entry, missing = self._create_entry(values)
            if missing:
                return None, f"缺少必填字段：{'、'.join(missing)}", False
            if entry["status"] == "缺测":
                return entry, "环境记录已登记为缺测，不作为正常或推定稳定的依据", True
            if entry["status"] == "人工复核":
                return entry, "人工测温已登记为复核读数", True
            return entry, "环境记录已登记", True

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        from app.store import store

        entry = store.find(self.MODULE, entry_id)
        if entry is not None:
            entry["记录证据"] = self._evidence_label(entry)
        return entry

    def list_entries(self, *args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        items, total = super().list_entries(*args, **kwargs)
        for entry in items:
            entry["记录证据"] = self._evidence_label(entry)
        return items, total

    @staticmethod
    def _evidence_label(record: dict[str, Any]) -> str:
        from app.services.custody import env_evidence

        evidence = env_evidence(record.get("保存空间"))
        if (evidence.get("record") or {}).get("id") != record.get("id"):
            status = text(record.get("status"))
            if status == "缺测" or not has_reading(record):
                return EVIDENCE_OUTAGE
            if text(record.get("读数来源")) in ("人工补测", "人工复核"):
                return EVIDENCE_MANUAL
            return EVIDENCE_STABLE
        return evidence.get("type", EVIDENCE_OUTAGE)

    def apply_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str, bool]:
        from app.store import store

        values = values or {}
        with store.edit_many(self.MODULE, "storage_transfer", "cabinet_receipt"):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档", False
            target = self.ACTION_RULES.get(action)
            if target is None:
                return None, f"动作「{action}」不属于{self.MODULE}可执行范围", False

            if action == "人工测温":
                return self._manual_temperature(entry, values)

            if action == "登记缺测":
                self._clear_readings(entry)
                entry["status"] = "缺测"
                entry["供电状态"] = "已停电"
                entry["pending"] = True
                entry["abnormal"] = True
                self._attach_evidence(entry)
                return entry, "环境记录已登记为缺测，不推定稳定", True

            if target == "正常" and (text(entry.get("status")) == "缺测" or not has_reading(entry)):
                return None, "缺测记录不能直接记为正常，请先人工测温取得复核读数", False

            if text(entry.get("读数来源")) in ("人工补测", "人工复核") and target == "正常":
                target = "人工复核"

            entry["status"] = target
            entry["pending"] = target not in ("正常", "人工复核")
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS
            if target == "人工复核":
                entry["读数来源"] = text(entry.get("读数来源")) or "人工补测"
            self._attach_evidence(entry)
            return entry, f"{self.ENTITY}已{action}", True

    def _manual_temperature(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str, bool]:
        """人工测温新建一条复核记录，不改写原来的停电缺测空档；同一读数不重复建。"""
        from app.store import store

        record = {field: entry.get(field) for field in self.LIST_FIELDS}
        record.update({field: values.get(field) for field in self.LIST_FIELDS if text(values.get(field))})
        record["status"] = "人工复核"
        record["读数来源"] = "人工补测"
        if text(record.get("供电状态")) in ("", "已停电", "停电"):
            record["供电状态"] = "已复电"
        record["pending"] = False
        record["abnormal"] = False
        if not has_reading(record):
            return None, "人工测温缺少有效温湿度读数，不能形成复核凭据", False

        space = same_key(record.get("保存空间"))
        same = next(
            (
                row for row in store.rows(self.MODULE)
                if row.get("id") != entry.get("id")
                and same_key(row.get("保存空间")) == space
                and text(row.get("status")) == "人工复核"
                and text(row.get("温度读数")) == text(record.get("温度读数"))
                and text(row.get("湿度读数")) == text(record.get("湿度读数"))
                and text(row.get("记录人")) == text(record.get("记录人"))
            ),
            None,
        )
        if same is not None:
            self._attach_evidence(same)
            return same, "该人工读数已登记为复核记录，本次不重复建单", True

        record["id"] = max(
            (int(row.get("id", 0)) for row in store.rows(self.MODULE)), default=0
        ) + 1
        store.rows(self.MODULE).append(record)
        self._attach_evidence(record)
        return record, "人工测温已登记为复核读数", True

    @staticmethod
    def _clear_readings(entry: dict[str, Any]) -> None:
        entry["温度读数"] = ""
        entry["湿度读数"] = ""

    @staticmethod
    def _attach_evidence(record: dict[str, Any]) -> None:
        """把最新环境记录挂到来源空间仍可调整的转存请求上，只更新指向，不删历史。"""
        from app.store import store

        space = same_key(record.get("保存空间"))
        label = ConservationEnvService._evidence_label(record)
        for row in store.rows("storage_transfer"):
            if same_key(row.get("来源空间")) != space:
                continue
            if text(row.get("status")) in ("已签收", "已入库", "已退回", "已失效"):
                continue
            row["来源环境记录"] = str(record.get("id", ""))
            row["来源环境时间"] = text(record.get("记录时间")) or text(record.get("记录日期"))
            row["来源环境状态"] = text(record.get("status"))
            row["依据类型"] = label
