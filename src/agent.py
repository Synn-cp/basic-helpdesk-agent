import json
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from src.classifier import classify_intent, get_client
from src.memory import (
    ConversationMemory,
    format_facts_for_prompt,
    save_customer_fact,
)
from src.schemas import IntentClassification
from src.tools import TOOL_SCHEMAS, TOOLS

load_dotenv()

TRACES_FILE = Path(__file__).resolve().parent.parent / "logs" / "traces.jsonl"

SYSTEM_PROMPT = (
    "Bạn là trợ lý Helpdesk của công ty cho thuê thiết bị sự kiện Viet Eventory.\n"
    "Nguyên tắc làm việc:\n"
    "1. Luôn dùng tool được cung cấp (lookup_order, check_inventory) để tra dữ liệu thật trước khi trả lời.\n"
    "2. Tuyệt đối KHÔNG tự bịa mã đơn hàng, giá thuê hay số lượng tồn kho.\n"
    "3. Nếu đã có thông tin về khách quay lại trong bộ nhớ, hãy tận dụng để chào hỏi và hỗ trợ chính xác.\n"
    "4. Nếu tool báo không tìm thấy hoặc thiếu thông tin (như mã đơn/SĐT), hãy thông báo lịch sự "
    "và hướng dẫn khách cung cấp thêm thông tin hoặc liên hệ nhân viên hỗ trợ.\n"
    "5. Trả lời bằng tiếng Việt ngắn gọn, rõ ràng, chuyên nghiệp."
)


class LoopDetector:
    """Bộ phát hiện lặp dựa trên s1_04: kiểm tra trùng action và trùng observation."""

    def __init__(self, max_repeat: int = 2) -> None:
        self.max_repeat = max_repeat
        self._action_counts: Counter[tuple[str, str]] = Counter()
        self._last_observation: str | None = None
        self._same_obs_streak: int = 0

    def record_action(self, tool_name: str, args: dict[str, Any]) -> bool:
        """Ghi nhận 1 lời gọi tool. Trả về True nếu cùng (tool, args) lặp đạt ngưỡng."""
        canonical_args = json.dumps(args, sort_keys=True, ensure_ascii=False)
        key = (tool_name, canonical_args)
        self._action_counts[key] += 1
        return self._action_counts[key] >= self.max_repeat

    def record_observation(self, observation: str) -> bool:
        """Ghi nhận kết quả tool. Trả về True nếu observation giống hệt nhau lặp liên tiếp đạt ngưỡng."""
        if observation == self._last_observation:
            self._same_obs_streak += 1
        else:
            self._last_observation = observation
            self._same_obs_streak = 1
        return self._same_obs_streak >= self.max_repeat


@dataclass
class AgentResult:
    user_message: str
    classification: IntentClassification
    final_answer: str
    stop_reason: str
    steps_used: int
    tokens_used: int
    latency_ms: int = 0
    session_id: str = "default"
    trace: list[str] = field(default_factory=list)


def _write_trace_jsonl(result: AgentResult, customer_phone: str | None) -> None:
    """Ghi 1 dòng JSONL trace cho mỗi lượt chạy vào logs/traces.jsonl (không chứa secret)."""
    TRACES_FILE.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "session_id": result.session_id,
        "customer_phone": customer_phone,
        "user_message": result.user_message,
        "classification": result.classification.model_dump(),
        "stop_reason": result.stop_reason,
        "steps_used": result.steps_used,
        "tokens_used": result.tokens_used,
        "latency_ms": result.latency_ms,
        "trace": result.trace,
        "final_answer": result.final_answer,
    }
    with TRACES_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _extract_and_save_facts(
    tool_name: str,
    result: dict[str, Any],
    session_id: str,
    memory: ConversationMemory | None,
    trace: list[str],
) -> None:
    """Tự động lưu fact dài hạn kèm source & date khi tra cứu đơn hàng thành công (TN3)."""
    if tool_name != "lookup_order":
        return

    # Hỗ trợ cả format Buổi 1 (found/orders) lẫn Tool Contract mới (ok/data)
    orders: list[dict[str, Any]] = []
    if result.get("found") and isinstance(result.get("orders"), list):
        orders = result["orders"]
    elif result.get("ok") and isinstance(result.get("data"), dict):
        data = result["data"]
        if isinstance(data.get("orders"), list):
            orders = data["orders"]

    for order in orders:
        phone = order.get("phone")
        if not phone:
            continue
        if memory and not memory.customer_phone:
            memory.customer_phone = phone

        customer_name = order.get("customer_name", "Khách hàng")
        order_id = order.get("order_id", "")
        event_date = order.get("event_date", "")
        status = order.get("status", "")
        fact_text = (
            f"Khách tên {customer_name}, từng đặt đơn {order_id} "
            f"(ngày sự kiện: {event_date}, trạng thái: {status})."
        )
        saved = save_customer_fact(
            phone=phone,
            fact=fact_text,
            source=f"{session_id}:lookup_order",
        )
        trace.append(f"[Memory Saved] {json.dumps(saved, ensure_ascii=False)}")


def _execute_tool(tool_name: str, raw_args: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Harness kiểm tra whitelist tool, parse tham số và thực thi an toàn."""
    if tool_name not in TOOLS:
        return {}, {
            "ok": False,
            "error": f"Tool '{tool_name}' không tồn tại trong danh sách cho phép.",
            "hint": f"Chỉ sử dụng các tool hợp lệ: {', '.join(TOOLS.keys())}.",
        }

    try:
        args = json.loads(raw_args) if raw_args else {}
        if not isinstance(args, dict):
            raise ValueError("Arguments phải là JSON object.")
    except (json.JSONDecodeError, ValueError) as exc:
        return {}, {
            "ok": False,
            "error": f"Tham số tool không hợp lệ: {exc}",
            "hint": "Truyền đúng JSON object theo schema của tool.",
        }

    try:
        result = TOOLS[tool_name](**args)
    except TypeError as exc:
        result = {
            "ok": False,
            "error": f"Sai tham số khi gọi '{tool_name}': {exc}",
            "hint": "Kiểm tra lại tên và kiểu dữ liệu các tham số trong tool schema.",
        }

    return args, result


def run_agent(
    user_message: str,
    step_budget: int = 5,
    token_budget: int = 9000,
    max_tokens: int = 800,
    max_repeat: int = 2,
    memory: ConversationMemory | None = None,
    session_id: str | None = None,
) -> AgentResult:
    """Chạy Helpdesk Agent với phân loại ý định, memory nhiều lượt, ngân sách và phát hiện lặp."""
    start_time = time.perf_counter()
    active_session_id = session_id or (memory.session_id if memory else "default")
    trace: list[str] = []

    # Chặng 0: Phân loại ý định theo Pydantic schema (Tính năng 1)
    classification = classify_intent(user_message)
    trace.append(f"[Intent] {classification.model_dump_json(ensure_ascii=False)}")

    # Xác định SĐT khách (từ câu hiện tại hoặc từ bộ nhớ phiên) và nạp fact dài hạn (TN3)
    if classification.phone and memory:
        memory.customer_phone = classification.phone
    active_phone = classification.phone or (memory.customer_phone if memory else None)

    known_facts_block = ""
    if active_phone:
        known_facts_block = format_facts_for_prompt(active_phone)
        if known_facts_block:
            trace.append(f"[Memory Loaded] phone={active_phone}")

    client = get_client()
    model = os.getenv("LLM_MODEL", "Qwen-27B")
    loop_detector = LoopDetector(max_repeat=max_repeat)

    system_parts = [
        SYSTEM_PROMPT,
        "Thông tin trích xuất sơ bộ từ bộ phân loại: "
        f"{classification.model_dump_json(ensure_ascii=False)}",
    ]
    if known_facts_block:
        system_parts.append(known_facts_block)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "\n\n".join(system_parts)},
    ]
    if memory:
        messages.extend(memory.get_recent_messages())
    messages.append({"role": "user", "content": user_message})

    tokens_used = 0
    steps_used = 0

    def _finalize(final_answer: str, stop_reason: str) -> AgentResult:
        latency_ms = int((time.perf_counter() - start_time) * 1000)
        if memory:
            memory.add_turn("user", user_message)
            memory.add_turn("assistant", final_answer)
        res = AgentResult(
            user_message=user_message,
            classification=classification,
            final_answer=final_answer,
            stop_reason=stop_reason,
            steps_used=steps_used,
            tokens_used=tokens_used,
            latency_ms=latency_ms,
            session_id=active_session_id,
            trace=trace,
        )
        _write_trace_jsonl(res, active_phone or (memory.customer_phone if memory else None))
        return res

    # Vòng lặp Agent có ngân sách bước (dựa trên s1_03)
    for step in range(1, step_budget + 1):
        steps_used = step
        response = client.chat.completions.create(
            model=model,
            messages=messages,
            tools=TOOL_SCHEMAS,
            temperature=0,
            max_tokens=max_tokens,
        )

        if response.usage and response.usage.total_tokens:
            tokens_used += response.usage.total_tokens

        msg = response.choices[0].message
        tool_calls = msg.tool_calls or []

        assistant_entry: dict[str, Any] = {
            "role": "assistant",
            "content": msg.content or "",
        }
        if tool_calls:
            assistant_entry["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in tool_calls
            ]
        messages.append(assistant_entry)

        # Điều kiện dừng 1: Đạt mục tiêu (model không gọi thêm tool)
        if not tool_calls:
            final_answer = (msg.content or "").strip()
            trace.append(f"[Step {step}] Final answer generated (tokens_used={tokens_used})")
            return _finalize(final_answer, "completed")

        # Điều kiện dừng 2: Vượt ngân sách token
        if tokens_used >= token_budget:
            trace.append(
                f"[Step {step}] STOP: token_budget_exceeded ({tokens_used}/{token_budget})"
            )
            return _finalize(
                "Xin lỗi, yêu cầu này đã vượt quá giới hạn xử lý tự động của hệ thống. "
                "Mình xin phép chuyển tiếp cho nhân viên Viet Eventory hỗ trợ trực tiếp nhé!",
                "token_budget_exceeded",
            )

        # Harness thực thi từng tool_call + kiểm tra phát hiện lặp (s1_04)
        for tc in tool_calls:
            tool_name = tc.function.name
            raw_args = tc.function.arguments or "{}"
            args, result = _execute_tool(tool_name, raw_args)
            observation = json.dumps(result, ensure_ascii=False)

            trace.append(f"[Step {step}] Tool call: {tool_name}({args})")
            trace.append(f"[Step {step}] Observation: {observation}")

            # Tự động cập nhật bộ nhớ dài hạn nếu tra được thông tin đơn hàng
            _extract_and_save_facts(tool_name, result, active_session_id, memory, trace)

            # Điều kiện dừng 3: Phát hiện lặp (trùng action hoặc trùng observation)
            if loop_detector.record_action(tool_name, args):
                trace.append(
                    f"[Step {step}] STOP: loop_detected (repeated action {tool_name}({args}))"
                )
                return _finalize(
                    "Hệ thống phát hiện thao tác tra cứu bị lặp lại mà chưa tìm được thông tin mới. "
                    "Mình xin phép chuyển yêu cầu này cho nhân viên Viet Eventory hỗ trợ bạn ngay!",
                    "loop_detected",
                )

            if loop_detector.record_observation(observation):
                trace.append(
                    f"[Step {step}] STOP: loop_detected (repeated identical observation)"
                )
                return _finalize(
                    "Hệ thống nhận về kết quả tra cứu giống nhau nhiều lần liên tiếp. "
                    "Mình xin phép chuyển yêu cầu này cho nhân viên Viet Eventory kiểm tra giúp bạn!",
                    "loop_detected",
                )

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": observation,
                }
            )

    # Điều kiện dừng 4: Hết ngân sách bước (step_budget)
    trace.append(f"[Step {step_budget}] STOP: step_budget_exceeded")
    return _finalize(
        "Xin lỗi, hệ thống đã chạm giới hạn số bước xử lý mà chưa hoàn tất yêu cầu. "
        "Mình sẽ chuyển tiếp cho nhân viên Viet Eventory hỗ trợ bạn trực tiếp nhé!",
        "step_budget_exceeded",
    )


if __name__ == "__main__":
    # Kiểm tra nhanh LoopDetector (offline)
    detector = LoopDetector(max_repeat=2)
    assert detector.record_action("lookup_order", {"order_id": "ORD-999"}) is False
    assert detector.record_action("lookup_order", {"order_id": "ORD-999"}) is True
    print("LoopDetector check: OK\n")

    # Test TN3 - Phiên 1 (hội thoại 2 lượt trong cùng phiên)
    print("=== PHIÊN 1 (2 lượt hội thoại) ===")
    sess1 = ConversationMemory(session_id="sess-01")
    r1 = run_agent(
        "Shop kiểm tra giúp mình đơn ORD-001 nhé, sđt mình là 0909123456.",
        memory=sess1,
    )
    print(f"[Phiên 1 - Lượt 1] ({r1.latency_ms}ms, {r1.tokens_used} tokens)\n{r1.final_answer}\n")

    r2 = run_agent("Địa chỉ giao hàng của đơn đó ở đâu vậy shop?", memory=sess1)
    print(f"[Phiên 1 - Lượt 2] ({r2.latency_ms}ms, {r2.tokens_used} tokens)\n{r2.final_answer}\n")

    # Test TN3 - Phiên 2 (khách quay lại ở phiên mới, dùng đúng fact từ Phiên 1)
    print("=== PHIÊN 2 (Khách quay lại, phiên mới hoàn toàn) ===")
    sess2 = ConversationMemory(session_id="sess-02")
    r3 = run_agent(
        "Chào shop, mình là khách có sđt 0909123456. Nhắc lại giúp mình tên mình và ngày sự kiện của đơn hôm trước nhé!",
        memory=sess2,
    )
    print(f"[Phiên 2 - Lượt 1] ({r3.latency_ms}ms, {r3.tokens_used} tokens)")
    for line in r3.trace:
        print(f"  {line}")
    print(f"\nAnswer:\n{r3.final_answer}")
