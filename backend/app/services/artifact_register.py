"""遗物登记领域服务：入库必须凭有效转存请求和真实入库资格。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.custody import (
    ARTIFACT_MODULE,
    QUALIFICATION_ISOLATION,
    QUALIFICATION_NORMAL,
    RECEIPT_MODULE,
    SLOT_MODULE,
    TRANSFER_MODULE,
    artifact_key,
    box_artifacts,
    same_key,
    text,
)


class ArtifactRegisterService(BaseModuleService):
    MODULE = "artifact_register"
    ENTITY = "遗物档案"
    OPERATION_TERM = "确认遗物"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "遗物编号", "出土地点", "出土层位", "遗物类型", "器物名称",
        "完整程度", "器物箱号", "保管人", "转存请求编号", "登记人", "备注说明",
    ]
    REQUIRED_FIELDS = ["遗物编号", "出土地点", "出土层位"]
    STATUS_ORDER = ["待登记", "已登记", "已清洗", "已入库"]
    ACTION_RULES = {"确认遗物": "已登记", "清洗登记": "已清洗", "入库归档": "已入库"}
    NEGATIVE_ACTIONS = []

    def apply_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str, bool]:
        from app.store import store

        values = values or {}
        with store.edit_many(ARTIFACT_MODULE, TRANSFER_MODULE, RECEIPT_MODULE, SLOT_MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档", False
            if action not in self.ACTION_RULES:
                return None, f"动作「{action}」不属于{self.MODULE}可执行范围", False
            if action == "入库归档":
                return self._archive(entry, values)
            return self._plain_action(entry, action)

    def _plain_action(
        self, entry: dict[str, Any], action: str
    ) -> tuple[dict[str, Any], str, bool]:
        if text(entry.get("status")) == "已入库":
            return None, "遗物已入库，不能再回退到其他状态", False
        target = self.ACTION_RULES[action]
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}", True

    def _repeat_archive(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str, bool]:
        """同箱件在整箱入库后逐件确认时，只做幂等核对，不再动柜位计数。"""
        ref = text(values.get("转存请求编号")) or text(entry.get("转存请求编号"))
        if ref and text(entry.get("转存请求编号")) not in ("", ref):
            return None, "该遗物已按其他转存请求入库，不能重复签收", False
        return entry, "该遗物已随同箱件入库，本次不重复扣减柜位", True

    def _archive(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str, bool]:
        """入库前必须核对转存请求、柜位资格和整箱保管人，全部真实才签收。"""
        from app.store import store

        if text(entry.get("status")) == "已入库":
            return self._repeat_archive(entry, values)

        box = text(entry.get("器物箱号"))
        ref = text(values.get("转存请求编号")) or text(entry.get("转存请求编号"))
        transfers = store.rows(TRANSFER_MODULE)
        transfer = next(
            (row for row in transfers if ref and text(row.get("转存请求编号")) == ref),
            None,
        )
        if transfer is None:
            transfer = self._match_transfer(entry, transfers)
        if transfer is None:
            return None, "未关联转存请求，遗物不能确认入库", False

        plan = text(transfer.get("status"))
        if plan == "已入库":
            return None, "该转存请求已整箱入库，遗物不能重复计入柜位", False
        if plan != "已签收":
            return None, (
                f"转存请求当前为{plan or '未知'}，须先整箱签收入柜才能确认遗物入库；"
                "未签收的转存请求仍可继续移交"
            ), False

        qualification = text(transfer.get("入库资格"))
        slot_type = text(transfer.get("柜位类型"))
        if qualification not in (QUALIFICATION_NORMAL, QUALIFICATION_ISOLATION):
            return None, "转存请求没有正常柜或隔离转存的真实资格，不能入库", False
        if qualification == QUALIFICATION_ISOLATION and slot_type != "隔离柜":
            return None, "隔离转存资格只能用于隔离柜，当前柜位类型不匹配", False
        if qualification == QUALIFICATION_NORMAL and slot_type not in ("正常柜", "备用柜"):
            return None, "正常柜资格与当前柜位类型不匹配", False

        receipt = self._matching_receipt(transfer)
        if receipt is None or text(receipt.get("status")) not in ("有效", "已复核"):
            return None, "缺少有效入柜凭据，遗物不能确认入库", False
        if text(receipt.get("凭据编号")) != text(transfer.get("凭据编号")):
            return None, "入柜凭据与转存请求登记的凭据不一致，不能确认入库", False
        if text(receipt.get("器物箱号")) != text(transfer.get("器物箱号")):
            return None, "入柜凭据与转存请求的器物箱不一致", False

        members = box_artifacts(box) if box else [entry]
        if not members:
            return None, "器物箱内没有同箱件，无法按整箱签收", False
        if same_key(box) != same_key(transfer.get("器物箱号")):
            return None, "遗物箱号与转存请求箱号不一致，不能按整箱签收", False
        if entry not in members:
            return None, "该遗物不属于转存请求的器物箱，不能整箱签收", False

        custodians = {text(row.get("保管人")) for row in members}
        if len(custodians) != 1 or "" in custodians:
            return None, "同箱件保管人不一致或缺登记，不能整箱签收", False
        custodian = custodians.pop()
        if custodian != text(transfer.get("保管人")):
            return None, "同箱件保管人与转存请求保管人不一致，不能整箱签收", False
        if custodian != text(receipt.get("保管人")):
            return None, "签收保管人与同箱件保管人不一致，不能由他人代收", False

        reserved = self._reserved_members(transfer)
        if reserved and reserved != {artifact_key(member) for member in members}:
            return None, "转存请求登记的箱件与实物不同，不能按整箱签收", False

        for member in members:
            if text(member.get("status")) == "已入库":
                return None, "同箱件已部分入库，箱件被拆开，不能按整箱签收", False
            if same_key(member.get("器物箱号")) != same_key(box):
                return None, "同箱件箱号不一致，不能按整箱签收", False

        entry["status"] = "已入库"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["转存请求编号"] = text(transfer.get("转存请求编号"))
        entry["入柜凭据编号"] = text(receipt.get("凭据编号"))

        # 同一转存请求的同箱件一起签收，否则箱子会被拆开。
        for member in members:
            member["status"] = "已入库"
            member["pending"] = False
            member["abnormal"] = False
            member["转存请求编号"] = text(transfer.get("转存请求编号"))
            member["入柜凭据编号"] = text(receipt.get("凭据编号"))
            member["保管人"] = custodian

        # 转存请求收口为已入库；柜位已入库计数在签收时计入，这里不再扣减。
        transfer["status"] = "已入库"
        transfer["pending"] = False
        receipt["status"] = "已复核"
        receipt["pending"] = False
        receipt["备注说明"] = text(receipt.get("备注说明")) or "已被遗物入库引用"
        return entry, "遗物已凭转存请求和入柜凭据确认入库", True

    @staticmethod
    def _match_transfer(entry: dict[str, Any], transfers: list[dict[str, Any]]) -> dict[str, Any] | None:
        key = text(entry.get("遗物编号"))
        box = text(entry.get("器物箱号"))
        for row in transfers:
            refs = row.get("关联箱件")
            if isinstance(refs, list):
                refs = "、".join(str(item) for item in refs)
            parts = [part for part in str(refs or "").replace("，", "、").replace(",", "、").split("、") if part.strip()]
            if key and key in [part.strip() for part in parts]:
                return row
            if box and same_key(row.get("器物箱号")) == same_key(box):
                return row
        return None

    @staticmethod
    def _reserved_members(transfer: dict[str, Any]) -> set[str]:
        refs = transfer.get("关联箱件")
        if isinstance(refs, (list, tuple)):
            return {text(item) for item in refs if text(item)}
        return {
            part.strip()
            for part in str(refs or "").replace("，", "、").replace(",", "、").split("、")
            if part.strip()
        }

    @staticmethod
    def _matching_receipt(transfer: dict[str, Any]) -> dict[str, Any] | None:
        from app.store import store

        code = text(transfer.get("转存请求编号"))
        expected = text(transfer.get("凭据编号"))
        rows = [
            row for row in store.rows(RECEIPT_MODULE)
            if same_key(row.get("转存请求编号")) == same_key(code)
            and text(row.get("status")) in ("有效", "已复核")
        ]
        if expected:
            return next(
                (row for row in rows if text(row.get("凭据编号")) == expected), None)
        return rows[-1] if rows else None
