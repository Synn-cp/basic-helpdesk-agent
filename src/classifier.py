import json
import os
import re

from dotenv import load_dotenv
from openai import OpenAI
from pydantic import ValidationError

from src.schemas import IntentClassification

load_dotenv()


def get_client() -> OpenAI:
    """Khởi tạo OpenAI-compatible client đọc cấu hình từ file .env."""
    api_key = os.getenv("LLM_API_KEY")
    base_url = os.getenv("LLM_BASE_URL")
    if not api_key or not base_url:
        raise ValueError("Thiếu LLM_API_KEY hoặc LLM_BASE_URL trong file .env")
    return OpenAI(api_key=api_key, base_url=base_url)


def strip_code_fence(text: str) -> str:
    """Loại bỏ markdown code fence (```json ... ```) nếu model lỡ bọc quanh JSON."""
    text = text.strip()
    match = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    return match.group(1).strip() if match else text


def classify_intent(user_message: str, max_retries: int = 2) -> IntentClassification:
    """Phân loại ý định khách hàng và trích xuất order_id, phone theo schema Pydantic."""
    client = get_client()
    model = os.getenv("LLM_MODEL", "Qwen-27B")
    schema_json = json.dumps(
        IntentClassification.model_json_schema(),
        indent=2,
        ensure_ascii=False,
    )

    system_prompt = (
        "Bạn là bộ phân loại tin nhắn Helpdesk cho công ty cho thuê thiết bị sự kiện Viet Eventory.\n"
        "Hãy phân tích tin nhắn của khách hàng và CHỈ trả về đúng 1 JSON object hợp lệ "
        "tuân theo JSON Schema sau (không kèm giải thích hay văn bản thừa):\n"
        f"{schema_json}\n\n"
        "Ý nghĩa các intent:\n"
        "- order_lookup: tra cứu đơn thuê, lịch giao/lắp đặt\n"
        "- inventory_check: hỏi tồn kho thiết bị, giá thuê dự kiến\n"
        "- create_ticket: báo sự cố thiết bị hoặc tạo yêu cầu đặt thuê mới\n"
        "- refund_cancel: yêu cầu hủy đơn, đổi lịch, hoàn cọc\n"
        "- policy_inquiry: hỏi chính sách đặt cọc, vận chuyển, đền bù\n"
        "- other: các yêu cầu khác ngoài phạm vi trên"
    )

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]

    for attempt in range(max_retries + 1):
        response = client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=0,
        )
        raw_content = response.choices[0].message.content or ""
        cleaned = strip_code_fence(raw_content)

        try:
            return IntentClassification.model_validate_json(cleaned)
        except ValidationError as exc:
            if attempt == max_retries:
                raise
            # Harness phản hồi lỗi chi tiết để model tự sửa ở lần thử tiếp theo
            messages.append({"role": "assistant", "content": raw_content})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Output trước không khớp schema với lỗi:\n{exc}\n"
                        "Hãy sửa lại và CHỈ trả về duy nhất 1 JSON object hợp lệ."
                    ),
                }
            )

    raise RuntimeError("Không thể phân loại ý định sau số lần thử tối đa.")


if __name__ == "__main__":
    samples = [
        "Shop ơi kiểm tra giúp mình đơn ORD-001 với, số điện thoại 0909123456.",
        "Cuối tuần này bên Viet Eventory còn 20 bàn tròn tiệc với 2 loa kéo không?",
        "Mình muốn hủy đơn ORD-002 và hỏi thủ tục hoàn cọc nhé.",
    ]
    for sample in samples:
        result = classify_intent(sample)
        print(f"Input : {sample}")
        print(f"Output: {result.model_dump_json(ensure_ascii=False)}\n")
