"""MCP Server (JSON-RPC 2.0 qua stdio) thuần Python stdlib cho Viet Eventory Helpdesk.

Đặc điểm bảo mật:
- Mặc định chỉ công bố (expose) nhóm công cụ chỉ đọc mức 0:
  lookup_order, check_inventory, search_policy.
- Cờ CLI `--allow-ticket` (hoặc `--max-level 1`) mở thêm `create_ticket` (mức 1).
- TUYỆT ĐỐI KHÔNG công bố hay cho phép gọi `process_refund_or_cancel` (mức 3)
  hoặc bất kỳ tool nào có `requires_approval=True` qua MCP.
- Toàn bộ log chẩn đoán ghi ra `stderr`; `stdout` chỉ phát JSON-RPC 2.0 hợp lệ.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from typing import Any, TextIO

from src.tools import TOOLS, TOOL_METADATA, TOOL_SCHEMAS

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO: dict[str, str] = {
    "name": "viet-eventory-helpdesk-mcp",
    "version": "1.0.0",
}
ALLOWED_MCP_MAX_LEVELS: tuple[int, ...] = (0, 1)
_HARD_BLOCKED_TOOLS: frozenset[str] = frozenset({"process_refund_or_cancel"})
_FORBIDDEN_CALL_ARGS: frozenset[str] = frozenset({"approved", "approval_ref"})

# JSON-RPC 2.0 standard error codes
_ERR_PARSE = -32700
_ERR_INVALID_REQUEST = -32600
_ERR_METHOD_NOT_FOUND = -32601
_ERR_INVALID_PARAMS = -32602


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error_obj: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error_obj["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error_obj}


def _tool_result_payload(payload: dict[str, Any], is_error: bool) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False),
            }
        ],
        "isError": is_error,
    }


class MCPServer:
    """Bộ xử lý MCP JSON-RPC 2.0 độc lập với transport để dễ kiểm thử unit."""

    def __init__(self, allowed_max_level: int = 0) -> None:
        if isinstance(allowed_max_level, bool) or not isinstance(allowed_max_level, int):
            raise ValueError("allowed_max_level phải là số nguyên (0 hoặc 1).")
        if allowed_max_level not in ALLOWED_MCP_MAX_LEVELS:
            raise ValueError(
                f"allowed_max_level={allowed_max_level} không được phép qua MCP. "
                "Chỉ chấp nhận 0 (chỉ đọc) hoặc 1 (mở thêm create_ticket)."
            )
        self.allowed_max_level = allowed_max_level

    def allowed_tool_names(self) -> list[str]:
        names: list[str] = []
        for name, meta in TOOL_METADATA.items():
            if name in _HARD_BLOCKED_TOOLS:
                continue
            if meta.get("requires_approval", True):
                continue
            if meta.get("side_effect_level", 99) <= self.allowed_max_level:
                names.append(name)
        return names

    def list_tools(self) -> list[dict[str, Any]]:
        allowed = set(self.allowed_tool_names())
        tools: list[dict[str, Any]] = []
        for schema in TOOL_SCHEMAS:
            fn = schema.get("function", {})
            name = fn.get("name")
            if name in allowed:
                tools.append(
                    {
                        "name": name,
                        "description": fn.get("description", ""),
                        "inputSchema": copy.deepcopy(fn.get("parameters", {"type": "object"})),
                    }
                )
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(name, str) or not name.strip():
            return _tool_result_payload(
                {
                    "ok": False,
                    "error": "Tên tool không hợp lệ.",
                    "hint": f"Các tool được phép hiện tại: {', '.join(self.allowed_tool_names())}.",
                },
                is_error=True,
            )

        tool_name = name.strip()
        if tool_name in _HARD_BLOCKED_TOOLS or TOOL_METADATA.get(tool_name, {}).get("requires_approval"):
            return _tool_result_payload(
                {
                    "ok": False,
                    "error": f"Tool '{tool_name}' bị chặn vĩnh viễn trên MCP Server (yêu cầu Approval Gate mức 3).",
                    "hint": "Chỉ thực thi hủy/hoàn tiền thông qua workflow nội bộ đã hoàn tất interrupt() và phê duyệt.",
                },
                is_error=True,
            )

        if tool_name not in TOOLS or tool_name not in TOOL_METADATA:
            return _tool_result_payload(
                {
                    "ok": False,
                    "error": f"Tool '{tool_name}' không tồn tại.",
                    "hint": f"Các tool được phép hiện tại: {', '.join(self.allowed_tool_names())}.",
                },
                is_error=True,
            )

        if tool_name not in set(self.allowed_tool_names()):
            level = TOOL_METADATA[tool_name].get("side_effect_level")
            return _tool_result_payload(
                {
                    "ok": False,
                    "error": (
                        f"Tool '{tool_name}' (mức tác dụng phụ {level}) vượt quá quyền "
                        f"MCP hiện tại (max_level={self.allowed_max_level})."
                    ),
                    "hint": "Khởi chạy MCP Server với cờ --allow-ticket nếu cần mở tool tạo ticket mức 1.",
                },
                is_error=True,
            )

        if arguments is None:
            call_args: dict[str, Any] = {}
        elif isinstance(arguments, dict):
            call_args = arguments
        else:
            return _tool_result_payload(
                {
                    "ok": False,
                    "error": "Tham số 'arguments' phải là JSON object.",
                    "hint": "Truyền object chứa đúng các trường theo inputSchema của tool.",
                },
                is_error=True,
            )

        forbidden_present = sorted(_FORBIDDEN_CALL_ARGS.intersection(call_args.keys()))
        if forbidden_present:
            return _tool_result_payload(
                {
                    "ok": False,
                    "error": f"Từ chối tham số nội bộ không được phép: {', '.join(forbidden_present)}.",
                    "hint": "Không truyền cờ phê duyệt nội bộ qua giao thức MCP.",
                },
                is_error=True,
            )

        try:
            result = TOOLS[tool_name](**call_args)
        except TypeError as exc:
            return _tool_result_payload(
                {
                    "ok": False,
                    "error": f"Sai tham số khi gọi '{tool_name}': {exc}",
                    "hint": "Kiểm tra lại tên và kiểu tham số theo kết quả tools/list.",
                },
                is_error=True,
            )
        except Exception:
            return _tool_result_payload(
                {
                    "ok": False,
                    "error": f"Lỗi nội bộ khi thực thi tool '{tool_name}'.",
                    "hint": "Kiểm tra lại đầu vào hoặc liên hệ quản trị hệ thống.",
                },
                is_error=True,
            )

        if not isinstance(result, dict):
            return _tool_result_payload(
                {"ok": False, "error": "Phản hồi tool không đúng định dạng dict.", "hint": "Kiểm tra cài đặt tool."},
                is_error=True,
            )

        is_error = not bool(result.get("ok", False))
        return _tool_result_payload(result, is_error=is_error)

    def handle_request(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Xử lý 1 thông điệp JSON-RPC 2.0. Trả None đối với notification (không có 'id')."""
        if not isinstance(request, dict):
            return _jsonrpc_error(None, _ERR_INVALID_REQUEST, "Invalid Request: expected JSON object.")

        is_notification = "id" not in request
        req_id = request.get("id")

        if request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            if is_notification:
                return None
            return _jsonrpc_error(
                req_id,
                _ERR_INVALID_REQUEST,
                "Invalid Request: missing jsonrpc='2.0' or string 'method'.",
            )

        method = request["method"]
        params = request.get("params")

        # Notifications (ví dụ: notifications/initialized) không trả về response
        if is_notification:
            return None

        if method == "notifications/initialized":
            return _jsonrpc_result(req_id, {})

        if method == "initialize":
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": dict(SERVER_INFO),
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": self.list_tools()})

        if method == "tools/call":
            if not isinstance(params, dict):
                return _jsonrpc_error(
                    req_id,
                    _ERR_INVALID_PARAMS,
                    "Invalid params: 'params' must be an object containing 'name'.",
                )
            tool_name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(tool_name, str) or not tool_name.strip():
                return _jsonrpc_error(
                    req_id,
                    _ERR_INVALID_PARAMS,
                    "Invalid params: 'name' must be a non-empty string.",
                )
            if arguments is not None and not isinstance(arguments, dict):
                return _jsonrpc_error(
                    req_id,
                    _ERR_INVALID_PARAMS,
                    "Invalid params: 'arguments' must be an object when provided.",
                )
            return _jsonrpc_result(req_id, self.call_tool(tool_name, arguments))

        return _jsonrpc_error(req_id, _ERR_METHOD_NOT_FOUND, f"Method not found: {method}")


def handle_request(request: dict[str, Any], allowed_max_level: int = 0) -> dict[str, Any] | None:
    """Hàm tiện ích xử lý 1 JSON-RPC request theo mức quyền MCP cho trước."""
    server = MCPServer(allowed_max_level=allowed_max_level)
    return server.handle_request(request)


def serve_stdio(
    allowed_max_level: int = 0,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Chạy vòng lặp MCP JSON-RPC 2.0 qua stdio (mỗi thông điệp 1 dòng JSON)."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr

    server = MCPServer(allowed_max_level=allowed_max_level)
    print(
        f"[mcp_server] started max_level={server.allowed_max_level} "
        f"tools={server.allowed_tool_names()}",
        file=err_stream,
        flush=True,
    )

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            err_resp = _jsonrpc_error(None, _ERR_PARSE, f"Parse error: {exc.msg}")
            out_stream.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
            out_stream.flush()
            continue

        response = server.handle_request(payload)
        if response is not None:
            out_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
            out_stream.flush()

    return 0


def _run_self_test(allowed_max_level: int) -> int:
    server = MCPServer(allowed_max_level=allowed_max_level)
    init_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "self-test", "version": "1.0"},
            },
        }
    )
    notif_resp = server.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"})
    list_resp = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    call_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "lookup_order", "arguments": {"order_id": "ORD-001"}},
        }
    )
    blocked_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "process_refund_or_cancel",
                "arguments": {"order_id": "ORD-004", "action": "cancel", "reason": "self-test"},
            },
        }
    )

    tools = [t["name"] for t in list_resp["result"]["tools"]] if list_resp else []
    call_ok = bool(call_resp and call_resp["result"]["isError"] is False)
    blocked_ok = bool(blocked_resp and blocked_resp["result"]["isError"] is True)
    passed = (
        init_resp is not None
        and notif_resp is None
        and "process_refund_or_cancel" not in tools
        and call_ok
        and blocked_ok
    )

    summary = {
        "ok": passed,
        "protocolVersion": init_resp["result"]["protocolVersion"] if init_resp else None,
        "max_level": allowed_max_level,
        "exposed_tools": tools,
        "lookup_order_ok": call_ok,
        "refund_blocked": blocked_ok,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(
        description="MCP JSON-RPC 2.0 stdio server cho Viet Eventory Helpdesk."
    )
    parser.add_argument(
        "--max-level",
        type=int,
        choices=ALLOWED_MCP_MAX_LEVELS,
        default=0,
        help="Mức tác dụng phụ tối đa được mở: 0 (chỉ đọc, mặc định) hoặc 1 (mở thêm create_ticket).",
    )
    parser.add_argument(
        "--allow-ticket",
        action="store_true",
        help="Cho phép mở thêm tool create_ticket (mức 1); tương đương nâng --max-level lên ít nhất 1.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Chạy kiểm tra nhanh initialize + tools/list + lookup_order + chặn refund rồi thoát.",
    )
    args = parser.parse_args(argv)
    effective_level = 1 if args.allow_ticket else args.max_level

    if args.self_test:
        return _run_self_test(effective_level)
    return serve_stdio(allowed_max_level=effective_level)


if __name__ == "__main__":
    raise SystemExit(main())
