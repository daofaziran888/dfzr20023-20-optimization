"""证照管理领域服务：按期筛查列表、查证凭据与有效期更正联动。

列表查询支持「检查时点」筛查：按证照有效期定位该时点有效的证照，
并为每条结果出具按期查证凭据；同一套取数规则被合规检查结案复用。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services import cert_validity
from app.services.base import BaseModuleService
from app.store import store


def _credentials_of(check_row: dict[str, Any]) -> list[Any]:
    """取出检查单已留存的查证凭据（结案回执与现场签验）。"""
    receipt = check_row.get("检查回执") or {}
    field_sign = check_row.get("现场签验") or {}
    return [receipt.get("凭据"), field_sign.get("凭据")]


class CertificateService(BaseModuleService):
    MODULE = "certificate"
    ENTITY = "资质证照"
    OPERATION_TERM = "提交确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["证照名称", "发证机关", "有效期", "证照编号", "持有人", "年检日期", "备注"]
    REQUIRED_FIELDS = ["证照名称", "发证机关", "有效期"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交确认": "待确认", "提交资质证照": "已确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    CORRECT_ACTION = "更正有效期"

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
        as_of_date = cert_validity.parse_date(as_of) if as_of else None
        if as_of_date is None:
            return super().list_entries(
                filters=filters, keyword=keyword, status=status, page=page, size=size)
        # 按期筛查：先套通用条件，再按检查时点定位该时点有效的证照并出具凭据。
        rows, _ = super().list_entries(
            filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
        screened: list[dict[str, Any]] = []
        for row in cert_validity.screen(rows, as_of_date):
            credential = cert_validity.make_credential(row, as_of_date)
            screened.append({
                **row,
                "时点效力": credential["时点效力"],
                "入账状态": credential["入账状态"],
                "凭据编号": credential["凭据编号"],
                "查证凭据": credential,
            })
        total = len(screened)
        start = (page - 1) * size
        return screened[start:start + size], total

    def run_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        if action == self.CORRECT_ACTION:
            return self._correct_validity(entry_id, values or {})
        return super().run_action(entry_id, action, values)

    def _correct_validity(
        self, entry_id: int, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        """更正证照有效期：更正转入入账，并标记引用该证的检查单待补查。"""
        new_period = str(values.get("有效期") or "").strip()
        start, end = cert_validity.parse_validity(new_period)
        if start is None or end is None:
            return None, "有效期需为「YYYY-MM-DD至YYYY-MM-DD」格式"
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if entry.get("status") == "已撤回":
                return None, "已撤回的证照不能更正有效期"
            old_period = entry.get("有效期", "")
            entry["有效期"] = new_period
            entry["status"] = "待确认"  # 更正正在入账，确认前不能用于结案
            entry["pending"] = True
            history = entry.setdefault("更正履历", [])
            history.append({
                "原有效期": old_period,
                "新有效期": new_period,
                "更正时间": datetime.now().isoformat(timespec="seconds"),
            })
            snapshot = dict(entry)
        # 更正与结案相遇：引用该证（含同名同持有人的续发链）的检查单标记待补查。
        affected = 0
        with store.edit("audit_check"):
            for check in store.rows("audit_check"):
                if check.get("status") not in ("待确认", "已确认", "待补查", "已办结"):
                    continue
                if not self._references_cert(check, snapshot):
                    continue
                check["status"] = "待补查"
                check["pending"] = True
                check["abnormal"] = True
                check["补查原因"] = f"证照{snapshot.get('证照编号', '')}有效期已更正"
                check["待办经办"] = check.get("原经办") or check.get("责任人") or "原经办"
                affected += 1
        message = "证照有效期已更正并转入入账"
        if affected:
            message += f"，{affected}张检查单已标记待补查"
        return snapshot, message

    @staticmethod
    def _references_cert(check_row: dict[str, Any], cert: dict[str, Any]) -> bool:
        """检查单留存的凭据是否指向该证：按证号或同名同持有人的续发链判断。"""
        cert_no = str(cert.get("证照编号", ""))
        name = str(cert.get("证照名称", ""))
        holder = str(cert.get("持有人", ""))
        for credential in _credentials_of(check_row):
            if not isinstance(credential, dict):
                continue
            if cert_no and str(credential.get("证照编号", "")) == cert_no:
                return True
            if (name and holder
                    and str(credential.get("证照名称", "")) == name
                    and str(credential.get("持有人", "")) == holder):
                return True
        return False
