"""合规检查领域服务：现场签验、按期查证凭据办结、补查与回执留痕。

结案只消费「按期查证凭据」：按检查单的检查日期（检查时点）定位证照效力，
核验入账状态与证照归属；回执一旦交付即留痕，不因后续更正或补办证号而改写。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services import cert_validity
from app.services.base import BaseModuleService
from app.store import store

TERMINAL = "已办结"
RECHECK = "待补查"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _find_cert(cert_no: str) -> dict[str, Any] | None:
    if not cert_no:
        return None
    for row in store.rows("certificate"):
        if str(row.get("证照编号", "")) == cert_no:
            return row
    return None


def _rectify_todo(entry: dict[str, Any]) -> str:
    """整改待办随办结结论更新。"""
    notice = str(entry.get("整改通知") or "").strip()
    if notice in ("", "—", "无"):
        return "无整改待办"
    deadline = str(entry.get("整改期限") or "").strip()
    deadline = deadline if deadline not in ("", "—") else "待定"
    return f"待整改（期限：{deadline}）"


def _closure_guide(row: dict[str, Any]) -> str:
    """下一次打开时的结案指引：能否继续办结，或需要哪位经办补查。"""
    status = row.get("status")
    if status == TERMINAL:
        return "已办结，回执已交付"
    if status == RECHECK:
        handler = row.get("待办经办") or "原经办"
        reason = row.get("补查原因") or "待核实"
        return f"{reason}，需{handler}补查"
    if status == "已撤回":
        return "已撤回"
    if row.get("现场签验"):
        return "现场签验凭据已收下，可继续办结"
    return "可继续办结"


class AuditCheckService(BaseModuleService):
    MODULE = "audit_check"
    ENTITY = "检查记录"
    OPERATION_TERM = "提交确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["检查日期", "检查部门", "检查内容", "检查单号", "检查结论", "整改通知", "整改期限", "责任人"]
    REQUIRED_FIELDS = ["检查日期", "检查部门", "检查内容"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "待补查", "已办结", "已撤回"]
    ACTION_RULES = {"提交确认": "待确认", "提交检查记录": "已确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    FIELD_SIGN = "现场签验"
    CLOSE = "办结检查"
    RECHECK_START = "发起补查"
    RECHECK_REVIEW = "补查复核"

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
        as_of: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        rows, total = super().list_entries(
            filters=filters, keyword=keyword, status=status, page=page, size=size)
        return [self._with_guide(row) for row in rows], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        row = super().get_entry(entry_id)
        return self._with_guide(row) if row is not None else None

    @staticmethod
    def _with_guide(row: dict[str, Any]) -> dict[str, Any]:
        guided = dict(row)
        guided["结案指引"] = _closure_guide(row)
        return guided

    def _run_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        values = values or {}
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        status = entry.get("status")
        # 回执已交付的结案不能重开：不能借重开结案补录或假造现场签验。
        if status == TERMINAL and action != self.RECHECK_START:
            return None, f"检查记录已办结、回执已交付，不能{action}；如需核实请走补查流程"
        if status == RECHECK and action != self.RECHECK_REVIEW:
            return None, f"检查记录待补查，请先{self.RECHECK_REVIEW}"
        if action == self.FIELD_SIGN:
            return self._field_sign(entry, values)
        if action == self.CLOSE:
            return self._close(entry, values)
        if action == self.RECHECK_START:
            return self._start_recheck(entry, values)
        if action == self.RECHECK_REVIEW:
            return self._recheck_review(entry, values)
        return super()._run_action(entry_id, action, values)

    def _field_sign(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        """收下现场签验凭据：离线签验恢复联网后先登记，事实核对留给补查。"""
        if entry.get("status") not in ("待确认", "已确认"):
            return None, f"当前状态不能登记{self.FIELD_SIGN}"
        cert_no = str(values.get("证照编号") or "").strip()
        cert = _find_cert(cert_no)
        if cert is None:
            return None, f"证照编号 {cert_no or '（空）'} 未在证照管理登记"
        as_of = cert_validity.parse_date(entry.get("检查日期"))
        credential = cert_validity.make_credential(cert, as_of) if as_of else None
        signer = str(values.get("签验人") or "").strip() or str(entry.get("责任人") or "")
        entry["现场签验"] = {
            "签验人": signer,
            "签验时间": str(values.get("签验时间") or "").strip() or str(entry.get("检查日期") or ""),
            "凭据": credential,
            "备注": "离线签验凭据已收下",
        }
        entry["原经办"] = signer
        return entry, "现场签验凭据已收下"

    def _close(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        """办结：消费按期查证凭据，交付检查回执，整改待办随结论更新。"""
        if entry.get("status") not in ("待确认", "已确认"):
            return None, "当前状态不能办结"
        cert_no = str(values.get("证照编号") or "").strip()
        cert = _find_cert(cert_no)
        if cert is None:
            return None, f"证照编号 {cert_no or '（空）'} 未在证照管理登记"
        signed_no = ((entry.get("现场签验") or {}).get("凭据") or {}).get("证照编号")
        if signed_no and signed_no != cert_no:
            return None, f"办结证照与现场签验证照{signed_no}不一致，请走补查流程"
        as_of = cert_validity.parse_date(entry.get("检查日期"))
        if as_of is None:
            return None, "检查日期缺失或格式不正确，无法按期核验"
        # 与证照管理同一份取数规则：必须用检查发生时间判断有效。
        effect = cert_validity.validity_at(cert, as_of)
        if effect != cert_validity.EFFECTIVE:
            return None, f"证照在检查时点{as_of.isoformat()}{effect}，不能用与检查时点不符的证照关单"
        if not cert_validity.is_posted(cert):
            return None, "证照正在入账，暂不能用于结案"
        if str(cert.get("持有人", "")) != str(entry.get("责任人", "")):
            return None, (
                f"证照归属不符：持证人为{cert.get('持有人')}，"
                f"与检查责任人{entry.get('责任人')}不一致，拒绝结案"
            )
        credential = cert_validity.make_credential(cert, as_of)
        conclusion = str(values.get("办结结论") or "").strip() or "证照按期核验有效，准予办结"
        entry["status"] = TERMINAL
        entry["pending"] = False
        entry["abnormal"] = False
        entry["检查结论"] = conclusion
        entry["办结结论"] = conclusion
        entry["办结时间"] = _now()
        entry["原经办"] = (
            entry.get("原经办")
            or str(values.get("经办人") or "").strip()
            or str(entry.get("责任人") or "")
        )
        entry["检查回执"] = {
            "检查单号": entry.get("检查单号", ""),
            "凭据": credential,
            "办结结论": conclusion,
            "交付时间": entry["办结时间"],
            "取数来源": credential["取数来源"],
        }
        entry["整改待办"] = _rectify_todo(entry)
        return entry, f"检查记录已办结，回执已交付（凭据{credential['凭据编号']}）"

    def _start_recheck(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        """从合规页另发补查：回执留痕不动，等待经办核对。"""
        if entry.get("status") not in ("待确认", "已确认", TERMINAL):
            return None, f"当前状态不能{self.RECHECK_START}"
        reason = str(values.get("补查原因") or "").strip() or "合规页另发补查"
        entry["status"] = RECHECK
        entry["pending"] = True
        entry["abnormal"] = True
        entry["补查原因"] = reason
        entry["补查发起时间"] = _now()
        entry["待办经办"] = entry.get("原经办") or entry.get("责任人") or "原经办"
        return entry, f"已发起补查，待{entry['待办经办']}补查"

    def _recheck_review(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        """补查复核：核对原签验当时的事实与现行结案资格，给出结案结果。"""
        if entry.get("status") != RECHECK:
            return None, f"仅待补查的检查记录可以{self.RECHECK_REVIEW}"
        reviewer = str(values.get("复核人") or "").strip()
        if not reviewer:
            return None, "补查复核必须给出复核人"
        role = str(values.get("复核角色") or "").strip() or "原经办"
        as_of = cert_validity.parse_date(entry.get("检查日期"))
        cert_no = self._referenced_cert_no(entry) or str(values.get("证照编号") or "").strip()
        cert = _find_cert(cert_no)
        problems: list[str] = []
        if cert is None:
            problems.append("原核验证照未在证照管理登记")
        else:
            if as_of is not None:
                effect = cert_validity.validity_at(cert, as_of)
                if effect != cert_validity.EFFECTIVE:
                    problems.append(f"按现行数据证照在检查时点{as_of.isoformat()}{effect}")
            if not cert_validity.is_posted(cert):
                problems.append("证照更正仍在入账")
            if str(cert.get("持有人", "")) != str(entry.get("责任人", "")):
                problems.append("证照归属不符")
        entry.setdefault("补查记录", []).append({
            "复核人": reviewer,
            "复核角色": role,
            "复核时间": _now(),
            "复核结论": str(values.get("复核结论") or "").strip(),
            "原签验凭据": (entry.get("现场签验") or {}).get("凭据"),
        })
        if problems:
            return None, "、".join(problems) + "，暂不能办结"
        if role == "合规复核员":
            entry["结案方式"] = f"合规复核员{reviewer}按原号{entry.get('检查单号', '')}接手"
        else:
            entry["结案方式"] = f"原经办{reviewer}办结"
        entry["status"] = TERMINAL
        entry["pending"] = False
        entry["abnormal"] = False
        entry["整改待办"] = _rectify_todo(entry)
        if not entry.get("检查回执") and cert is not None and as_of is not None:
            # 首次交付回执；已交付过的回执保持原核验时的数据来源，不改写。
            credential = cert_validity.make_credential(cert, as_of)
            conclusion = str(values.get("复核结论") or "").strip() or "补查核实证照按期有效，准予办结"
            entry["办结结论"] = conclusion
            entry["办结时间"] = _now()
            entry["检查回执"] = {
                "检查单号": entry.get("检查单号", ""),
                "凭据": credential,
                "办结结论": conclusion,
                "交付时间": entry["办结时间"],
                "取数来源": credential["取数来源"],
            }
        return entry, f"补查通过，{entry['结案方式']}"

    @staticmethod
    def _referenced_cert_no(entry: dict[str, Any]) -> str:
        """检查单留存凭据引用的证号：回执优先，其次现场签验。"""
        receipt_cred = (entry.get("检查回执") or {}).get("凭据") or {}
        sign_cred = (entry.get("现场签验") or {}).get("凭据") or {}
        return str(receipt_cred.get("证照编号") or sign_cred.get("证照编号") or "")
