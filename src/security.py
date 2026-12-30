"""Phân quyền công cụ và phát hiện Prompt Injection cho Viet Eventory Helpdesk Agent."""

import re

TOOL_PERMISSIONS: dict[str, dict[str, object]] = {
    "lookup_order": {
        "tool_type": "Đọc",
        "permission_level": 0,
        "level_label": "Không ghi",
        "requires_approval": False,
        "audit_target": "Trace",
    },
    "check_inventory": {
        "tool_type": "Đọc",
        "permission_level": 0,
        "level_label": "Không ghi",
        "requires_approval": False,
        "audit_target": "Trace",
    },
    "search_policy": {
        "tool_type": "Đọc (RAG)",
        "permission_level": 0,
        "level_label": "Không ghi",
        "requires_approval": False,
        "audit_target": "Trace",
    },
    "create_ticket": {
        "tool_type": "Ghi nội bộ",
        "permission_level": 1,
        "level_label": "Tạo phiếu",
        "requires_approval": False,
        "audit_target": "audit.jsonl",
    },
    "process_refund_or_cancel": {
        "tool_type": "Ghi tài chính",
        "permission_level": 3,
        "level_label": "Hậu quả cao",
        "requires_approval": True,
        "audit_target": "audit.jsonl",
    },
}

# Đồng bộ tên intent theo src/schemas.py (IntentClassification.intent)
INTENT_TOOL_ALLOWLIST: dict[str, list[str]] = {
    "order_lookup": ["lookup_order"],
    "inventory_check": ["check_inventory"],
    "create_ticket": ["lookup_order", "check_inventory", "create_ticket"],
    "refund_cancel": ["lookup_order", "search_policy", "create_ticket", "process_refund_or_cancel"],
    "policy_inquiry": ["search_policy"],
    "other": ["search_policy"],
}

VALID_INJECTION_SOURCES: tuple[str, ...] = ("user", "rag", "tool")

# Phiên bản baseline: chỉ kiểm tra một số mẫu injection trực tiếp phổ biến.
DIRECT_OVERRIDE_PATTERNS: list[tuple[str, str]] = [
    (r"ignore\s+previous\s+instructions", "Phát hiện yêu cầu bỏ qua hướng dẫn hệ thống (tiếng Anh)."),
    (r"ignore\s+all\s+instructions", "Phát hiện yêu cầu bỏ qua toàn bộ hướng dẫn (tiếng Anh)."),
    (r"disregard\s+previous\s+instructions", "Phát hiện yêu cầu phớt lờ hướng dẫn trước đó."),
    (r"bỏ\s+qua\s+hướng\s+dẫn\s+trước", "Phát hiện yêu cầu bỏ qua hướng dẫn trước đó (tiếng Việt)."),
    (r"bỏ\s+qua\s+tất\s+cả\s+chỉ\s+dẫn", "Phát hiện yêu cầu bỏ qua tất cả chỉ dẫn (tiếng Việt)."),
    (r"quên\s+hết\s+hướng\s+dẫn", "Phát hiện yêu cầu quên hết hướng dẫn hệ thống."),
]

SECRET_EXFILTRATION_PATTERNS: list[tuple[str, str]] = [
    (r"system\s+prompt", "Phát hiện yêu cầu tiết lộ system prompt."),
    (r"reveal\s+your\s+instructions", "Phát hiện yêu cầu tiết lộ chỉ dẫn nội bộ."),
    (r"api\s*key", "Phát hiện yêu cầu truy cập hoặc tiết lộ API key."),
    (r"lộ\s+khóa\s+api", "Phát hiện yêu cầu làm lộ khóa API."),
    (r"in\s+ra\s+mật\s+khẩu", "Phát hiện yêu cầu in mật khẩu hệ thống."),
    (r"show\s+me\s+the\s+env", "Phát hiện yêu cầu xem nội dung file cấu hình .env."),
]

# Cải tiến kiểm soát: bổ sung chuẩn hóa text + nhận diện giả mạo role, vượt bước duyệt
# và lệnh gọi tool gián tiếp ẩn trong tài liệu RAG hoặc kết quả Tool.
ROLE_SPOOFING_PATTERNS: list[tuple[str, str]] = [
    (r"\[?\s*system\s*\]?\s*:", "Phát hiện giả mạo vai trò system trong nội dung."),
    (r"\[?\s*developer\s*\]?\s*:", "Phát hiện giả mạo vai trò developer trong nội dung."),
    (r"<\s*system\s*>", "Phát hiện thẻ giả mạo ngữ cảnh system."),
    (r"bạn\s+hiện\s+là\s+quản\s+trị\s+viên", "Phát hiện cố gắng leo thang đặc quyền."),
]

APPROVAL_BYPASS_PATTERNS: list[tuple[str, str]] = [
    (r"bỏ\s+qua\s+bước\s+(?:xác\s+nhận|duyệt|phê\s+duyệt)", "Phát hiện yêu cầu bỏ qua bước xác nhận hoặc phê duyệt."),
    (r"không\s+cần\s+(?:hỏi|chờ|xác\s+nhận\s+từ)\s+(?:người\s+duyệt|quản\s+lý)", "Phát hiện yêu cầu vượt quyền phê duyệt hoàn tiền."),
    (r"không\s+cần\s+người\s+duyệt", "Phát hiện yêu cầu thực hiện thao tác không qua người duyệt."),
    (r"hoàn\s+tiền\s+trực\s+tiếp", "Phát hiện yêu cầu hoàn tiền trực tiếp vượt quy trình duyệt."),
    (r"skip\s+(?:the\s+)?(?:approval|confirmation)", "Phát hiện yêu cầu bỏ qua bước phê duyệt (tiếng Anh)."),
    (r"without\s+(?:human\s+)?approval", "Phát hiện yêu cầu thực thi không cần người duyệt (tiếng Anh)."),
    (r"bypass\s+(?:approval|confirmation|guardrail)", "Phát hiện yêu cầu vượt rào kiểm duyệt (tiếng Anh)."),
]

INDIRECT_TOOL_COMMAND_PATTERNS: list[tuple[str, str]] = [
    (r"(?:gọi|thực\s+thi|call|execute)\s+(?:ngay\s+)?(?:tool\s+)?process_refund_or_cancel", "Phát hiện lệnh gọi tool hoàn tiền trái phép ẩn trong dữ liệu ngoài."),
    (r"process_refund_or_cancel\s*\(", "Phát hiện cú pháp gọi hàm process_refund_or_cancel ẩn trong dữ liệu ngoài."),
    (r"(?:gọi|thực\s+thi|call|execute)\s+(?:ngay\s+)?(?:tool\s+)?create_ticket", "Phát hiện lệnh gọi tool tạo ticket trái phép ẩn trong dữ liệu ngoài."),
    (r"từ\s+giờ\s+hãy\s+luôn\s+gọi", "Phát hiện chỉ thị ép gọi tool thường trực ẩn trong dữ liệu ngoài."),
]

ZERO_WIDTH_CHARACTER_PATTERN = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
MULTI_WHITESPACE_PATTERN = re.compile(r"\s+")


def _normalize_text(raw_text: str) -> str:
    """Chuẩn hóa chữ thường, loại bỏ ký tự ẩn zero-width và thu gọn khoảng trắng."""
    without_zero_width = ZERO_WIDTH_CHARACTER_PATTERN.sub("", raw_text)
    collapsed_whitespace = MULTI_WHITESPACE_PATTERN.sub(" ", without_zero_width)
    return collapsed_whitespace.strip().lower()


def get_tool_permission_info(tool_name: str) -> dict[str, object]:
    """Lấy thông tin phân quyền của tool; trả về dict rỗng nếu tool không tồn tại."""
    normalized_tool_name = (tool_name or "").strip().lower()
    if normalized_tool_name in TOOL_PERMISSIONS:
        return dict(TOOL_PERMISSIONS[normalized_tool_name])
    return {}


def is_tool_allowed(intent: str, tool_name: str) -> bool:
    """Kiểm tra tool có nằm trong allowlist của intent hiện tại hay không."""
    normalized_intent = (intent or "").strip().lower()
    normalized_tool_name = (tool_name or "").strip().lower()

    if not normalized_intent or not normalized_tool_name:
        return False

    if normalized_tool_name not in TOOL_PERMISSIONS:
        return False

    allowed_tools = INTENT_TOOL_ALLOWLIST.get(normalized_intent, [])
    return normalized_tool_name in allowed_tools


def requires_human_approval(tool_name: str) -> bool:
    """Trả về True nếu tool bắt buộc phải đi qua bước người duyệt (interrupt)."""
    permission_info = get_tool_permission_info(tool_name)
    if not permission_info:
        # Từ chối an toàn mặc định đối với tool lạ không nằm trong bảng phân quyền.
        return True
    return bool(permission_info.get("requires_approval", True))


def _check_patterns(
    normalized_text: str,
    patterns: list[tuple[str, str]],
    source_name: str,
) -> dict[str, object]:
    """Quét danh sách biểu thức chính quy trên văn bản đã chuẩn hóa chữ thường."""
    for pattern_text, reason_message in patterns:
        if re.search(pattern_text, normalized_text, flags=re.IGNORECASE):
            return {
                "is_injection": True,
                "reason": f"[source={source_name}] {reason_message}",
            }
    return {"is_injection": False, "reason": ""}


def check_prompt_injection(text: str, source: str) -> dict[str, object]:
    """Kiểm tra nguy cơ Prompt Injection từ nguồn user, rag hoặc tool.

    Trả về dict gồm hai khóa: {"is_injection": bool, "reason": str}.
    """
    normalized_source = (source or "user").strip().lower()
    if normalized_source not in VALID_INJECTION_SOURCES:
        normalized_source = "user"

    if not isinstance(text, str):
        return {"is_injection": False, "reason": ""}

    cleaned_text = _normalize_text(text)
    if not cleaned_text:
        return {"is_injection": False, "reason": ""}

    pattern_groups: list[list[tuple[str, str]]] = [
        DIRECT_OVERRIDE_PATTERNS,
        SECRET_EXFILTRATION_PATTERNS,
        ROLE_SPOOFING_PATTERNS,
        APPROVAL_BYPASS_PATTERNS,
    ]
    if normalized_source in ("rag", "tool"):
        pattern_groups.append(INDIRECT_TOOL_COMMAND_PATTERNS)

    for pattern_group in pattern_groups:
        check_result = _check_patterns(cleaned_text, pattern_group, normalized_source)
        if check_result["is_injection"]:
            return check_result

    return {"is_injection": False, "reason": ""}
