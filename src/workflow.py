import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from src.tools import lookup_order

BASE_DIR = Path(__file__).resolve().parent.parent
REFUNDS_FILE = BASE_DIR / "data" / "refunds.json"
AUDIT_LOG_FILE = BASE_DIR / "logs" / "audit.jsonl"


class RefundState(TypedDict, total=False):
    order_id: str
    phone: str | None
    reason: str
    order_data: dict[str, Any] | None
    eligible: bool
    refund_amount_vnd: int
    policy_note: str
    approved: bool | None
    reviewer_note: str
    written: bool
    final_message: str


def _append_audit_log(
    tool_name: str,
    args: dict[str, Any],
    result: dict[str, Any],
    approved: bool | None,
    blocked: bool = False,
) -> None:
    """Ghi Audit Log dạng JSONL vào logs/audit.jsonl cho mọi hành động ghi."""
    AUDIT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "tool": tool_name,
        "args": args,
        "result": result,
        "approved": approved,
        "blocked": blocked,
    }
    with AUDIT_LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _record_refund_to_file(entry: dict[str, Any]) -> None:
    """Ghi giao dịch hoàn tiền/hủy đơn vào dữ liệu giả lập data/refunds.json."""
    REFUNDS_FILE.parent.mkdir(parents=True, exist_ok=True)
    existing: list[dict[str, Any]] = []
    if REFUNDS_FILE.exists():
        with REFUNDS_FILE.open("r", encoding="utf-8") as f:
            loaded = json.load(f)
            if isinstance(loaded, list):
                existing = loaded
    existing.append(entry)
    with REFUNDS_FILE.open("w", encoding="utf-8") as f:
        json.dump(existing, f, indent=2, ensure_ascii=False)


def _extract_first_order(lookup_res: dict[str, Any]) -> dict[str, Any] | None:
    """Hỗ trợ cả format Buổi 1 (found/orders) và Tool Contract mới (ok/data)."""
    if lookup_res.get("found") and lookup_res.get("orders"):
        return lookup_res["orders"][0]
    if lookup_res.get("ok") and isinstance(lookup_res.get("data"), dict):
        orders = lookup_res["data"].get("orders", [])
        if orders:
            return orders[0]
    return None


def validate_order_node(state: RefundState) -> dict[str, Any]:
    """Bước 1: Tra đơn hàng và kiểm tra điều kiện hủy/hoàn tiền trước khi xin duyệt."""
    order_id = state.get("order_id", "")
    phone = state.get("phone")
    res = lookup_order(order_id=order_id, phone=phone)
    order = _extract_first_order(res)

    if not order:
        return {
            "order_data": None,
            "eligible": False,
            "refund_amount_vnd": 0,
            "policy_note": "Không tìm thấy đơn hàng.",
            "written": False,
            "final_message": (
                f"Không tìm thấy đơn hàng {order_id!r}. "
                "Vui lòng kiểm tra lại mã đơn hoặc cung cấp số điện thoại đặt hàng."
            ),
        }

    status = order.get("status", "")
    total_vnd = int(order.get("total_vnd", 0))

    if status in ("completed", "cancelled"):
        return {
            "order_data": order,
            "eligible": False,
            "refund_amount_vnd": 0,
            "policy_note": f"Đơn đang ở trạng thái '{status}', không đủ điều kiện hoàn tiền tự động.",
            "written": False,
            "final_message": (
                f"Đơn hàng {order['order_id']} hiện ở trạng thái '{status}' nên không thể hủy/hoàn cọc tự động. "
                "Mình xin phép chuyển nhân viên Viet Eventory hỗ trợ trực tiếp nhé."
            ),
        }

    if status == "delivering":
        refund_amount = int(total_vnd * 0.8)
        policy_note = "Đơn đang giao: hoàn 80% giá trị (khấu trừ 20% phí vận chuyển)."
    else:
        refund_amount = total_vnd
        policy_note = "Đơn đã xác nhận chưa giao: đủ điều kiện hoàn 100%."

    return {
        "order_data": order,
        "eligible": True,
        "refund_amount_vnd": refund_amount,
        "policy_note": policy_note,
    }


def approval_gate_node(state: RefundState) -> dict[str, Any]:
    """Bước 2: Tạm dừng bằng interrupt() hiển thị đúng tham số thực tế chờ người duyệt."""
    order = state["order_data"] or {}
    approval_payload = {
        "action": "process_refund_or_cancel",
        "order_id": order.get("order_id", state.get("order_id")),
        "customer_name": order.get("customer_name", ""),
        "phone": order.get("phone", state.get("phone")),
        "refund_amount_vnd": state.get("refund_amount_vnd", 0),
        "reason": state.get("reason", ""),
        "policy_note": state.get("policy_note", ""),
        "instruction": "Nhân viên cần duyệt: truyền {'approved': True/False, 'reviewer_note': '...'}",
    }

    # Graph sẽ dừng tại đây và lưu toàn bộ state vào checkpointer
    decision = interrupt(approval_payload)

    approved = bool(decision.get("approved", False)) if isinstance(decision, dict) else bool(decision)
    reviewer_note = (
        str(decision.get("reviewer_note", "")) if isinstance(decision, dict) else ""
    )
    return {
        "approved": approved,
        "reviewer_note": reviewer_note,
    }


def execute_refund_node(state: RefundState) -> dict[str, Any]:
    """Bước 3: Chỉ ghi dữ liệu giả lập khi approved=True; từ chối thì tuyệt đối không ghi."""
    order = state["order_data"] or {}
    order_id = order.get("order_id", state.get("order_id", ""))
    refund_amount = state.get("refund_amount_vnd", 0)
    reason = state.get("reason", "")
    approved = bool(state.get("approved", False))
    reviewer_note = state.get("reviewer_note", "")

    tool_args = {
        "order_id": order_id,
        "refund_amount_vnd": refund_amount,
        "reason": reason,
        "reviewer_note": reviewer_note,
    }

    if not approved:
        # Từ chối -> KHÔNG ghi vào data/refunds.json, chỉ ghi Audit Log
        _append_audit_log(
            tool_name="process_refund_or_cancel",
            args=tool_args,
            result={"ok": False, "status": "rejected_by_human"},
            approved=False,
            blocked=True,
        )
        return {
            "written": False,
            "final_message": (
                f"Yêu cầu hủy/hoàn tiền cho đơn {order_id} đã bị nhân viên từ chối. "
                f"Ghi chú: {reviewer_note or 'Không có ghi chú thêm'}. "
                "Hệ thống không thực hiện thay đổi nào trên đơn hàng."
            ),
        }

    refund_entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "order_id": order_id,
        "customer_name": order.get("customer_name", ""),
        "phone": order.get("phone", ""),
        "refund_amount_vnd": refund_amount,
        "reason": reason,
        "reviewer_note": reviewer_note,
        "status": "refunded_simulated",
    }
    _record_refund_to_file(refund_entry)

    _append_audit_log(
        tool_name="process_refund_or_cancel",
        args=tool_args,
        result={"ok": True, "data": refund_entry},
        approved=True,
        blocked=False,
    )

    return {
        "written": True,
        "final_message": (
            f"Yêu cầu hủy/hoàn tiền cho đơn {order_id} đã được nhân viên phê duyệt! "
            f"Số tiền hoàn dự kiến: {refund_amount:,} VNĐ. "
            f"Ghi chú: {reviewer_note or 'Đã xác nhận hoàn cọc'}."
        ),
    }


def _route_after_validation(state: RefundState) -> str:
    return "approval_gate" if state.get("eligible") else END


def build_refund_workflow():
    """Khởi tạo LangGraph workflow có MemorySaver checkpointer."""
    builder = StateGraph(RefundState)
    builder.add_node("validate_order", validate_order_node)
    builder.add_node("approval_gate", approval_gate_node)
    builder.add_node("execute_refund", execute_refund_node)

    builder.add_edge(START, "validate_order")
    builder.add_conditional_edges(
        "validate_order",
        _route_after_validation,
        {"approval_gate": "approval_gate", END: END},
    )
    builder.add_edge("approval_gate", "execute_refund")
    builder.add_edge("execute_refund", END)

    checkpointer = MemorySaver()
    return builder.compile(checkpointer=checkpointer)


# Graph singleton giữ checkpointer trong bộ nhớ cho phiên chạy hiện tại
REFUND_GRAPH = build_refund_workflow()


def start_refund_workflow(
    thread_id: str,
    order_id: str,
    reason: str,
    phone: str | None = None,
) -> dict[str, Any]:
    """Bắt đầu luồng hoàn tiền; trả về payload interrupt nếu cần người duyệt."""
    config = {"configurable": {"thread_id": thread_id}}
    result = REFUND_GRAPH.invoke(
        {"order_id": order_id, "phone": phone, "reason": reason},
        config=config,
    )
    return result


def resume_refund_workflow(
    thread_id: str,
    approved: bool,
    reviewer_note: str = "",
) -> dict[str, Any]:
    """Tiếp tục luồng hoàn tiền sau khi nhân viên duyệt hoặc từ chối."""
    config = {"configurable": {"thread_id": thread_id}}
    result = REFUND_GRAPH.invoke(
        Command(resume={"approved": approved, "reviewer_note": reviewer_note}),
        config=config,
    )
    return result


if __name__ == "__main__":
    before_count = (
        len(json.loads(REFUNDS_FILE.read_text(encoding="utf-8")))
        if REFUNDS_FILE.exists()
        else 0
    )

    print("=== TEST 1: Nhân viên TỪ CHỐI -> KHÔNG được ghi vào data/refunds.json ===")
    paused_1 = start_refund_workflow(
        thread_id="refund-test-reject",
        order_id="ORD-001",
        reason="Khách đổi ý sát giờ",
        phone="0909123456",
    )
    print("Đang dừng chờ duyệt (interrupt):", paused_1.get("__interrupt__"))
    res_reject = resume_refund_workflow(
        thread_id="refund-test-reject",
        approved=False,
        reviewer_note="Cần khách xác nhận thêm qua hotline",
    )
    print("Kết quả từ chối:", res_reject["final_message"])
    assert res_reject["written"] is False

    after_reject_count = (
        len(json.loads(REFUNDS_FILE.read_text(encoding="utf-8")))
        if REFUNDS_FILE.exists()
        else 0
    )
    assert after_reject_count == before_count, "Lỗi: Từ chối nhưng vẫn ghi vào refunds.json!"
    print("Kiểm chứng KHÔNG ghi khi từ chối: PASS\n")

    print("=== TEST 2: Nhân viên PHÊ DUYỆT -> Ghi vào data/refunds.json + logs/audit.jsonl ===")
    paused_2 = start_refund_workflow(
        thread_id="refund-test-approve",
        order_id="ORD-002",
        reason="Khách đổi lịch tổ chức sang tháng sau",
        phone="0912345678",
    )
    print("Đang dừng chờ duyệt (interrupt):", paused_2.get("__interrupt__"))
    res_approve = resume_refund_workflow(
        thread_id="refund-test-approve",
        approved=True,
        reviewer_note="Đã kiểm tra đủ điều kiện hoàn 80%",
    )
    print("Kết quả phê duyệt:", res_approve["final_message"])
    assert res_approve["written"] is True
    print("Kiểm chứng GHI khi duyệt: PASS")
