"""证照按期筛查与合规检查结案链路测试 — 检查单A9场景。

场景：A9指定11月20日检查；旧证11月20日午夜届满，续发件生效日更正为
11月21日且正在入账。现场离线签验先收下，证照更正与结案相遇后走补查，
由原经办或合规复核员按原号给出结案结果，回执一旦交付不得改写。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

OLD_CERT = "CERT-YZ-2021106"      # 旧证：2021-11-21至2026-11-20，已入账
RENEWAL_CERT = "CERT-YZ-2026107"  # 续发件：2026-11-21起生效，正在入账
NEIGHBOR_CERT = "CERT-YZ-2025108"  # 邻区同名证：持有人林育贤
A9_ID = 6


class CertificateAuditFlowTests(unittest.TestCase):
    """独立数据库跑完整A9链路；测试按编号顺序执行，共享同一办结流程。"""

    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory()
        db_path = str(Path(cls.tempdir.name) / "workbench.sqlite3")
        with patch.dict(os.environ, {"WORKBENCH_DB": db_path}):
            from app.main import app
            from app.store import store
            # 单例可能被其他测试文件先初始化，原地重指到本测试的独立库。
            store.__init__()
            cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.tempdir.cleanup()

    def _action(self, module: str, entry_id: int, action: str, values: dict | None = None) -> dict:
        resp = self.client.post(
            f"/api/{module}/{entry_id}/actions",
            json={"action": action, "values": values or {}},
        )
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def _create_posted_cert(self, cert_no: str, period: str, holder: str) -> int:
        resp = self.client.post("/api/certificate", json={"values": {
            "证照名称": "测试专用证", "发证机关": "测试机关", "有效期": period,
            "证照编号": cert_no, "持有人": holder,
        }})
        data = resp.json()
        self.assertTrue(data["ok"], data["message"])
        cert_id = data["entry"]["id"]
        self.assertTrue(self._action("certificate", cert_id, "提交确认")["ok"])
        self.assertTrue(self._action("certificate", cert_id, "提交资质证照")["ok"])
        return cert_id

    # ==================== 按期筛查：检查时点定位 ====================

    def test_01_screen_locates_old_cert_at_inspection_day(self):
        resp = self.client.get("/api/certificate", params={"检查时点": "2026-11-20"})
        self.assertEqual(resp.status_code, 200)
        items = resp.json()["items"]
        numbers = [item["证照编号"] for item in items]
        self.assertIn(OLD_CERT, numbers)
        self.assertNotIn(RENEWAL_CERT, numbers, "续发件11-21才起效，不能误认有效")
        old = next(item for item in items if item["证照编号"] == OLD_CERT)
        self.assertEqual(old["时点效力"], "有效")
        self.assertEqual(old["入账状态"], "已入账")
        credential = old["查证凭据"]
        self.assertEqual(credential["检查时点"], "2026-11-20")
        self.assertEqual(credential["取数来源"], "证照管理·按期筛查")
        self.assertEqual(credential["持有人"], "陈海生")

    def test_02_screen_locates_renewal_after_midnight(self):
        resp = self.client.get("/api/certificate", params={"检查时点": "2026-11-21"})
        items = resp.json()["items"]
        numbers = [item["证照编号"] for item in items]
        self.assertIn(RENEWAL_CERT, numbers)
        self.assertNotIn(OLD_CERT, numbers, "旧证11-20午夜已届满")
        renewal = next(item for item in items if item["证照编号"] == RENEWAL_CERT)
        self.assertEqual(renewal["时点效力"], "有效")
        self.assertEqual(renewal["入账状态"], "正在入账")

    def test_03_gap_between_expiry_and_renewal_not_backfilled(self):
        self._create_posted_cert("CERT-GAP-OLD", "2026-01-01至2026-10-31", "测试员")
        self._create_posted_cert("CERT-GAP-NEW", "2026-11-05至2031-11-05", "测试员")
        # 空窗期：旧证已届满、续发件未生效，今天续发的证不能把过去空窗填满
        resp = self.client.get("/api/certificate",
                               params={"检查时点": "2026-11-02", "持有人": "测试员"})
        self.assertEqual(resp.json()["total"], 0)
        resp = self.client.get("/api/certificate",
                               params={"检查时点": "2026-10-31", "持有人": "测试员"})
        self.assertEqual([i["证照编号"] for i in resp.json()["items"]], ["CERT-GAP-OLD"])
        resp = self.client.get("/api/certificate",
                               params={"检查时点": "2026-11-05", "持有人": "测试员"})
        self.assertEqual([i["证照编号"] for i in resp.json()["items"]], ["CERT-GAP-NEW"])

    def test_04_invalid_as_of_rejected(self):
        resp = self.client.get("/api/certificate", params={"检查时点": "昨天"})
        self.assertEqual(resp.status_code, 400)

    # ==================== 结案资格：归属、入账、时点 ====================

    def test_05_close_with_neighbor_cert_rejected(self):
        # 邻区同名证持有人不同，不能用于关闭A9
        data = self._action("audit_check", A9_ID, "办结检查", {"证照编号": NEIGHBOR_CERT})
        self.assertFalse(data["ok"])
        self.assertIn("归属不符", data["message"])

    def test_06_close_with_posting_renewal_rejected(self):
        # 续发件在检查时点未生效（且正在入账），不能关单
        data = self._action("audit_check", A9_ID, "办结检查", {"证照编号": RENEWAL_CERT})
        self.assertFalse(data["ok"])
        self.assertIn("检查时点", data["message"])

    def test_07_close_with_future_cert_rejected(self):
        self._create_posted_cert("CERT-FUT-01", "2026-12-01至2031-12-01", "陈海生")
        data = self._action("audit_check", A9_ID, "办结检查", {"证照编号": "CERT-FUT-01"})
        self.assertFalse(data["ok"])
        self.assertIn("未生效", data["message"])

    # ==================== 现场签验与办结 ====================

    def test_08_field_sign_accepted_first(self):
        data = self._action("audit_check", A9_ID, "现场签验", {
            "签验人": "陈海生", "签验时间": "2026-11-20", "证照编号": OLD_CERT,
        })
        self.assertTrue(data["ok"], data["message"])
        entry = self.client.get(f"/api/audit_check/{A9_ID}").json()
        self.assertEqual(entry["现场签验"]["凭据"]["证照编号"], OLD_CERT)
        self.assertEqual(entry["现场签验"]["凭据"]["检查时点"], "2026-11-20")
        self.assertIn("可继续办结", entry["结案指引"])

    def test_09_close_a9_consumes_credential(self):
        data = self._action("audit_check", A9_ID, "办结检查", {
            "证照编号": OLD_CERT, "办结结论": "证照按期核验有效",
        })
        self.assertTrue(data["ok"], data["message"])
        entry = data["entry"]
        self.assertEqual(entry["status"], "已办结")
        receipt = entry["检查回执"]
        self.assertEqual(receipt["检查单号"], "A9")
        self.assertEqual(receipt["凭据"]["证照编号"], OLD_CERT)
        self.assertEqual(receipt["凭据"]["检查时点"], "2026-11-20")
        self.assertEqual(receipt["取数来源"], "证照管理·按期筛查")
        self.assertEqual(entry["整改待办"], "无整改待办")

    def test_10_closed_check_cannot_reopen_or_refake_sign(self):
        for action in ("撤回记录", "现场签验", "办结检查"):
            with self.subTest(action=action):
                data = self._action("audit_check", A9_ID, action, {"证照编号": OLD_CERT})
                self.assertFalse(data["ok"])
                self.assertIn("已办结", data["message"])

    # ==================== 更正与结案相遇：补查流程 ====================

    def test_11_correction_flags_recheck_and_receipt_stays(self):
        data = self._action("certificate", 6, "更正有效期", {"有效期": "2021-11-21至2026-12-31"})
        self.assertTrue(data["ok"], data["message"])
        self.assertIn("待补查", data["message"])
        cert = self.client.get("/api/certificate/6").json()
        self.assertEqual(cert["status"], "待确认", "更正应转入入账")
        entry = self.client.get(f"/api/audit_check/{A9_ID}").json()
        self.assertEqual(entry["status"], "待补查")
        self.assertIn("陈海生", entry["结案指引"], "下一次打开应指明需要谁补查")
        # 回执已交付：仍显示原核验时的证号与数据来源
        self.assertEqual(entry["检查回执"]["凭据"]["证照编号"], OLD_CERT)
        self.assertEqual(entry["检查回执"]["凭据"]["检查时点"], "2026-11-20")
        self.assertEqual(entry["检查回执"]["取数来源"], "证照管理·按期筛查")

    def test_12_recheck_blocked_while_correction_posting(self):
        data = self._action("audit_check", A9_ID, "补查复核", {
            "复核人": "陈海生", "复核角色": "原经办",
        })
        self.assertFalse(data["ok"])
        self.assertIn("入账", data["message"])

    def test_13_post_correction(self):
        self.assertTrue(self._action("certificate", 6, "提交确认")["ok"])
        data = self._action("certificate", 6, "提交资质证照")
        self.assertTrue(data["ok"])
        self.assertEqual(data["entry"]["status"], "已确认")

    def test_14_recheck_passed_by_original_handler(self):
        data = self._action("audit_check", A9_ID, "补查复核", {
            "复核人": "陈海生", "复核角色": "原经办", "复核结论": "原签验事实成立",
        })
        self.assertTrue(data["ok"], data["message"])
        self.assertEqual(data["entry"]["status"], "已办结")
        self.assertIn("原经办", data["entry"]["结案方式"])
        # 回执仍是第一次交付的原件
        self.assertEqual(data["entry"]["检查回执"]["凭据"]["证照编号"], OLD_CERT)

    def test_15_reviewer_takes_over_by_original_number(self):
        data = self._action("certificate", 6, "更正有效期", {"有效期": "2021-11-21至2027-12-31"})
        self.assertTrue(data["ok"], data["message"])
        entry = self.client.get(f"/api/audit_check/{A9_ID}").json()
        self.assertEqual(entry["status"], "待补查")
        self._action("certificate", 6, "提交确认")
        self._action("certificate", 6, "提交资质证照")
        data = self._action("audit_check", A9_ID, "补查复核", {
            "复核人": "林复核", "复核角色": "合规复核员", "复核结论": "复核通过",
        })
        self.assertTrue(data["ok"], data["message"])
        self.assertEqual(data["entry"]["status"], "已办结")
        self.assertIn("合规复核员", data["entry"]["结案方式"])
        self.assertIn("按原号", data["entry"]["结案方式"])
        self.assertIn("A9", data["entry"]["结案方式"])

    def test_16_receipt_keeps_original_source_after_all(self):
        entry = self.client.get(f"/api/audit_check/{A9_ID}").json()
        self.assertEqual(entry["检查回执"]["凭据"]["证照编号"], OLD_CERT)
        self.assertEqual(entry["检查回执"]["凭据"]["检查时点"], "2026-11-20")
        self.assertEqual(entry["检查回执"]["取数来源"], "证照管理·按期筛查")
        self.assertEqual(entry["结案指引"], "已办结，回执已交付")
        # 列表同样给出结案指引，供合规页核验
        rows = self.client.get("/api/audit_check", params={"检查单号": "A9"}).json()
        self.assertEqual(rows["items"][0]["结案指引"], "已办结，回执已交付")
        self.assertEqual(rows["items"][0]["整改待办"], "无整改待办")
