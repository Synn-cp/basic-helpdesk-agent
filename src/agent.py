import json
import os
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from dotenv import load_dotenv

from src.classifier import classify_intent, get_client
from src.schemas import IntentClassification
from src.tools import TOOL_SCHEMAS, TOOLS

load_dotenv()

SYSTEM_PROMPT = (
    "Bạn là trợ lý Helpdesk của công ty cho thuê thiết bị sự kiện Viet Eventory.\n"
    "Nguyên tắc làm việc:\n"
    "1. Luôn dùng tool được cung cấp (lookup_order, check_inventory) để tra dữ liệu thật trước khi trả lời.\n"
    "2. Tuyệt đối KHÔNG tự bịa mã đơn hàng, giá thuê hay số lượng tồn kho.\n"
    "3. Nếu tool báo không tìm thấy hoặc thiếu thông tin (như mã đơn/SĐT), hãy thông báo lịch sự "
    "và hướng dẫn khách cung cấp thêm thông tin hoặc liên hệ nhân viên hỗ trợ.\n"
    "4. Trả lời bằng tiếng Việt ngắn gọn, rõ ràng, chuyên nghiệp."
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
    trace: list[str] = field(default_factory=list)


def _execute_tool(tool_name: str, raw_args: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Harness kiểm tra whitelist tool, parse tham số và thực thi an toàn."""
    if tool_name not in TOOLS:
        return {}, {
            "error": f"Tool '{tool_name}' không tồn tại trong danh sách cho phép.",
            "allowed_tools": list(TOOLS.keys()),
        }

    try:
        args = json.loads(raw_args) if raw_args else {}
        if not isinstance(args, dict):
            raise ValueError("Arguments phải là JSON object.")
    except (json.JSONDecodeError, ValueError) as exc:
        return {}, {"error": f"Tham số tool không hợp lệ: {exc}"}

    try:
        result = TOOLS[tool_name](**args)
    except TypeError as exc:
        result = {"error": f"Sai tham số khi gọi '{tool_name}': {exc}"}

    return args, result


def run_agent(
    user_message: str,
    step_budget: int = 5,
    token_budget: int = 9000,
    max_tokens: int = 800,
    max_repeat: int = 2,
) -> AgentResult:
    """Chạy Helpdesk Agent với phân loại ý định, ngân sách bước/token và bộ phát hiện lặp."""
    trace: list[str] = []

    # Chặng 0: Phân loại ý định theo Pydantic schema (Tính năng 1)
    classification = classify_intent(user_message)
    trace.append(f"[Intent] {classification.model_dump_json(ensure_ascii=False)}")

    client = get_client()
    model = os.getenv("LLM_MODEL", "Qwen-27B")
    loop_detector = LoopDetector(max_repeat=max_repeat)

    system_content = (
        f"{SYSTEM_PROMPT}\n\n"
        "Thông tin trích xuất sơ bộ từ bộ phân loại: "
        f"{classification.model_dump_json(ensure_ascii=False)}"
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_message},
    ]

    tokens_used = 0
    steps_used = 0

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

        # Đưa phản hồi của assistant vào lịch sử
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
            return AgentResult(
                user_message=user_message,
                classification=classification,
                final_answer=final_answer,
                stop_reason="completed",
                steps_used=steps_used,
                tokens_used=tokens_used,
                trace=trace,
            )

        # Điều kiện dừng 2: Vượt ngân sách token
        if tokens_used >= token_budget:
            trace.append(
                f"[Step {step}] STOP: token_budget_exceeded ({tokens_used}/{token_budget})"
            )
            return AgentResult(
                user_message=user_message,
                classification=classification,
                final_answer=(
                    "Xin lỗi, yêu cầu này đã vượt quá giới hạn xử lý tự động của hệ thống. "
                    "Mình xin phép chuyển tiếp cho nhân viên Viet Eventory hỗ trợ trực tiếp nhé!"
                ),
                stop_reason="token_budget_exceeded",
                steps_used=steps_used,
                tokens_used=tokens_used,
                trace=trace,
            )

        # Harness thực thi từng tool_call + kiểm tra phát hiện lặp (s1_04)
        for tc in tool_calls:
            tool_name = tc.function.name
            raw_args = tc.function.arguments or "{}"
            args, result = _execute_tool(tool_name, raw_args)
            observation = json.dumps(result, ensure_ascii=False)

            trace.append(f"[Step {step}] Tool call: {tool_name}({args})")
            trace.append(f"[Step {step}] Observation: {observation}")

            # Điều kiện dừng 3: Phát hiện lặp (trùng action hoặc trùng observation)
            if loop_detector.record_action(tool_name, args):
                trace.append(
                    f"[Step {step}] STOP: loop_detected (repeated action {tool_name}({args}))"
                )
                return AgentResult(
                    user_message=user_message,
                    classification=classification,
                    final_answer=(
                        "Hệ thống phát hiện thao tác tra cứu bị lặp lại mà chưa tìm được thông tin mới. "
                        "Mình xin phép chuyển yêu cầu này cho nhân viên Viet Eventory hỗ trợ bạn ngay!"
                    ),
                    stop_reason="loop_detected",
                    steps_used=steps_used,
                    tokens_used=tokens_used,
                    trace=trace,
                )

            if loop_detector.record_observation(observation):
                trace.append(
                    f"[Step {step}] STOP: loop_detected (repeated identical observation)"
                )
                return AgentResult(
                    user_message=user_message,
                    classification=classification,
                    final_answer=(
                        "Hệ thống nhận về kết quả tra cứu giống nhau nhiều lần liên tiếp. "
                        "Mình xin phép chuyển yêu cầu này cho nhân viên Viet Eventory kiểm tra giúp bạn!"
                    ),
                    stop_reason="loop_detected",
                    steps_used=steps_used,
                    tokens_used=tokens_used,
                    trace=trace,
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
    return AgentResult(
        user_message=user_message,
        classification=classification,
        final_answer=(
            "Xin lỗi, hệ thống đã chạm giới hạn số bước xử lý mà chưa hoàn tất yêu cầu. "
            "Mình sẽ chuyển tiếp cho nhân viên Viet Eventory hỗ trợ bạn trực tiếp nhé!"
        ),
        stop_reason="step_budget_exceeded",
        steps_used=steps_used,
        tokens_used=tokens_used,
        trace=trace,
    )


if __name__ == "__main__":
    # 1. Kiểm tra nhanh LoopDetector (offline, 0 token)
    detector = LoopDetector(max_repeat=2)
    assert detector.record_action("lookup_order", {"order_id": "ORD-999"}) is False
    assert detector.record_action("lookup_order", {"order_id": "ORD-999"}) is True
    print("LoopDetector check: OK\n")

    # 2. Chạy thử 1 câu hỏi thật qua Qwen-27B
    demo_query = "Shop kiểm tra giúp mình tình trạng đơn nhé, sđt 0909123456."
    res = run_agent(demo_query)
    print(f"Query      : {res.user_message}")
    print(f"Stop reason: {res.stop_reason} | Steps: {res.steps_used} | Tokens: {res.tokens_used}")
    print("Trace:")
    for line in res.trace:
        print(f"  {line}")
    print(f"\nAnswer:\n{res.final_answer}")
