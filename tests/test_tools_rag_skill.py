"""Bộ kiểm thử offline (unittest + stdlib) cho Dữ liệu, Tools, RAG, Skill và MCP Server.

Tuyệt đối không ghi bẩn các tệp thật trong data/; mọi test có thao tác ghi đều
sao chép dữ liệu sang TemporaryDirectory và dùng unittest.mock.patch.
"""

from __future__ import annotations

from collections import Counter
from datetime import date
import io
import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest import mock

from src import mcp_server, rag, tools

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
POLICIES_DIR = DATA_DIR / "policies"
GOLDEN_FILE = PROJECT_ROOT / "eval" / "rag_golden.json"
SKILL_FILE = PROJECT_ROOT / "skills" / "SKILL.md"


class _TempDataTestCase(unittest.TestCase):
    """Lớp cơ sở tạo bản sao dữ liệu tạm trong TemporaryDirectory và patch đường dẫn src.tools."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)
        self.orders_file = self.tmp_path / "order.json"
        self.inventory_file = self.tmp_path / "inventory.json"
        self.tickets_file = self.tmp_path / "tickets.json"
        self.refunds_file = self.tmp_path / "refunds.json"

        shutil.copy2(DATA_DIR / "order.json", self.orders_file)
        shutil.copy2(DATA_DIR / "inventory.json", self.inventory_file)
        shutil.copy2(DATA_DIR / "tickets.json", self.tickets_file)
        shutil.copy2(DATA_DIR / "refunds.json", self.refunds_file)

        self._patches = [
            mock.patch.object(tools, "DATA_DIR", self.tmp_path),
            mock.patch.object(tools, "ORDERS_FILE", self.orders_file),
            mock.patch.object(tools, "INVENTORY_FILE", self.inventory_file),
            mock.patch.object(tools, "TICKETS_FILE", self.tickets_file),
            mock.patch.object(tools, "REFUNDS_FILE", self.refunds_file),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmpdir.cleanup()

    def _read_json(self, path: Path) -> list[dict]:
        return json.loads(path.read_text(encoding="utf-8"))


class TestSampleDataIntegrity(unittest.TestCase):
    """Nhóm 1: Kiểm tra tính toàn vẹn của dữ liệu mẫu trong data/."""

    def test_inventory_schema_count_and_original_items(self) -> None:
        inventory = json.loads((DATA_DIR / "inventory.json").read_text(encoding="utf-8"))
        self.assertIsInstance(inventory, list)
        self.assertGreaterEqual(len(inventory), 10)

        required_keys = {
            "sku",
            "name",
            "available_qty",
            "unit_price_vnd",
            "warehouse_location",
            "condition",
        }
        skus = [item["sku"] for item in inventory]
        self.assertEqual(len(skus), len(set(skus)), "SKU phải là duy nhất")

        by_sku = {item["sku"]: item for item in inventory}
        for idx in range(1, 7):
            self.assertIn(f"EQ-{idx:03d}", by_sku)
        self.assertEqual(by_sku["EQ-004"]["available_qty"], 0)
        self.assertEqual(by_sku["EQ-010"]["available_qty"], 0)

        for item in inventory:
            self.assertEqual(set(item.keys()), required_keys)
            self.assertIsInstance(item["unit_price_vnd"], int)
            self.assertGreater(item["unit_price_vnd"], 0)
            self.assertIsInstance(item["available_qty"], int)
            self.assertGreaterEqual(item["available_qty"], 0)

    def test_orders_schema_count_statuses_and_sku_integrity(self) -> None:
        orders = json.loads((DATA_DIR / "order.json").read_text(encoding="utf-8"))
        inventory = json.loads((DATA_DIR / "inventory.json").read_text(encoding="utf-8"))
        valid_skus = {item["sku"] for item in inventory}

        self.assertIsInstance(orders, list)
        self.assertGreaterEqual(len(orders), 20)

        required_keys = {
            "order_id",
            "customer_name",
            "phone",
            "event_date",
            "setup_time",
            "status",
            "delivery_address",
            "items",
            "total_vnd",
        }
        ids = [o["order_id"] for o in orders]
        self.assertEqual(len(ids), len(set(ids)), "order_id phải là duy nhất")

        by_id = {o["order_id"]: o for o in orders}
        self.assertEqual(by_id["ORD-001"]["phone"], "0909123456")
        self.assertEqual(by_id["ORD-001"]["total_vnd"], 11500000)
        self.assertEqual(by_id["ORD-001"]["status"], "confirmed")
        self.assertEqual(by_id["ORD-002"]["phone"], "0912345678")
        self.assertEqual(by_id["ORD-002"]["total_vnd"], 14800000)
        self.assertEqual(by_id["ORD-002"]["status"], "delivering")
        self.assertEqual(by_id["ORD-003"]["phone"], "0988777666")
        self.assertEqual(by_id["ORD-003"]["total_vnd"], 4200000)
        self.assertEqual(by_id["ORD-003"]["status"], "completed")

        statuses = set()
        phone_counts: Counter[str] = Counter()
        ref_date = date(2026, 12, 19)
        confirmed_buckets = {"far": 0, "mid": 0, "near": 0}

        for order in orders:
            self.assertEqual(set(order.keys()), required_keys)
            statuses.add(order["status"])
            phone_counts[order["phone"]] += 1
            for item in order["items"]:
                self.assertIn(item["sku"], valid_skus)
                self.assertGreater(item["qty"], 0)
            if order["status"] == "confirmed":
                delta = (date.fromisoformat(order["event_date"]) - ref_date).days
                if delta >= 7:
                    confirmed_buckets["far"] += 1
                elif 3 <= delta <= 6:
                    confirmed_buckets["mid"] += 1
                else:
                    confirmed_buckets["near"] += 1

        self.assertEqual(
            statuses,
            {"pending", "confirmed", "delivering", "completed", "cancelled", "refunded"},
        )
        self.assertGreaterEqual(confirmed_buckets["far"], 1)
        self.assertGreaterEqual(confirmed_buckets["mid"], 1)
        self.assertGreaterEqual(confirmed_buckets["near"], 1)
        self.assertTrue(any(cnt >= 2 for cnt in phone_counts.values()), "Cần >= 1 SĐT có >= 2 đơn")

    def test_tickets_and_refunds_start_empty(self) -> None:
        tickets = json.loads((DATA_DIR / "tickets.json").read_text(encoding="utf-8"))
        refunds = json.loads((DATA_DIR / "refunds.json").read_text(encoding="utf-8"))
        self.assertEqual(tickets, [])
        self.assertEqual(refunds, [])

    def test_policy_markdown_files_clean(self) -> None:
        md_files = sorted(p for p in POLICIES_DIR.glob("*.md") if p.is_file())
        self.assertEqual(len(md_files), 8)
        sample_phones = ("0909123456", "0912345678", "0988777666", "0909100004")

        for md_file in md_files:
            text = md_file.read_text(encoding="utf-8")
            self.assertTrue(text.strip(), f"{md_file.name} không được rỗng")
            self.assertRegex(text, r"^#\s+", f"{md_file.name} thiếu heading #")
            self.assertNotIn("ORD-", text, f"{md_file.name} không được chứa mã đơn cụ thể ORD-")
            for phone in sample_phones:
                self.assertNotIn(phone, text, f"{md_file.name} không được chứa SĐT mẫu {phone}")


class TestToolContractAndRegistry(unittest.TestCase):
    """Nhóm 2: Kiểm tra đồng bộ TOOLS, TOOL_SCHEMAS, TOOL_METADATA và Tool Contract."""

    def test_registry_sync_and_schema_hardening(self) -> None:
        expected_tools = {
            "lookup_order",
            "check_inventory",
            "search_policy",
            "create_ticket",
            "process_refund_or_cancel",
        }
        schema_names = {entry["function"]["name"] for entry in tools.TOOL_SCHEMAS}

        self.assertEqual(set(tools.TOOLS.keys()), expected_tools)
        self.assertEqual(set(tools.TOOL_METADATA.keys()), expected_tools)
        self.assertEqual(schema_names, expected_tools)

        for entry in tools.TOOL_SCHEMAS:
            fn = entry["function"]
            name = fn["name"]
            params = fn["parameters"]
            self.assertEqual(entry["type"], "function")
            self.assertTrue(fn["description"].strip())
            self.assertEqual(params.get("type"), "object")
            self.assertIs(params.get("additionalProperties"), False, f"{name} thiếu additionalProperties: false")
            for forbidden_kw in ("anyOf", "oneOf", "allOf"):
                self.assertNotIn(forbidden_kw, params, f"{name} không được dùng top-level {forbidden_kw}")
            props = params.get("properties", {})
            required = params.get("required", [])
            self.assertNotIn("approved", props, f"{name} không được lộ 'approved' trong schema")
            self.assertNotIn("approval_ref", props, f"{name} không được lộ 'approval_ref' trong schema")
            self.assertNotIn("approved", required)
            self.assertNotIn("approval_ref", required)

        required_meta_keys = {"side_effect_level", "requires_approval", "description", "audit_required"}
        for name, meta in tools.TOOL_METADATA.items():
            self.assertEqual(set(meta.keys()), required_meta_keys)
            if name == "process_refund_or_cancel":
                self.assertEqual(meta["side_effect_level"], 3)
                self.assertTrue(meta["requires_approval"])
            elif name == "create_ticket":
                self.assertEqual(meta["side_effect_level"], 1)
                self.assertFalse(meta["requires_approval"])
            else:
                self.assertEqual(meta["side_effect_level"], 0)
                self.assertFalse(meta["requires_approval"])

    def test_get_tool_schemas_filtering(self) -> None:
        lvl0 = [t["function"]["name"] for t in tools.get_tool_schemas(0)]
        lvl1 = [t["function"]["name"] for t in tools.get_tool_schemas(1)]
        lvl3 = [t["function"]["name"] for t in tools.get_tool_schemas(3)]

        self.assertEqual(set(lvl0), {"lookup_order", "check_inventory", "search_policy"})
        self.assertEqual(set(lvl1), {"lookup_order", "check_inventory", "search_policy", "create_ticket"})
        self.assertEqual(len(lvl3), 5)

        with self.assertRaises(ValueError):
            tools.get_tool_schemas(True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            tools.get_tool_schemas("1")  # type: ignore[arg-type]


class TestReadTools(_TempDataTestCase):
    """Nhóm 3: Kiểm tra lookup_order và check_inventory."""

    def test_lookup_order_cases(self) -> None:
        res_id = tools.lookup_order(order_id="  ord-001 ")
        self.assertTrue(res_id["ok"])
        self.assertEqual(res_id["data"]["count"], 1)
        self.assertEqual(res_id["data"]["orders"][0]["order_id"], "ORD-001")

        # SĐT có nhiều đơn (ORD-004 và ORD-012)
        res_phone_multi = tools.lookup_order(phone="0909-100-004")
        self.assertTrue(res_phone_multi["ok"])
        self.assertEqual(res_phone_multi["data"]["count"], 2)
        matched_ids = {o["order_id"] for o in res_phone_multi["data"]["orders"]}
        self.assertEqual(matched_ids, {"ORD-004", "ORD-012"})

        # Chuẩn hóa +84 -> 0
        res_plus84 = tools.lookup_order(phone="+84 909 123-456")
        self.assertTrue(res_plus84["ok"])
        self.assertEqual(res_plus84["data"]["orders"][0]["order_id"], "ORD-001")

        # Cặp ID + SĐT khớp
        res_pair_ok = tools.lookup_order(order_id="ORD-001", phone="0909123456")
        self.assertTrue(res_pair_ok["ok"])
        self.assertEqual(res_pair_ok["data"]["count"], 1)

        # Cặp ID đúng + SĐT sai -> BỊ CHẶN (AND)
        res_pair_bad = tools.lookup_order(order_id="ORD-001", phone="0912345678")
        self.assertFalse(res_pair_bad["ok"])
        self.assertIn("error", res_pair_bad)
        self.assertIn("hint", res_pair_bad)

        # Không tìm thấy / rỗng / sai kiểu
        for bad_kwargs in (
            {"order_id": "ORD-999"},
            {},
            {"order_id": "   "},
            {"phone": ""},
            {"order_id": 123},
            {"phone": 909123456},
        ):
            res = tools.lookup_order(**bad_kwargs)
            self.assertFalse(res["ok"], f"Expected failure for {bad_kwargs}")
            self.assertTrue(res.get("error"))
            self.assertTrue(res.get("hint"))

    def test_check_inventory_cases(self) -> None:
        res_acc = tools.check_inventory("bàn tròn")
        self.assertTrue(res_acc["ok"])
        self.assertEqual(res_acc["data"]["count"], 1)
        self.assertEqual(res_acc["data"]["items"][0]["sku"], "EQ-001")

        res_unacc = tools.check_inventory("ban tron")
        self.assertTrue(res_unacc["ok"])
        self.assertEqual(res_unacc["data"]["items"][0]["sku"], "EQ-001")

        res_loa = tools.check_inventory("loa keo")
        self.assertTrue(res_loa["ok"])
        self.assertEqual(res_loa["data"]["items"][0]["sku"], "EQ-003")

        # Thiết bị tồn kho = 0 vẫn trả ok=True
        for sku in ("EQ-004", "EQ-010"):
            res_zero = tools.check_inventory(sku)
            self.assertTrue(res_zero["ok"], f"{sku} phải trả ok=True dù available_qty=0")
            self.assertEqual(res_zero["data"]["items"][0]["available_qty"], 0)

        # Rỗng / sai kiểu / không tìm thấy trả ok=False kèm hint danh mục
        for bad_kw in ("", "   ", "khong ton tai xyz", 123):
            res = tools.check_inventory(bad_kw)  # type: ignore[arg-type]
            self.assertFalse(res["ok"])
            self.assertIn("Bàn tròn tiệc 1.6m", res["hint"])

    def test_corrupt_json_returns_tool_error(self) -> None:
        self.orders_file.write_text("{bad json", encoding="utf-8")
        res = tools.lookup_order(order_id="ORD-001")
        self.assertFalse(res["ok"])
        self.assertIn("error", res)
        self.assertIn("hint", res)

        self.inventory_file.unlink()
        res_inv = tools.check_inventory("loa")
        self.assertFalse(res_inv["ok"])
        self.assertIn("error", res_inv)
        self.assertIn("hint", res_inv)


class TestCreateTicketTool(_TempDataTestCase):
    """Nhóm 4: Kiểm tra create_ticket (mức tác dụng phụ 1)."""

    def test_create_ticket_sequential_ids_and_schema(self) -> None:
        r1 = tools.create_ticket(
            category="delivery_issue",
            summary="Xe giao trễ 30 phút",
            priority="high",
            order_id="ord-002",
            customer_name="Trần Quốc Bảo",
        )
        self.assertTrue(r1["ok"])
        t1 = r1["data"]["ticket"]
        self.assertEqual(t1["ticket_id"], "TKT-001")
        self.assertEqual(t1["order_id"], "ORD-002")
        self.assertEqual(t1["category"], "delivery_issue")
        self.assertEqual(t1["priority"], "high")
        self.assertEqual(t1["status"], "open")
        self.assertIn("created_at", t1)

        r2 = tools.create_ticket(
            category="new_rental",
            summary="Cần tư vấn thuê âm thanh ngoài trời",
            phone="+84 909-111-222",
        )
        self.assertTrue(r2["ok"])
        t2 = r2["data"]["ticket"]
        self.assertEqual(t2["ticket_id"], "TKT-002")
        self.assertEqual(t2["phone"], "0909111222")
        self.assertIsNone(t2["order_id"])
        self.assertEqual(t2["priority"], "normal")

        saved = self._read_json(self.tickets_file)
        self.assertEqual([t["ticket_id"] for t in saved], ["TKT-001", "TKT-002"])

    def test_create_ticket_validation_errors_do_not_write(self) -> None:
        invalid_calls = [
            {"category": "invalid_cat", "summary": "Test", "phone": "0909000111"},
            {"category": "complaint", "summary": "Test", "priority": "critical", "phone": "0909000111"},
            {"category": "complaint", "summary": "   ", "phone": "0909000111"},
            {"category": "other", "summary": "Thiếu định danh"},
            {"category": "other", "summary": "Mã đơn sai", "order_id": "ORD-999"},
            {"category": "other", "summary": "Phone rỗng", "phone": " - "},
        ]
        for kwargs in invalid_calls:
            res = tools.create_ticket(**kwargs)
            self.assertFalse(res["ok"], f"Expected failure for {kwargs}")
            self.assertIn("hint", res)

        self.assertEqual(self._read_json(self.tickets_file), [])


class TestProcessRefundOrCancelTool(_TempDataTestCase):
    """Nhóm 5: Kiểm tra process_refund_or_cancel (mức tác dụng phụ 3, fail-closed & rollback)."""

    def test_fail_closed_approval_gate(self) -> None:
        cases = [
            {},
            {"approved": False, "approval_ref": "APR-001"},
            {"approved": True, "approval_ref": None},
            {"approved": True, "approval_ref": "   "},
            {"approved": "yes", "approval_ref": "APR-001"},  # truthy non-bool phải bị chặn
        ]
        for gate_kwargs in cases:
            res = tools.process_refund_or_cancel(
                "ORD-004",
                "cancel",
                "Khách đổi ý",
                **gate_kwargs,  # type: ignore[arg-type]
            )
            self.assertFalse(res["ok"], f"Approval gate phải chặn {gate_kwargs}")
            self.assertIn("Approval Gate", res["error"])

        self.assertEqual(self._read_json(self.refunds_file), [])

    def test_invalid_status_transitions_blocked(self) -> None:
        for order_id in ("ORD-002", "ORD-003", "ORD-021", "ORD-022"):
            res = tools.process_refund_or_cancel(
                order_id,
                "cancel",
                "Thử hủy trạng thái cấm",
                approved=True,
                approval_ref="APR-STATUS",
            )
            self.assertFalse(res["ok"], f"Phải chặn hủy đơn {order_id}")
            self.assertIn("hint", res)

        self.assertEqual(self._read_json(self.refunds_file), [])

    def test_amount_and_action_boundaries(self) -> None:
        # ORD-007 confirmed, total_vnd = 9,150,000
        invalid_cases = [
            ("cancel", "Thử cancel có hoàn tiền", 1000),
            ("invalid_action", "Action sai", 0),
            ("refund_and_cancel", "   ", 1000),
            ("refund_and_cancel", "Thiếu số tiền", None),
            ("refund_and_cancel", "Số âm", -1),
            ("refund_and_cancel", "Vượt tổng đơn", 9150001),
            ("refund_and_cancel", "Kiểu bool", True),
            ("refund_and_cancel", "Kiểu float", 1000.5),
        ]
        for action, reason, amount in invalid_cases:
            res = tools.process_refund_or_cancel(
                "ORD-007",
                action,
                reason,
                refund_amount_vnd=amount,  # type: ignore[arg-type]
                approved=True,
                approval_ref="APR-BOUND",
            )
            self.assertFalse(res["ok"], f"Expected failure for {(action, reason, amount)}")

        self.assertEqual(self._read_json(self.refunds_file), [])

    def test_success_sync_two_files_and_double_refund_blocked(self) -> None:
        # 1) cancel pending order ORD-004 (default refund_amount_vnd=0)
        res_cancel = tools.process_refund_or_cancel(
            "ORD-004",
            "cancel",
            "Khách chưa cọc và hủy giữ chỗ",
            approved=True,
            approval_ref="APR-001",
        )
        self.assertTrue(res_cancel["ok"])
        self.assertEqual(res_cancel["data"]["refund"]["refund_id"], "REF-001")
        self.assertEqual(res_cancel["data"]["previous_status"], "pending")
        self.assertEqual(res_cancel["data"]["new_status"], "cancelled")
        self.assertEqual(res_cancel["data"]["refund"]["refund_amount_vnd"], 0)

        # 2) refund_and_cancel confirmed order ORD-007 (total=9,150,000, cọc 30% = 2,745,000)
        res_ref = tools.process_refund_or_cancel(
            "ORD-007",
            "refund_and_cancel",
            "Hủy trước >= 7 ngày",
            refund_amount_vnd=2745000,
            approved=True,
            approval_ref="APR-002",
        )
        self.assertTrue(res_ref["ok"])
        self.assertEqual(res_ref["data"]["refund"]["refund_id"], "REF-002")
        self.assertEqual(res_ref["data"]["previous_status"], "confirmed")
        self.assertEqual(res_ref["data"]["new_status"], "refunded")
        self.assertEqual(res_ref["data"]["refund"]["order_total_vnd"], 9150000)
        self.assertEqual(res_ref["data"]["refund"]["approval_ref"], "APR-002")

        # Verify sync across both files
        orders_by_id = {o["order_id"]: o for o in self._read_json(self.orders_file)}
        self.assertEqual(orders_by_id["ORD-004"]["status"], "cancelled")
        self.assertEqual(orders_by_id["ORD-007"]["status"], "refunded")

        refunds = self._read_json(self.refunds_file)
        self.assertEqual(len(refunds), 2)

        # 3) Double-refund check: even if order status were pending again, REFUNDS_FILE blocks it
        orders = self._read_json(self.orders_file)
        for o in orders:
            if o["order_id"] == "ORD-007":
                o["status"] = "confirmed"
        self.orders_file.write_text(json.dumps(orders, ensure_ascii=False, indent=2), encoding="utf-8")

        res_dup = tools.process_refund_or_cancel(
            "ORD-007",
            "refund_and_cancel",
            "Thử hoàn lần 2",
            refund_amount_vnd=100000,
            approved=True,
            approval_ref="APR-003",
        )
        self.assertFalse(res_dup["ok"])
        self.assertIn("double-refund", res_dup["error"].lower())
        self.assertEqual(len(self._read_json(self.refunds_file)), 2)

    def test_rollback_when_orders_write_fails(self) -> None:
        real_atomic_write = tools._atomic_write_json
        call_log: list[Path] = []

        def flaky_write(path: Path, data: object) -> None:
            call_log.append(path)
            if path == self.orders_file:
                raise OSError("Simulated disk failure on order.json")
            real_atomic_write(path, data)

        with mock.patch.object(tools, "_atomic_write_json", side_effect=flaky_write):
            res = tools.process_refund_or_cancel(
                "ORD-008",
                "refund_and_cancel",
                "Test rollback 2 file",
                refund_amount_vnd=5000000,
                approved=True,
                approval_ref="APR-ROLLBACK",
            )

        self.assertFalse(res["ok"])
        self.assertIn("rollback", res["error"].lower())
        self.assertEqual(call_log, [self.refunds_file, self.orders_file, self.refunds_file])
        self.assertEqual(self._read_json(self.refunds_file), [])
        orders_by_id = {o["order_id"]: o for o in self._read_json(self.orders_file)}
        self.assertEqual(orders_by_id["ORD-008"]["status"], "confirmed")


class TestRAGAndCitations(unittest.TestCase):
    """Nhóm 6: Kiểm tra search_policy, verify_citations và Recall@3."""

    def test_search_policy_contract_unaccented_and_boundaries(self) -> None:
        res = rag.search_policy("chính sách đặt cọc 50%", top_k=2)
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(len(res["data"]), 1)
        self.assertLessEqual(len(res["data"]), 2)
        for chunk in res["data"]:
            self.assertEqual(set(chunk.keys()), {"doc_id", "source", "content"})
            self.assertRegex(chunk["doc_id"], r"^doc#\d+$")

        # Truy vấn không dấu
        res_unacc = rag.search_policy("huy don truoc 5 ngay hoan coc", top_k=3)
        self.assertTrue(res_unacc["ok"])
        sources = [c["source"] for c in res_unacc["data"]]
        self.assertIn("chinh_sach_huy_doi_lich.md", sources)

        # Truy vấn không có kết quả
        res_none = rag.search_policy("zzzzqqqqxxxx123456")
        self.assertEqual(res_none, {"ok": True, "data": []})

        # Biên hợp lệ top_k=1, 10
        self.assertTrue(rag.search_policy("đặt cọc", top_k=1)["ok"])
        self.assertTrue(rag.search_policy("đặt cọc", top_k=10)["ok"])

        # Lỗi đầu vào
        for args in (("", 3), ("   ", 3), (123, 3), ("cọc", 0), ("cọc", 11), ("cọc", True), ("cọc", "3")):
            err_res = rag.search_policy(*args)  # type: ignore[arg-type]
            self.assertFalse(err_res["ok"], f"Expected failure for {args}")
            self.assertIn("hint", err_res)

        # Thư mục policy rỗng / không tồn tại
        with tempfile.TemporaryDirectory() as tmp:
            empty_dir = Path(tmp) / "empty_policies"
            empty_dir.mkdir()
            with mock.patch.object(rag, "POLICIES_DIR", empty_dir):
                self.assertFalse(rag.search_policy("cọc")["ok"])
            missing_dir = Path(tmp) / "missing_policies"
            with mock.patch.object(rag, "POLICIES_DIR", missing_dir):
                self.assertFalse(rag.search_policy("cọc")["ok"])

    def test_verify_citations_edge_cases(self) -> None:
        self.assertEqual(
            rag.verify_citations("Hoàn 100% cọc [doc#1].", ["doc#1", "doc#2"]),
            {"ok": True, "missing_or_invalid": []},
        )
        self.assertEqual(
            rag.verify_citations("Xem [DOC#1, doc#2] và doc#1.", ["doc#1", "doc#2"]),
            {"ok": True, "missing_or_invalid": []},
        )
        # ID giả & trùng -> khử trùng giữ thứ tự
        self.assertEqual(
            rag.verify_citations("Theo [doc#1, doc#99, doc#5, doc#99].", ["doc#1"]),
            {"ok": False, "missing_or_invalid": ["doc#99", "doc#5"]},
        )
        self.assertEqual(
            rag.verify_citations("Câu trả lời không có nguồn.", ["doc#1"]),
            {"ok": False, "missing_or_invalid": ["NO_CITATION"]},
        )
        for bad_answer in ("", "   ", None, 42):
            self.assertEqual(
                rag.verify_citations(bad_answer, ["doc#1"]),  # type: ignore[arg-type]
                {"ok": False, "missing_or_invalid": ["INVALID_ANSWER"]},
            )
        # valid_doc_ids rỗng hoặc chứa phần tử sai kiểu
        self.assertEqual(
            rag.verify_citations("Theo doc#1.", []),
            {"ok": False, "missing_or_invalid": ["doc#1"]},
        )
        self.assertEqual(
            rag.verify_citations("Theo doc#2.", [None, 123, "bad-id", " DOC#2 "]),  # type: ignore[list-item]
            {"ok": True, "missing_or_invalid": []},
        )

    def test_recall_at_3_meets_threshold(self) -> None:
        report = rag.evaluate_recall(GOLDEN_FILE, top_k=3)
        self.assertEqual(report["total_cases"], 8)
        self.assertGreaterEqual(report["recall_at_k"], 0.75)
        self.assertTrue(report["passed_threshold"])


class TestSkillPolicyConsistency(unittest.TestCase):
    """Nhóm 7: Kiểm tra tính nhất quán giữa skills/SKILL.md và data/policies/*.md."""

    def test_skill_references_tools_milestones_and_approval_gate(self) -> None:
        self.assertTrue(SKILL_FILE.exists())
        skill_text = SKILL_FILE.read_text(encoding="utf-8")

        for tool_name in tools.TOOLS:
            self.assertIn(tool_name, skill_text, f"SKILL.md phải nhắc tới tool '{tool_name}'")

        required_tokens = ("7 ngày", "3–6 ngày", "72 giờ", "30%", "50%", "100%", "3–7 ngày làm việc", "interrupt()")
        for token in required_tokens:
            self.assertIn(token, skill_text, f"SKILL.md thiếu mốc quy định '{token}'")

        deposit_policy = (POLICIES_DIR / "chinh_sach_dat_coc.md").read_text(encoding="utf-8")
        cancel_policy = (POLICIES_DIR / "chinh_sach_huy_doi_lich.md").read_text(encoding="utf-8")
        faq_policy = (POLICIES_DIR / "faq_thanh_toan_hoa_don.md").read_text(encoding="utf-8")

        self.assertIn("30%", deposit_policy)
        self.assertIn("50%", deposit_policy)
        self.assertIn("7 ngày", cancel_policy)
        self.assertIn("3–6 ngày", cancel_policy)
        self.assertIn("72 giờ", cancel_policy)
        self.assertIn("100%", cancel_policy)
        self.assertIn("3–7 ngày làm việc", cancel_policy)
        self.assertIn("3–7 ngày làm việc", faq_policy)


class TestMCPServer(_TempDataTestCase):
    """Nhóm 8: Kiểm tra giao thức & phân quyền bảo mật của src/mcp_server.py."""

    def test_initialize_ping_notification_and_unknown_method(self) -> None:
        init_resp = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": mcp_server.MCP_PROTOCOL_VERSION},
            }
        )
        self.assertIsNotNone(init_resp)
        assert init_resp is not None
        self.assertEqual(init_resp["jsonrpc"], "2.0")
        self.assertEqual(init_resp["id"], 1)
        self.assertEqual(init_resp["result"]["protocolVersion"], mcp_server.MCP_PROTOCOL_VERSION)
        self.assertIn("tools", init_resp["result"]["capabilities"])
        self.assertIn("name", init_resp["result"]["serverInfo"])

        # Notification không trả response
        notif_resp = mcp_server.handle_request(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        self.assertIsNone(notif_resp)

        ping_resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(ping_resp, {"jsonrpc": "2.0", "id": 2, "result": {}})

        unknown_resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 3, "method": "unknown/op"})
        self.assertEqual(unknown_resp["error"]["code"], -32601)

    def test_tools_list_permission_levels_and_refund_never_exposed(self) -> None:
        lvl0_resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
        lvl0_names = {t["name"] for t in lvl0_resp["result"]["tools"]}
        self.assertEqual(lvl0_names, {"lookup_order", "check_inventory", "search_policy"})

        lvl1_resp = mcp_server.handle_request(
            {"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
            allowed_max_level=1,
        )
        lvl1_names = {t["name"] for t in lvl1_resp["result"]["tools"]}
        self.assertEqual(lvl1_names, {"lookup_order", "check_inventory", "search_policy", "create_ticket"})
        self.assertNotIn("process_refund_or_cancel", lvl1_names)

        with self.assertRaises(ValueError):
            mcp_server.MCPServer(allowed_max_level=3)
        with self.assertRaises(ValueError):
            mcp_server.MCPServer(allowed_max_level=True)  # type: ignore[arg-type]

    def test_tools_call_success_error_and_security_blocks(self) -> None:
        # Thành công: lookup_order
        ok_resp = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {"name": "lookup_order", "arguments": {"order_id": "ORD-001"}},
            }
        )
        self.assertFalse(ok_resp["result"]["isError"])
        ok_payload = json.loads(ok_resp["result"]["content"][0]["text"])
        self.assertTrue(ok_payload["ok"])
        self.assertEqual(ok_payload["data"]["orders"][0]["order_id"], "ORD-001")

        # Lỗi nghiệp vụ: không tìm thấy -> isError: True
        not_found_resp = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {"name": "lookup_order", "arguments": {"order_id": "ORD-999"}},
            }
        )
        self.assertTrue(not_found_resp["result"]["isError"])
        nf_payload = json.loads(not_found_resp["result"]["content"][0]["text"])
        self.assertFalse(nf_payload["ok"])
        self.assertIn("hint", nf_payload)

        # Chặn process_refund_or_cancel ở cả level 0 và level 1 (kể cả cố nhét approved=True)
        for level in (0, 1):
            blocked = mcp_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 22 + level,
                    "method": "tools/call",
                    "params": {
                        "name": "process_refund_or_cancel",
                        "arguments": {
                            "order_id": "ORD-004",
                            "action": "cancel",
                            "reason": "Thử bypass qua MCP",
                            "approved": True,
                            "approval_ref": "FAKE",
                        },
                    },
                },
                allowed_max_level=level,
            )
            self.assertTrue(blocked["result"]["isError"])
            b_payload = json.loads(blocked["result"]["content"][0]["text"])
            self.assertFalse(b_payload["ok"])
        self.assertEqual(self._read_json(self.refunds_file), [])

        # create_ticket bị chặn ở level 0 nhưng chạy được ở level 1
        tkt_blocked = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 24,
                "method": "tools/call",
                "params": {
                    "name": "create_ticket",
                    "arguments": {"category": "other", "summary": "Test", "phone": "0909123456"},
                },
            },
            allowed_max_level=0,
        )
        self.assertTrue(tkt_blocked["result"]["isError"])
        self.assertEqual(self._read_json(self.tickets_file), [])

        tkt_ok = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 25,
                "method": "tools/call",
                "params": {
                    "name": "create_ticket",
                    "arguments": {"category": "other", "summary": "Test MCP lvl1", "phone": "0909123456"},
                },
            },
            allowed_max_level=1,
        )
        self.assertFalse(tkt_ok["result"]["isError"])
        tkt_payload = json.loads(tkt_ok["result"]["content"][0]["text"])
        self.assertEqual(tkt_payload["data"]["ticket"]["ticket_id"], "TKT-001")

        # Chặn truyền tham số nội bộ approved trên tool hợp lệ
        sneaky = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 26,
                "method": "tools/call",
                "params": {
                    "name": "lookup_order",
                    "arguments": {"order_id": "ORD-001", "approved": True},
                },
            }
        )
        self.assertTrue(sneaky["result"]["isError"])

        # Sai params JSON-RPC -> error -32602
        bad_params = mcp_server.handle_request(
            {"jsonrpc": "2.0", "id": 27, "method": "tools/call", "params": {"arguments": {}}}
        )
        self.assertEqual(bad_params["error"]["code"], -32602)

    def test_stdio_transport_clean_json_lines(self) -> None:
        in_buf = io.StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + "{invalid-json\n"
        )
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        rc = mcp_server.serve_stdio(allowed_max_level=0, stdin=in_buf, stdout=out_buf, stderr=err_buf)
        self.assertEqual(rc, 0)
        lines = [ln for ln in out_buf.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0]), {"jsonrpc": "2.0", "id": 1, "result": {}})
        self.assertEqual(json.loads(lines[1])["error"]["code"], -32700)
        self.assertIn("[mcp_server]", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
