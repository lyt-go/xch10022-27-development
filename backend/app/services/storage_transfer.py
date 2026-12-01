"""转存交接领域服务：申请备用柜、校验实测依据、整箱签收并留下可回查的入柜凭据。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.custody import (
    ARTIFACT_MODULE,
    EVIDENCE_OUTAGE,
    QUALIFICATION_ISOLATION,
    QUALIFICATION_NORMAL,
    RECEIPT_MODULE,
    SLOT_MODULE,
    TRANSFER_MODULE,
    apply_slot_state,
    artifact_key,
    box_artifacts,
    cabinet_qualification,
    env_evidence,
    find_slot,
    now_text,
    parse_refs,
    receipt_snapshot_fields,
    same_key,
    slot_available,
    text,
    to_int,
)


class StorageTransferService(BaseModuleService):
    MODULE = TRANSFER_MODULE
    ENTITY = "转存请求"
    OPERATION_TERM = "申请转存"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "来源空间", "器物箱号", "关联箱件", "目标柜位", "柜位类型", "保管人",
        "入库资格", "依据类型", "凭据编号", "来源环境记录", "来源环境时间",
        "来源环境状态", "签收时间", "最近签收结果", "备注说明",
    ]
    REQUIRED_FIELDS = ["来源空间", "器物箱号", "目标柜位", "保管人"]
    STATUS_ORDER = ["待移交", "已预留", "已签收", "已入库", "已退回", "已失效"]
    ACTION_RULES = {
        "签收入柜": "已签收",
        "改派柜位": "待移交",
        "退回转存": "已退回",
        "标记失效": "已失效",
        "重新移交": "待移交",
    }
    NEGATIVE_ACTIONS = []

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        from app.store import store

        rows = store.rows(self.MODULE)
        missing = [field for field in self.REQUIRED_FIELDS if not text(values.get(field))]
        if missing:
            return None, missing

        box = text(values.get("器物箱号"))
        members = box_artifacts(box)
        if not members:
            return None, ["器物箱号在遗物登记中无同箱件"]
        if any(text(member.get("status")) == "已入库" for member in members):
            return None, ["该器物箱已整箱入库，不能再申请转存"]
        custodians = {text(member.get("保管人")) for member in members}
        if len(custodians) != 1 or "" in custodians:
            return None, ["同箱件保管人不一致，须先统一保管人"]
        custodian = custodians.pop()
        if custodian != text(values.get("保管人")):
            return None, ["保管人必须与同箱件登记一致"]

        slot = find_slot(values.get("目标柜位"))
        if slot is None:
            return None, ["目标柜位不存在"]
        if slot.get("停用"):
            return None, ["目标柜位已停用"]

        existing = next(
            (
                row for row in rows
                if same_key(row.get("器物箱号")) == same_key(box)
                and text(row.get("status")) in ("待移交", "已预留", "已签收", "已入库")
            ),
            None,
        )
        if existing is not None:
            return None, ["该器物箱已有未完成或已入库的转存请求"]

        refs = parse_refs(values.get("关联箱件"))
        if refs and refs != [artifact_key(member) for member in members]:
            return None, ["关联箱件必须整箱登记，不能拆箱申请"]

        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["转存请求编号"] = text(values.get("转存请求编号")) or f"TR-{entry['id']:04d}"
        entry["关联箱件"] = "、".join(artifact_key(member) for member in members)
        entry["保管人"] = custodian
        entry["柜位类型"] = text(slot.get("柜位类型"))
        entry["status"] = "待移交"
        entry["pending"] = True
        entry["abnormal"] = False

        evidence = env_evidence(entry.get("来源空间"))
        record = evidence.get("record") or {}
        entry["来源环境记录"] = str(record.get("id", ""))
        entry["来源环境时间"] = evidence.get("recorded_at", "")
        entry["来源环境状态"] = text(record.get("status"))
        entry["依据类型"] = evidence.get("type", EVIDENCE_OUTAGE)
        entry["入库资格"] = ""
        entry["凭据编号"] = ""
        entry["最近签收结果"] = "未签收"
        rows.append(entry)
        return entry, []

    def apply_create(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, str, bool]:
        from app.store import store

        with store.edit_many(self.MODULE):
            entry, missing = self._create_entry(values)
            if missing:
                return None, f"无法申请转存：{'；'.join(missing)}", False
            if entry["依据类型"] == EVIDENCE_OUTAGE:
                return entry, "转存请求已登记；来源空间当前缺测，须有实测依据后才能签收入柜", True
            return entry, "转存请求已登记，等待整箱签收", True

    def apply_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str, bool]:
        from app.store import store

        values = values or {}
        if action == "签收入柜":
            with store.edit_many(self.MODULE, ARTIFACT_MODULE, SLOT_MODULE, RECEIPT_MODULE):
                return self._sign(entry_id)

        with store.edit_many(self.MODULE, ARTIFACT_MODULE, SLOT_MODULE, RECEIPT_MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档", False
            if action not in self.ACTION_RULES:
                return None, f"动作「{action}」不属于{self.MODULE}可执行范围", False

            status = text(entry.get("status"))
            if action == "退回转存":
                if status in ("已入库", "已签收"):
                    return None, "已签收或已入库的转存请求不能退回", False
                self._release_slot(entry)
                entry["status"] = "已退回"
                entry["pending"] = False
                entry["最近签收结果"] = "已退回"
                return entry, "转存请求已退回，柜位临时占用已释放", True

            if action == "标记失效":
                if status == "已入库":
                    return None, "已入库的转存请求不能标记失效", False
                self._release_slot(entry)
                entry["status"] = "已失效"
                entry["pending"] = False
                return entry, "转存请求已失效", True

            if action == "重新移交":
                if status == "已入库":
                    return None, "已入库的转存请求不能再移交", False
                entry["status"] = "待移交"
                entry["pending"] = True
                entry["最近签收结果"] = "重新移交"
                return entry, "转存请求已重新进入移交", True

            if action == "改派柜位":
                return self._reassign(entry, values)

            return None, "未知转存动作", False

    def _reassign(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str, bool]:
        """签收失败的一方保留继续移交的路径：可改派其他柜位，不能直接变成已入库。"""
        status = text(entry.get("status"))
        if status in ("已签收", "已入库"):
            return None, "已签收或已入库的请求不能改派柜位", False
        code = text(values.get("目标柜位"))
        if not code:
            return None, "改派柜位必须给出新的目标柜位", False
        slot = find_slot(code)
        if slot is None:
            return None, "目标柜位不存在", False
        if slot.get("停用"):
            return None, "目标柜位已停用", False
        self._release_slot(entry)
        entry["目标柜位"] = text(slot.get("柜位编号"))
        entry["柜位类型"] = text(slot.get("柜位类型"))
        entry["status"] = "待移交"
        entry["pending"] = True
        entry["入库资格"] = ""
        entry["预留数量"] = 0
        return entry, f"转存请求已改派到 {entry['目标柜位']}，继续保持待移交", True

    def _sign(self, entry_id: int) -> tuple[dict[str, Any] | None, str, bool]:
        """签收入柜：证据、柜位容量、整箱保管人全部通过才发有效凭据。"""
        from app.store import store

        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档", False
        status = text(entry.get("status"))
        if status in ("已签收", "已入库"):
            return None, "该转存请求已签收，不能重复入柜或重复占用柜位", False
        if status in ("已退回", "已失效"):
            return None, "转存请求已关闭，须先重新移交才能签收", False

        evidence = env_evidence(entry.get("来源空间"))
        slot = find_slot(entry.get("目标柜位"))
        members = box_artifacts(entry.get("器物箱号"))

        if slot is None:
            return None, "目标柜位不存在，无法签收", False
        if not members:
            return None, "器物箱没有同箱件，无法整箱签收", False
        if text(slot.get("柜位类型")) == "":
            slot["柜位类型"] = "正常柜"

        qualification = cabinet_qualification(slot, evidence)
        if not qualification:
            self._record_failed_attempt(entry, slot, evidence, "依据无效")
            hint = (
                "正常柜只认实测稳定；停电缺测和人工复核须按隔离转存接收"
                if text(slot.get("柜位类型")) in ("正常柜", "备用柜")
                else "来源空间没有任何环境记录，缺少当时有效的读数依据"
            )
            return None, (
                f"入柜依据不成立：{evidence.get('reason')}；{hint}，交接保持待移交"
            ), False

        custodians = {text(member.get("保管人")) for member in members}
        if len(custodians) != 1 or "" in custodians:
            return None, "同箱件保管人不一致或缺登记，不能整箱接收", False
        custodian = custodians.pop()
        if custodian != text(entry.get("保管人")):
            return None, "同箱件须由同一个保管人整箱接收，当前保管人不一致", False
        if any(text(member.get("status")) == "已入库" for member in members):
            return None, "同箱件已部分入库，箱件被拆开，不能按整箱签收", False
        if any(same_key(member.get("器物箱号")) != same_key(entry.get("器物箱号")) for member in members):
            return None, "同箱件箱号不一致，不能按整箱签收", False
        refs = parse_refs(entry.get("关联箱件"))
        if refs and set(refs) != {artifact_key(member) for member in members}:
            return None, "转存请求登记的箱件与实物不一致，不能整箱签收", False

        needed = len(members)
        reserved = 0
        if status == "已预留":
            reserved = min(int(entry.get("预留数量") or 0), to_int(slot.get("临时占用")))
        if slot_available(slot) + reserved < needed:
            self._record_failed_attempt(entry, slot, evidence, "柜位不足")
            return None, (
                f"目标柜位可用容量不足（需 {needed}，可用 {slot_available(slot) + reserved}），"
                "交接保持待移交，可继续申请其他柜位"
            ), False

        # 临时占用与已入库各记一次：已预留的部分冲销临时占用，整箱数量计
        # 入已入库；没有预留就直接计入已入库，绝不让同一容量占两次。
        slot["临时占用"] = max(to_int(slot.get("临时占用")) - reserved, 0)
        slot["已入库"] = to_int(slot.get("已入库")) + needed
        if text(slot.get("保管人")) == "":
            slot["保管人"] = text(entry.get("保管人"))
        apply_slot_state(slot)

        receipt = self._issue_receipt(entry, slot, evidence, qualification, needed)
        entry["status"] = "已签收"
        entry["pending"] = True
        entry["abnormal"] = False
        entry["入库资格"] = qualification
        entry["柜位类型"] = text(slot.get("柜位类型"))
        entry["凭据编号"] = receipt["凭据编号"]
        entry["依据类型"] = evidence.get("type", EVIDENCE_OUTAGE)
        entry["来源环境记录"] = str((evidence.get("record") or {}).get("id", ""))
        entry["来源环境时间"] = evidence.get("recorded_at", "")
        entry["来源环境状态"] = text((evidence.get("record") or {}).get("status"))
        entry["签收时间"] = receipt["签收时间"]
        entry["最近签收结果"] = "已签收"
        return entry, f"整箱签收完成，入柜凭据 {receipt['凭据编号']}（{evidence.get('type')}）", True

    def _issue_receipt(
        self,
        entry: dict[str, Any],
        slot: dict[str, Any],
        evidence: dict[str, Any],
        qualification: str,
        count: int,
    ) -> dict[str, Any]:
        from app.store import store

        rows = store.rows(RECEIPT_MODULE)
        receipt = {
            "id": max((to_int(row.get("id")) for row in rows), default=0) + 1,
            "凭据编号": f"RC-{max((to_int(row.get('id')) for row in rows), default=0) + 1:04d}",
            "转存请求编号": text(entry.get("转存请求编号")),
            "器物箱号": text(entry.get("器物箱号")),
            "柜位编号": text(slot.get("柜位编号")),
            "保管人": text(entry.get("保管人")),
            "签收数量": count,
            "签收时间": now_text(),
            "status": "有效",
        }
        receipt.update(receipt_snapshot_fields(
            evidence=evidence, slot=slot, qualification=qualification))
        rows.append(receipt)
        return receipt

    def _record_failed_attempt(
        self,
        entry: dict[str, Any],
        slot: dict[str, Any] | None,
        evidence: dict[str, Any],
        result: str,
    ) -> None:
        """失败签收也留凭据：明确记为缺测/无效，但请求保持待移交。"""
        from app.store import store

        rows = store.rows(RECEIPT_MODULE)
        receipt = {
            "id": max((to_int(row.get("id")) for row in rows), default=0) + 1,
            "凭据编号": f"RC-{max((to_int(row.get('id')) for row in rows), default=0) + 1:04d}",
            "转存请求编号": text(entry.get("转存请求编号")),
            "器物箱号": text(entry.get("器物箱号")),
            "柜位编号": text((slot or {}).get("柜位编号")),
            "保管人": text(entry.get("保管人")),
            "签收数量": 0,
            "签收时间": now_text(),
            "status": "无效",
            "pending": True,
            "abnormal": True,
        }
        receipt.update(receipt_snapshot_fields(
            evidence=evidence, slot=slot or {}, qualification=""))
        receipt["入库资格"] = ""
        receipt["失败原因"] = result
        rows.append(receipt)
        entry["最近签收结果"] = f"签收未通过：{result}"
        entry["依据类型"] = evidence.get("type", EVIDENCE_OUTAGE)
        entry["来源环境记录"] = str((evidence.get("record") or {}).get("id", ""))
        entry["来源环境时间"] = evidence.get("recorded_at", "")
        if slot is not None:
            entry["柜位类型"] = text(slot.get("柜位类型"))

    def _release_slot(self, entry: dict[str, Any]) -> None:
        """退回时只释放本请求的临时占用，已入库计数不受影响。"""
        from app.store import store

        if text(entry.get("status")) != "已预留":
            return
        slot = find_slot(entry.get("目标柜位"))
        if slot is None:
            return
        amount = max(to_int(entry.get("预留数量")), 0)
        slot["临时占用"] = max(to_int(slot.get("临时占用")) - amount, 0)
        apply_slot_state(slot)


__all__ = ["StorageTransferService", "QUALIFICATION_NORMAL", "QUALIFICATION_ISOLATION"]
