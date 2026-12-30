"""Ghi Audit Log ra định dạng JSONL và tự động ẩn thông tin nhạy cảm (secret)."""

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any

from src.security import get_tool_permission_info

DEFAULT_AUDIT_LOG_PATH = Path(__file__).resolve().parent.parent / "logs" / "audit.jsonl"
REDACTED_VALUE = "[REDACTED]"

SENSITIVE_KEY_NAMES: tuple[str, ...] = (
    "api_key",
    "apikey",
    "token",
    "auth_token",
    "api_token",
    "bearer_token",
    "id_token",
    "access_token",
    "refresh_token",
    "secret",
    "client_secret",
    "password",
    "passwd",
    "authorization",
    "cookie",
    "set-cookie",
    "llm_api_key",
    "private_key",
)

SENSITIVE_KEY_SUFFIXES: tuple[str, ...] = (
    "_api_key",
    "_token",
    "_secret",
    "_password",
    "_passwd",
    "_cookie",
)

NON_SENSITIVE_METADATA_KEYS: tuple[str, ...] = (
    "tokens",
    "avg_tokens",
    "total_tokens",
    "max_tokens",
    "token_source",
    "token_count",
    "token_budget",
    "tokens_used",
)

SECRET_STRING_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{10,}\b", flags=re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{16,}\b"),
]


def _is_sensitive_key(key_name: str) -> bool:
    """Kiểm tra tên trường có phải khóa nhạy cảm cần che hay không.

    Loại trừ rõ ràng các trường thống kê token (vd: token_source, avg_tokens) để tránh che nhầm.
    """
    normalized_key = key_name.strip().lower()
    if normalized_key in NON_SENSITIVE_METADATA_KEYS:
        return False

    if normalized_key in SENSITIVE_KEY_NAMES:
        return True

    for sensitive_suffix in SENSITIVE_KEY_SUFFIXES:
        if normalized_key.endswith(sensitive_suffix):
            return True

    return False


def _redact_string(raw_text: str) -> str:
    """Thay thế các chuỗi có định dạng giống API key hoặc Bearer token."""
    sanitized_text = raw_text
    for secret_pattern in SECRET_STRING_PATTERNS:
        sanitized_text = secret_pattern.sub(REDACTED_VALUE, sanitized_text)
    return sanitized_text


def redact_secrets(value: Any) -> Any:
    """Ẩn đệ quy mọi giá trị nhạy cảm trong dict, list hoặc string trước khi ghi log."""
    if isinstance(value, dict):
        sanitized_dict: dict[str, Any] = {}
        for item_key, item_value in value.items():
            key_text = str(item_key)
            if _is_sensitive_key(key_text):
                sanitized_dict[key_text] = REDACTED_VALUE
            else:
                sanitized_dict[key_text] = redact_secrets(item_value)
        return sanitized_dict

    if isinstance(value, list):
        sanitized_list: list[Any] = []
        for list_item in value:
            sanitized_list.append(redact_secrets(list_item))
        return sanitized_list

    if isinstance(value, tuple):
        sanitized_tuple_items: list[Any] = []
        for tuple_item in value:
            sanitized_tuple_items.append(redact_secrets(tuple_item))
        return sanitized_tuple_items

    if isinstance(value, str):
        return _redact_string(value)

    return value


def write_audit_log(
    tool_name: str,
    args: dict[str, Any],
    result: dict[str, Any],
    approved: bool | None,
    blocked: bool = False,
    log_path: str | Path | None = None,
) -> None:
    """Ghi nối một bản ghi kiểm toán hợp lệ (JSONL, UTF-8) cho lời gọi tool.

    Tham số log_path giúp unit test ghi ra file tạm mà không làm bẩn logs/audit.jsonl thật.
    """
    target_path = Path(log_path) if log_path is not None else DEFAULT_AUDIT_LOG_PATH
    target_path.parent.mkdir(parents=True, exist_ok=True)

    permission_info = get_tool_permission_info(tool_name)
    permission_level = permission_info.get("permission_level")

    safe_args = redact_secrets(args if args is not None else {})
    safe_result = redact_secrets(result if result is not None else {})

    audit_entry: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "tool_name": str(tool_name),
        "permission_level": permission_level,
        "args": safe_args,
        "result": safe_result,
        "approved": approved,
        "blocked": bool(blocked),
    }

    serialized_line = json.dumps(audit_entry, ensure_ascii=False)
    with target_path.open("a", encoding="utf-8") as audit_file:
        audit_file.write(serialized_line + "\n")
