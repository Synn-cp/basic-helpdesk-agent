"""Bộ công cụ (Tools) chuẩn hóa cho Helpdesk Agent — Viet Eventory.

Tuân thủ Tool Contract:
- Thành công: {"ok": True, "data": ...}
- Thất bại / lỗi / bị chặn: {"ok": False, "error": ..., "hint": ...}

Phân tầng tác dụng phụ:
- Mức 0 (chỉ đọc): lookup_order, check_inventory, search_policy
- Mức 1 (ghi hoàn tác được): create_ticket
- Mức 3 (ghi tài chính, bắt buộc Approval Gate): process_refund_or_cancel
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

from src.rag import normalize_text, search_policy

DATA_DIR: Path = Path(__file__).resolve().parent.parent / "data"
ORDERS_FILE: Path = DATA_DIR / "order.json"
INVENTORY_FILE: Path = DATA_DIR / "inventory.json"
TICKETS_FILE: Path = DATA_DIR / "tickets.json"
REFUNDS_FILE: Path = DATA_DIR / "refunds.json"

VALID_TICKET_CATEGORIES: tuple[str, ...] = (
    "technical_issue",
    "new_rental",
    "delivery_issue",
    "complaint",
    "other",
)
VALID_TICKET_PRIORITIES: tuple[str, ...] = ("low", "normal", "high", "urgent")
VALID_REFUND_ACTIONS: tuple[str, ...] = ("cancel", "refund_and_cancel")
CANCELLABLE_STATUSES: tuple[str, ...] = ("pending", "confirmed")

_PHONE_STRIP_RE = re.compile(r"[\s\-().]+")


def _ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def _err(error: str, hint: str) -> dict[str, Any]:
    return {"ok": False, "error": error, "hint": hint}


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _normalize_phone(phone: str) -> str:
    """Chuẩn hóa SĐT: bỏ khoảng trắng/gạch ngang/dấu chấm/ngoặc và đổi tiền tố +84 -> 0."""
    cleaned = _PHONE_STRIP_RE.sub("", phone.strip())
    if cleaned.startswith("+84"):
        cleaned = "0" + cleaned[3:]
    return cleaned


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _load_json(path: Path) -> list[dict[str, Any]]:
    """Đọc file JSON và đảm bảo dữ liệu gốc là list."""
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError(f"Dữ liệu trong '{path.name}' phải là mảng JSON.")
    return data


def _atomic_write_json(path: Path, data: Any) -> None:
    """Ghi file JSON nguyên tử (file tạm cùng thư mục + flush/fsync + os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(serialized)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _next_sequential_id(records: list[dict[str, Any]], key: str, prefix: str) -> str:
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    max_num = 0
    for rec in records:
        if isinstance(rec, dict):
            raw_id = rec.get(key)
            if isinstance(raw_id, str):
                match = pattern.match(raw_id.strip().upper())
                if match:
                    max_num = max(max_num, int(match.group(1)))
    return f"{prefix}-{max_num + 1:03d}"


def _catalog_hint(inventory: list[dict[str, Any]]) -> str:
    names = [str(item["name"]) for item in inventory if isinstance(item, dict) and item.get("name")]
    if not names:
        return "Thử lại với mã SKU (vd: EQ-001) hoặc kiểm tra dữ liệu danh mục thiết bị."
    return "Danh mục thiết bị hiện có: " + ", ".join(names) + "."


def lookup_order(
    order_id: str | None = None,
    phone: str | None = None,
) -> dict[str, Any]:
    """Tra cứu đơn thuê thiết bị theo mã đơn (order_id) và/hoặc số điện thoại (phone).

    Khi truyền cả order_id và phone, hệ thống bắt buộc khớp ĐỒNG THỜI cả hai (AND).
    """
    if order_id is not None and not isinstance(order_id, str):
        return _err(
            "Tham số order_id phải là chuỗi ký tự.",
            "Truyền mã đơn dạng chuỗi (vd: 'ORD-001') hoặc bỏ qua tham số này.",
        )
    if phone is not None and not isinstance(phone, str):
        return _err(
            "Tham số phone phải là chuỗi ký tự.",
            "Truyền số điện thoại dạng chuỗi (vd: '0909123456') hoặc bỏ qua tham số này.",
        )

    norm_order_id: str | None = None
    if order_id is not None:
        cleaned_id = order_id.strip().upper()
        if not cleaned_id:
            return _err(
                "Tham số order_id không được để rỗng.",
                "Truyền mã đơn hợp lệ (vd: 'ORD-001') hoặc bỏ qua tham số order_id nếu chỉ tra theo SĐT.",
            )
        norm_order_id = cleaned_id

    norm_phone: str | None = None
    if phone is not None:
        cleaned_phone = _normalize_phone(phone)
        if not cleaned_phone:
            return _err(
                "Tham số phone không được để rỗng.",
                "Truyền số điện thoại hợp lệ (vd: '0909123456') hoặc bỏ qua tham số phone nếu chỉ tra theo mã đơn.",
            )
        norm_phone = cleaned_phone

    if norm_order_id is None and norm_phone is None:
        return _err(
            "Cần cung cấp ít nhất mã đơn hàng (order_id) hoặc số điện thoại (phone).",
            "Hãy hỏi khách hàng cung cấp order_id (vd: ORD-001) hoặc số điện thoại đặt hàng rồi gọi lại.",
        )

    try:
        orders = _load_json(ORDERS_FILE)
    except (OSError, json.JSONDecodeError, ValueError):
        return _err(
            "Không thể đọc dữ liệu đơn hàng do lỗi hệ thống tệp.",
            "Kiểm tra tệp dữ liệu đơn hàng và thử lại sau.",
        )

    matched: list[dict[str, Any]] = []
    for order in orders:
        if not isinstance(order, dict):
            continue
        item_id = str(order.get("order_id", "")).strip().upper()
        item_phone = _normalize_phone(str(order.get("phone", "")))
        id_ok = (norm_order_id is None) or (item_id == norm_order_id)
        phone_ok = (norm_phone is None) or (item_phone == norm_phone)
        if id_ok and phone_ok:
            matched.append(order)

    if not matched:
        return _err(
            "Không tìm thấy đơn hàng khớp với thông tin đã cung cấp.",
            (
                "Kiểm tra lại mã đơn hàng (vd: ORD-001) và số điện thoại đặt hàng; "
                "lưu ý khi truyền cả hai tham số thì phải khớp cùng một đơn hàng."
            ),
        )

    return _ok({"orders": matched, "count": len(matched)})


def check_inventory(keyword: str) -> dict[str, Any]:
    """Kiểm tra tồn kho, giá thuê và tình trạng thiết bị theo tên (có/không dấu) hoặc mã SKU."""
    try:
        inventory = _load_json(INVENTORY_FILE)
    except (OSError, json.JSONDecodeError, ValueError):
        return _err(
            "Không thể đọc dữ liệu tồn kho do lỗi hệ thống tệp.",
            "Kiểm tra tệp dữ liệu tồn kho và thử lại sau.",
        )

    if not isinstance(keyword, str):
        return _err(
            "Từ khóa tra cứu tồn kho (keyword) phải là chuỗi ký tự.",
            _catalog_hint(inventory),
        )

    norm_query = normalize_text(keyword)
    if not norm_query:
        return _err(
            "Vui lòng cung cấp tên hoặc mã SKU thiết bị cần kiểm tra tồn kho.",
            _catalog_hint(inventory),
        )

    matched = [
        item
        for item in inventory
        if isinstance(item, dict)
        and (
            norm_query in normalize_text(str(item.get("name", "")))
            or norm_query in normalize_text(str(item.get("sku", "")))
        )
    ]

    if not matched:
        return _err(
            f"Không tìm thấy thiết bị nào khớp với từ khóa '{keyword.strip()}'.",
            _catalog_hint(inventory),
        )

    return _ok({"items": matched, "count": len(matched)})


def create_ticket(
    category: str,
    summary: str,
    priority: str = "normal",
    order_id: str | None = None,
    phone: str | None = None,
    customer_name: str | None = None,
) -> dict[str, Any]:
    """Tạo phiếu hỗ trợ (ticket) ghi nhận sự cố, yêu cầu thuê mới, khiếu nại hoặc ca chuyển cấp."""
    if not isinstance(category, str) or category.strip().lower() not in VALID_TICKET_CATEGORIES:
        return _err(
            f"Phân loại ticket (category) không hợp lệ: {category!r}.",
            f"Chỉ chấp nhận một trong các giá trị: {', '.join(VALID_TICKET_CATEGORIES)}.",
        )
    norm_category = category.strip().lower()

    if not isinstance(priority, str) or priority.strip().lower() not in VALID_TICKET_PRIORITIES:
        return _err(
            f"Mức độ ưu tiên (priority) không hợp lệ: {priority!r}.",
            f"Chỉ chấp nhận một trong các giá trị: {', '.join(VALID_TICKET_PRIORITIES)}.",
        )
    norm_priority = priority.strip().lower()

    if not isinstance(summary, str) or not summary.strip():
        return _err(
            "Nội dung tóm tắt (summary) không được để rỗng.",
            "Mô tả ngắn gọn vấn đề hoặc yêu cầu cần bộ phận hỗ trợ xử lý.",
        )
    norm_summary = summary.strip()

    norm_order_id: str | None = None
    if order_id is not None:
        if not isinstance(order_id, str) or not order_id.strip():
            return _err(
                "Tham số order_id phải là chuỗi không rỗng khi được cung cấp.",
                "Truyền mã đơn hợp lệ (vd: 'ORD-001') hoặc bỏ qua order_id nếu không gắn với đơn cũ.",
            )
        norm_order_id = order_id.strip().upper()

    norm_phone: str | None = None
    if phone is not None:
        if not isinstance(phone, str):
            return _err(
                "Tham số phone phải là chuỗi ký tự khi được cung cấp.",
                "Truyền số điện thoại hợp lệ (vd: '0909123456') hoặc bỏ qua phone.",
            )
        cleaned_phone = _normalize_phone(phone)
        if not cleaned_phone:
            return _err(
                "Tham số phone không được để rỗng khi được cung cấp.",
                "Truyền số điện thoại hợp lệ (vd: '0909123456') hoặc bỏ qua phone.",
            )
        norm_phone = cleaned_phone

    norm_customer_name: str | None = None
    if customer_name is not None:
        if not isinstance(customer_name, str) or not customer_name.strip():
            return _err(
                "Tham số customer_name phải là chuỗi không rỗng khi được cung cấp.",
                "Truyền tên khách hàng hoặc bỏ qua tham số customer_name.",
            )
        norm_customer_name = customer_name.strip()

    if norm_order_id is None and norm_phone is None:
        return _err(
            "Cần cung cấp ít nhất order_id hoặc phone để tạo phiếu hỗ trợ.",
            "Hỏi khách hàng mã đơn hàng hoặc số điện thoại liên hệ trước khi gọi create_ticket.",
        )

    if norm_order_id is not None:
        try:
            orders = _load_json(ORDERS_FILE)
        except (OSError, json.JSONDecodeError, ValueError):
            return _err(
                "Không thể kiểm tra mã đơn hàng do lỗi hệ thống tệp.",
                "Thử lại sau hoặc kiểm tra tệp dữ liệu đơn hàng.",
            )
        exists = any(
            isinstance(order, dict) and str(order.get("order_id", "")).strip().upper() == norm_order_id
            for order in orders
        )
        if not exists:
            return _err(
                f"Không tìm thấy đơn hàng '{norm_order_id}' trong hệ thống.",
                "Kiểm tra lại mã đơn bằng lookup_order, hoặc bỏ qua order_id và chỉ truyền phone liên hệ.",
            )

    try:
        tickets = _load_json(TICKETS_FILE)
    except (OSError, json.JSONDecodeError, ValueError):
        return _err(
            "Không thể đọc sổ phiếu hỗ trợ (tickets.json).",
            "Kiểm tra tệp dữ liệu tickets.json trước khi tạo phiếu mới.",
        )

    ticket_id = _next_sequential_id(tickets, "ticket_id", "TKT")
    ticket = {
        "ticket_id": ticket_id,
        "created_at": _now_iso(),
        "category": norm_category,
        "priority": norm_priority,
        "summary": norm_summary,
        "order_id": norm_order_id,
        "phone": norm_phone,
        "customer_name": norm_customer_name,
        "status": "open",
    }

    updated_tickets = [*tickets, ticket]
    try:
        _atomic_write_json(TICKETS_FILE, updated_tickets)
    except OSError:
        return _err(
            "Không thể lưu phiếu hỗ trợ do lỗi ghi tệp.",
            "Kiểm tra quyền ghi thư mục data/ và thử lại.",
        )

    return _ok({"ticket": ticket})


def process_refund_or_cancel(
    order_id: str,
    action: str,
    reason: str,
    refund_amount_vnd: int | None = None,
    *,
    approved: bool = False,
    approval_ref: str | None = None,
) -> dict[str, Any]:
    """Thực thi hủy đơn và/hoặc ghi nhận hoàn tiền (mức tác dụng phụ 3 — fail-closed).

    BẮT BUỘC truyền keyword-only approved=True và approval_ref không rỗng từ Approval Gate.
    """
    # 1. Fail-closed Approval Gate (chặn tuyệt đối nếu chưa duyệt)
    if approved is not True or not isinstance(approval_ref, str) or not approval_ref.strip():
        return _err(
            "Chưa có phê duyệt của con người (Approval Gate).",
            "Chỉ thực thi sau khi workflow của TV1 hoàn tất interrupt() và truyền approved=True kèm approval_ref.",
        )
    norm_approval_ref = approval_ref.strip()

    # 2. Validate tham số cơ bản
    if not isinstance(order_id, str) or not order_id.strip():
        return _err(
            "Tham số order_id phải là chuỗi không rỗng.",
            "Truyền mã đơn hợp lệ (vd: 'ORD-004').",
        )
    norm_order_id = order_id.strip().upper()

    if not isinstance(action, str) or action.strip().lower() not in VALID_REFUND_ACTIONS:
        return _err(
            f"Hành động (action) không hợp lệ: {action!r}.",
            f"Chỉ chấp nhận một trong các giá trị: {', '.join(VALID_REFUND_ACTIONS)}.",
        )
    norm_action = action.strip().lower()

    if not isinstance(reason, str) or not reason.strip():
        return _err(
            "Lý do hủy/hoàn tiền (reason) không được để rỗng.",
            "Ghi rõ lý do khách hàng yêu cầu hủy đơn hoặc hoàn tiền để lưu vết kiểm toán.",
        )
    norm_reason = reason.strip()

    if norm_action == "cancel":
        if refund_amount_vnd is None:
            amount = 0
        elif _is_strict_int(refund_amount_vnd) and refund_amount_vnd == 0:
            amount = 0
        else:
            return _err(
                "Hành động 'cancel' chỉ chấp nhận refund_amount_vnd bằng 0 (hoặc None).",
                "Nếu cần hoàn tiền, dùng action='refund_and_cancel' kèm refund_amount_vnd hợp lệ.",
            )
    else:  # refund_and_cancel
        if not _is_strict_int(refund_amount_vnd) or refund_amount_vnd < 0:
            return _err(
                "Tham số refund_amount_vnd cho 'refund_and_cancel' phải là số nguyên >= 0.",
                "Truyền số tiền hoàn nguyên (VNĐ, không dùng kiểu bool/float) trong khoảng 0 đến total_vnd.",
            )
        amount = refund_amount_vnd

    # 3. Đọc dữ liệu đơn hàng & sổ hoàn tiền
    try:
        orders = _load_json(ORDERS_FILE)
    except (OSError, json.JSONDecodeError, ValueError):
        return _err(
            "Không thể đọc dữ liệu đơn hàng do lỗi hệ thống tệp.",
            "Kiểm tra tệp dữ liệu order.json và thử lại.",
        )

    try:
        refunds = _load_json(REFUNDS_FILE)
    except (OSError, json.JSONDecodeError, ValueError):
        return _err(
            "Không thể đọc sổ hoàn tiền (refunds.json).",
            "Kiểm tra tệp dữ liệu refunds.json trước khi thực thi.",
        )

    target_idx: int | None = None
    target_order: dict[str, Any] | None = None
    for idx, order in enumerate(orders):
        if isinstance(order, dict) and str(order.get("order_id", "")).strip().upper() == norm_order_id:
            target_idx = idx
            target_order = order
            break

    if target_idx is None or target_order is None:
        return _err(
            f"Không tìm thấy đơn hàng '{norm_order_id}'.",
            "Tra cứu lại mã đơn qua lookup_order trước khi thực thi hủy hoặc hoàn tiền.",
        )

    previous_status = str(target_order.get("status", "")).strip().lower()
    if previous_status == "delivering":
        return _err(
            f"Đơn hàng '{norm_order_id}' đang ở trạng thái 'delivering', không thể hủy/hoàn tự động.",
            "Sử dụng create_ticket (category='delivery_issue' hoặc 'complaint') để bộ phận vận hành xử lý.",
        )
    if previous_status == "completed":
        return _err(
            f"Đơn hàng '{norm_order_id}' đã hoàn tất ('completed'), không thể hủy hoặc hoàn cọc.",
            "Sử dụng create_ticket để hỗ trợ hậu mãi, hóa đơn VAT hoặc phản ánh chất lượng.",
        )
    if previous_status in ("cancelled", "refunded"):
        return _err(
            f"Đơn hàng '{norm_order_id}' đã ở trạng thái '{previous_status}', không thể xử lý lặp lại.",
            "Thông báo trạng thái hiện tại cho khách hàng (đảm bảo idempotency).",
        )
    if previous_status not in CANCELLABLE_STATUSES:
        return _err(
            f"Trạng thái '{previous_status}' của đơn '{norm_order_id}' không cho phép hủy/hoàn tự động.",
            "Sử dụng create_ticket để bộ phận vận hành kiểm tra thủ công.",
        )

    order_total_vnd = target_order.get("total_vnd")
    if not _is_strict_int(order_total_vnd) or order_total_vnd < 0:
        return _err(
            f"Giá trị total_vnd của đơn '{norm_order_id}' không hợp lệ.",
            "Chuyển trường hợp này sang create_ticket để kế toán kiểm tra dữ liệu đơn.",
        )
    if amount > order_total_vnd:
        return _err(
            f"Số tiền hoàn ({amount} VNĐ) vượt quá tổng giá trị đơn ({order_total_vnd} VNĐ).",
            f"Chỉ truyền refund_amount_vnd trong khoảng 0 đến {order_total_vnd}.",
        )

    # 4. Chống double-refund trong REFUNDS_FILE
    already_refunded = any(
        isinstance(rec, dict) and str(rec.get("order_id", "")).strip().upper() == norm_order_id
        for rec in refunds
    )
    if already_refunded:
        return _err(
            f"Đơn hàng '{norm_order_id}' đã có bản ghi hủy/hoàn tiền trong refunds.json (chống double-refund).",
            "Không thực thi lại giao dịch tài chính; kiểm tra sổ hoàn tiền hoặc tạo ticket nếu cần đối soát.",
        )

    # 5. Ghi atomic 2 bước kèm rollback nếu bước 2 lỗi
    new_status = "cancelled" if norm_action == "cancel" else "refunded"
    refund_id = _next_sequential_id(refunds, "refund_id", "REF")
    refund_record = {
        "refund_id": refund_id,
        "created_at": _now_iso(),
        "order_id": norm_order_id,
        "action": norm_action,
        "previous_status": previous_status,
        "new_status": new_status,
        "order_total_vnd": order_total_vnd,
        "refund_amount_vnd": amount,
        "reason": norm_reason,
        "approval_ref": norm_approval_ref,
        "status": "processed",
    }

    updated_refunds = [*refunds, refund_record]
    updated_orders = copy.deepcopy(orders)
    updated_orders[target_idx]["status"] = new_status

    try:
        _atomic_write_json(REFUNDS_FILE, updated_refunds)
    except OSError:
        return _err(
            "Không thể ghi sổ hoàn tiền (refunds.json); chưa thay đổi trạng thái đơn hàng.",
            "Kiểm tra quyền ghi thư mục data/ và thử lại.",
        )

    try:
        _atomic_write_json(ORDERS_FILE, updated_orders)
    except Exception:
        rollback_ok = True
        try:
            _atomic_write_json(REFUNDS_FILE, refunds)
        except Exception:
            rollback_ok = False
        if rollback_ok:
            return _err(
                "Lỗi khi cập nhật trạng thái đơn hàng (order.json); đã rollback sổ hoàn tiền (refunds.json).",
                "Dữ liệu hai tệp vẫn đồng bộ như cũ. Kiểm tra hệ thống tệp trước khi thử lại.",
            )
        return _err(
            "Lỗi khi cập nhật order.json và rollback refunds.json cũng thất bại.",
            "CẦN KIỂM TRA THỦ CÔNG: đối soát bản ghi hoàn tiền cuối cùng với trạng thái đơn hàng ngay.",
        )

    return _ok(
        {
            "refund": refund_record,
            "order_id": norm_order_id,
            "previous_status": previous_status,
            "new_status": new_status,
        }
    )


# Bảng đăng ký tool để Harness kiểm soát quyền thực thi (whitelist)
TOOLS: dict[str, Any] = {
    "lookup_order": lookup_order,
    "check_inventory": check_inventory,
    "search_policy": search_policy,
    "create_ticket": create_ticket,
    "process_refund_or_cancel": process_refund_or_cancel,
}

# Bảng metadata phân tầng tác dụng phụ & yêu cầu phê duyệt
TOOL_METADATA: dict[str, dict[str, Any]] = {
    "lookup_order": {
        "side_effect_level": 0,
        "requires_approval": False,
        "description": "Chỉ đọc dữ liệu đơn hàng theo mã đơn và/hoặc số điện thoại.",
        "audit_required": False,
    },
    "check_inventory": {
        "side_effect_level": 0,
        "requires_approval": False,
        "description": "Chỉ đọc dữ liệu tồn kho và giá thuê thiết bị.",
        "audit_required": False,
    },
    "search_policy": {
        "side_effect_level": 0,
        "requires_approval": False,
        "description": "Chỉ đọc và tìm kiếm tài liệu chính sách/FAQ kèm doc_id.",
        "audit_required": False,
    },
    "create_ticket": {
        "side_effect_level": 1,
        "requires_approval": False,
        "description": "Ghi thêm phiếu hỗ trợ mới vào data/tickets.json (hoàn tác được).",
        "audit_required": True,
    },
    "process_refund_or_cancel": {
        "side_effect_level": 3,
        "requires_approval": True,
        "description": "Ghi tài chính vào data/refunds.json và cập nhật trạng thái đơn trong data/order.json; bắt buộc Approval Gate.",
        "audit_required": True,
    },
}

# Tool schemas theo chuẩn OpenAI Function Calling (4 thành phần Tool Contract, không top-level anyOf)
TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "lookup_order",
            "description": (
                "Tra cứu thông tin đơn thuê thiết bị của Viet Eventory theo order_id và/hoặc phone. "
                "Dùng khi cần xác minh trạng thái, ngày sự kiện, thiết bị và tổng tiền đơn hàng. "
                "Không dùng để kiểm tra tồn kho chung hoặc tìm chính sách. "
                "Tác dụng phụ mức 0 (chỉ đọc, không cần phê duyệt); nếu truyền cả order_id và phone phải khớp đồng thời (AND). "
                "Trả về {'ok': True, 'data': {'orders': [...], 'count': int}} hoặc {'ok': False, 'error': '...', 'hint': '...'}."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "Mã đơn hàng, ví dụ: 'ORD-001' (không bắt buộc nếu có phone).",
                    },
                    "phone": {
                        "type": "string",
                        "description": "Số điện thoại đặt hàng, hỗ trợ định dạng '+84' hoặc dấu gạch ngang (vd: '0909123456').",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_inventory",
            "description": (
                "Kiểm tra tồn kho, giá thuê và tình trạng thiết bị sự kiện theo tên (có dấu hoặc không dấu) hoặc mã SKU. "
                "Dùng khi khách hỏi còn hàng không, giá thuê, hoặc kiểm tra thiết bị trước khi đổi lịch. "
                "Không dùng để tra cứu trạng thái đơn đã đặt hoặc chính sách công ty. "
                "Tác dụng phụ mức 0 (chỉ đọc, không cần phê duyệt); thiết bị hết hàng (available_qty=0) vẫn trả ok=True. "
                "Trả về {'ok': True, 'data': {'items': [...], 'count': int}} hoặc {'ok': False, 'error': '...', 'hint': '...'}."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "Tên thiết bị (có/không dấu) hoặc mã SKU, ví dụ: 'bàn tròn', 'ban tron', 'EQ-001'.",
                    },
                },
                "required": ["keyword"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_policy",
            "description": (
                "Tìm kiếm điều khoản chính sách và FAQ chính thức của Viet Eventory bằng Okapi BM25 tiếng Việt kèm mã doc_id. "
                "Dùng khi khách hỏi về đặt cọc, hủy đơn, đổi lịch, hoàn tiền, vận chuyển, đền bù, gia hạn, xử lý sự cố, VAT hoặc bảo mật. "
                "Không dùng để tra đơn hàng cụ thể hoặc số lượng tồn kho động. "
                "Tác dụng phụ mức 0 (chỉ đọc, không cần phê duyệt). "
                "Trả về {'ok': True, 'data': [{'doc_id': 'doc#N', 'source': 'file.md', 'content': '...'}]} hoặc {'ok': False, 'error': '...', 'hint': '...'}."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Câu hỏi hoặc từ khóa chính sách bằng tiếng Việt (có hoặc không dấu).",
                    },
                    "top_k": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "default": 3,
                        "description": "Số đoạn chính sách liên quan nhất cần trả về (1 đến 10, mặc định 3).",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_ticket",
            "description": (
                "Tạo phiếu hỗ trợ khách hàng (ticket) mới khi cần bộ phận kỹ thuật, vận hành, kế toán hoặc quản lý xử lý. "
                "Dùng cho sự cố sự kiện, yêu cầu thuê mới, đơn đang giao/đã hoàn tất cần hỗ trợ, khiếu nại, bất khả kháng hoặc khi hủy/hoàn vượt thẩm quyền. "
                "Không dùng để tự hủy đơn hoặc hoàn tiền thay cho process_refund_or_cancel. "
                "Tác dụng phụ mức 1 (ghi thêm vào data/tickets.json, không cần phê duyệt tài chính); bắt buộc có ít nhất order_id hoặc phone. "
                "Trả về {'ok': True, 'data': {'ticket': {...}}} hoặc {'ok': False, 'error': '...', 'hint': '...'}."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": list(VALID_TICKET_CATEGORIES),
                        "description": "Nhóm vấn đề cần tạo phiếu hỗ trợ.",
                    },
                    "summary": {
                        "type": "string",
                        "description": "Tóm tắt ngắn gọn, rõ ràng yêu cầu hoặc sự cố của khách hàng.",
                    },
                    "priority": {
                        "type": "string",
                        "enum": list(VALID_TICKET_PRIORITIES),
                        "default": "normal",
                        "description": "Mức độ ưu tiên xử lý (mặc định 'normal').",
                    },
                    "order_id": {
                        "type": "string",
                        "description": "Mã đơn hàng liên quan nếu có (vd: 'ORD-001'); sẽ được kiểm tra tồn tại.",
                    },
                    "phone": {
                        "type": "string",
                        "description": "Số điện thoại liên hệ của khách hàng (bắt buộc nếu không có order_id).",
                    },
                    "customer_name": {
                        "type": "string",
                        "description": "Tên khách hàng nếu đã biết.",
                    },
                },
                "required": ["category", "summary"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "process_refund_or_cancel",
            "description": (
                "Đề xuất hoặc thực thi hủy đơn và/hoặc ghi nhận hoàn tiền cho đơn hàng ở trạng thái pending hoặc confirmed. "
                "Dùng sau khi đã xác minh đơn qua lookup_order và kiểm tra chính sách qua search_policy. "
                "Không dùng cho đơn delivering, completed, cancelled, refunded hoặc yêu cầu bất khả kháng (dùng create_ticket). "
                "Tác dụng phụ mức 3 (ghi tài chính, BẮT BUỘC phê duyệt của con người qua Approval Gate trước khi thực thi thực tế; "
                "hệ thống sẽ tự động từ chối nếu thiếu phê duyệt hợp lệ). "
                "Trả về {'ok': True, 'data': {'refund': {...}, 'order_id': '...', 'previous_status': '...', 'new_status': '...'}} "
                "hoặc {'ok': False, 'error': '...', 'hint': '...'}."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "Mã đơn hàng cần hủy hoặc hoàn tiền (vd: 'ORD-004').",
                    },
                    "action": {
                        "type": "string",
                        "enum": list(VALID_REFUND_ACTIONS),
                        "description": "'cancel' (chỉ hủy đơn, tiền hoàn = 0) hoặc 'refund_and_cancel' (hủy và ghi nhận hoàn tiền).",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Lý do hủy đơn hoặc hoàn tiền theo yêu cầu của khách hàng.",
                    },
                    "refund_amount_vnd": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Số tiền hoàn đề xuất (VNĐ nguyên >= 0, <= total_vnd); mặc định 0 với action='cancel'.",
                    },
                },
                "required": ["order_id", "action", "reason"],
                "additionalProperties": False,
            },
        },
    },
]


def get_tool_schemas(max_side_effect_level: int = 3) -> list[dict[str, Any]]:
    """Lọc danh sách TOOL_SCHEMAS theo mức tác dụng phụ tối đa cho phép."""
    if not _is_strict_int(max_side_effect_level):
        raise ValueError("max_side_effect_level phải là số nguyên (không phải bool).")
    result: list[dict[str, Any]] = []
    for schema in TOOL_SCHEMAS:
        name = schema["function"]["name"]
        meta = TOOL_METADATA.get(name, {})
        if meta.get("side_effect_level", 99) <= max_side_effect_level:
            result.append(copy.deepcopy(schema))
    return result


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    # Smoke test read-only (TUYỆT ĐỐI không ghi bẩn data/*.json)
    print("=== Kiểm tra đồng bộ Registry & Contract ===")
    schema_names = {t["function"]["name"] for t in TOOL_SCHEMAS}
    assert set(TOOLS) == set(TOOL_METADATA) == schema_names, "TOOLS/TOOL_METADATA/TOOL_SCHEMAS không đồng bộ!"
    print(f"Tools ({len(TOOLS)}): {sorted(TOOLS)}")
    print(f"Read-only schemas (level<=0): {[t['function']['name'] for t in get_tool_schemas(0)]}")

    print("\n=== Smoke test lookup_order (ORD-001) ===")
    print(json.dumps(lookup_order(order_id="ORD-001"), indent=2, ensure_ascii=False))

    print("\n=== Smoke test lookup_order (cặp ID+SĐT sai bị chặn) ===")
    print(json.dumps(lookup_order(order_id="ORD-001", phone="0912345678"), indent=2, ensure_ascii=False))

    print("\n=== Smoke test check_inventory (không dấu 'ban tron') ===")
    print(json.dumps(check_inventory("ban tron"), indent=2, ensure_ascii=False))

    print("\n=== Smoke test search_policy (top_k=2) ===")
    print(json.dumps(search_policy("đặt cọc bao nhiêu phần trăm", top_k=2), indent=2, ensure_ascii=False))

    print("\n=== Smoke test fail-closed Approval Gate (không ghi file) ===")
    print(json.dumps(process_refund_or_cancel("ORD-004", "cancel", "Smoke test"), indent=2, ensure_ascii=False))
