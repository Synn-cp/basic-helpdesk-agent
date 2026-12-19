import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

MEMORY_FILE = Path(__file__).resolve().parent.parent / "data" / "memory.json"


def _load_all() -> dict[str, list[dict[str, Any]]]:
    """Đọc toàn bộ bộ nhớ dài hạn từ data/memory.json."""
    if not MEMORY_FILE.exists():
        return {}
    with MEMORY_FILE.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def _save_all(data: dict[str, list[dict[str, Any]]]) -> None:
    """Ghi toàn bộ bộ nhớ dài hạn ra data/memory.json."""
    MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    with MEMORY_FILE.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_customer_facts(phone: str) -> list[dict[str, Any]]:
    """Trả về danh sách fact đã lưu của khách theo số điện thoại."""
    norm_phone = (phone or "").strip()
    if not norm_phone:
        return []
    return _load_all().get(norm_phone, [])


def save_customer_fact(
    phone: str,
    fact: str,
    source: str,
    fact_date: str | None = None,
) -> dict[str, Any]:
    """
    Lưu 1 fact mới cho khách hàng.
    Mỗi entry bắt buộc có đủ 3 khóa: fact, source, date (YYYY-MM-DD).
    """
    norm_phone = (phone or "").strip()
    norm_fact = (fact or "").strip()
    norm_source = (source or "").strip()
    if not norm_phone or not norm_fact or not norm_source:
        raise ValueError("phone, fact và source không được để trống.")

    entry = {
        "fact": norm_fact,
        "source": norm_source,
        "date": fact_date or date.today().isoformat(),
    }

    all_data = _load_all()
    facts = all_data.setdefault(norm_phone, [])

    # Tránh lưu trùng nếu cùng (fact, source) đã tồn tại
    for existing in facts:
        if existing.get("fact") == entry["fact"] and existing.get("source") == entry["source"]:
            existing["date"] = entry["date"]
            _save_all(all_data)
            return existing

    facts.append(entry)
    _save_all(all_data)
    return entry


def format_facts_for_prompt(phone: str) -> str:
    """Format các fact dài hạn của khách thành chuỗi gọn để đưa vào system prompt."""
    facts = load_customer_facts(phone)
    if not facts:
        return ""
    lines = [
        f"- {item['fact']} (nguồn: {item['source']}, ngày: {item['date']})"
        for item in facts
    ]
    return "Thông tin đã biết về khách quay lại:\n" + "\n".join(lines)


@dataclass
class ConversationMemory:
    """Bộ nhớ ngắn hạn cho hội thoại nhiều lượt trong 1 phiên (có giới hạn cửa sổ)."""

    session_id: str
    customer_phone: str | None = None
    max_turns: int = 6
    turns: list[dict[str, str]] = field(default_factory=list)

    def add_turn(self, role: str, content: str) -> None:
        if role not in ("user", "assistant"):
            raise ValueError("role phải là 'user' hoặc 'assistant'.")
        self.turns.append({"role": role, "content": content})

    def get_recent_messages(self) -> list[dict[str, str]]:
        """Trả về tối đa max_turns lượt gần nhất (mỗi lượt = user + assistant = 2 message)."""
        limit = self.max_turns * 2
        if len(self.turns) <= limit:
            return list(self.turns)

        # Compaction nhẹ: giữ tóm tắt số lượt cũ + các lượt gần nhất
        dropped_count = len(self.turns) - limit
        summary_msg = {
            "role": "assistant",
            "content": f"[Tóm tắt ngữ cảnh: đã lược bớt {dropped_count} tin nhắn cũ hơn trong phiên {self.session_id}.]",
        }
        return [summary_msg, *self.turns[-limit:]]


if __name__ == "__main__":
    # Demo kiểm tra tiêu chí TN3: Phiên 1 lưu fact -> Phiên 2 nạp lại đúng fact kèm source & date
    demo_phone = "0909123456"
    saved = save_customer_fact(
        phone=demo_phone,
        fact="Khách tên Nguyễn Minh Anh, đơn gần nhất là ORD-001 (20 bàn tròn, 200 ghế banquet).",
        source="session_1_lookup_order",
    )
    print("=== Phiên 1 đã lưu fact ===")
    print(json.dumps(saved, indent=2, ensure_ascii=False))

    print("\n=== Phiên 2 nạp lại fact cho prompt ===")
    print(format_facts_for_prompt(demo_phone))

    # Demo hội thoại nhiều lượt
    conv = ConversationMemory(session_id="sess-001", customer_phone=demo_phone, max_turns=2)
    conv.add_turn("user", "Chào shop, mình là 0909123456")
    conv.add_turn("assistant", "Chào anh/chị Nguyễn Minh Anh, Viet Eventory có thể hỗ trợ gì ạ?")
    print("\n=== Lịch sử phiên hiện tại ===")
    print(json.dumps(conv.get_recent_messages(), indent=2, ensure_ascii=False))
