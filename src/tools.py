import json
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
ORDERS_FILE = DATA_DIR / "order.json"
INVENTORY_FILE = DATA_DIR / "inventory.json"


def _load_json(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def lookup_order(
    order_id: str | None = None,
    phone: str | None = None,
) -> dict[str, Any]:
    """Tra cứu thông tin đơn thuê thiết bị theo mã đơn (order_id) hoặc số điện thoại (phone)."""
    if not order_id and not phone:
        return {
            "found": False,
            "message": "Cần cung cấp ít nhất mã đơn hàng (order_id) hoặc số điện thoại (phone) để tra cứu.",
        }

    orders = _load_json(ORDERS_FILE)
    norm_order_id = order_id.strip().upper() if order_id else None
    norm_phone = phone.strip() if phone else None

    matched: list[dict[str, Any]] = []
    for order in orders:
        id_ok = norm_order_id and order["order_id"].upper() == norm_order_id
        phone_ok = norm_phone and order["phone"] == norm_phone
        if id_ok or phone_ok:
            matched.append(order)

    if not matched:
        return {
            "found": False,
            "message": f"Không tìm thấy đơn hàng khớp với order_id={order_id!r}, phone={phone!r}.",
        }

    return {"found": True, "orders": matched}


def check_inventory(keyword: str) -> dict[str, Any]:
    """Kiểm tra số lượng tồn kho, giá thuê và vị trí lưu trữ của thiết bị sự kiện theo từ khóa."""
    inventory = _load_json(INVENTORY_FILE)
    query = (keyword or "").strip().lower()

    if not query:
        return {
            "found": False,
            "message": "Vui lòng cung cấp tên hoặc mã thiết bị cần kiểm tra tồn kho.",
            "available_catalog": [item["name"] for item in inventory],
        }

    matched = [
        item
        for item in inventory
        if query in item["name"].lower() or query in item["sku"].lower()
    ]

    if not matched:
        return {
            "found": False,
            "message": f"Không tìm thấy thiết bị nào khớp với từ khóa '{keyword}'.",
            "available_catalog": [item["name"] for item in inventory],
        }

    return {"found": True, "items": matched}


# Bảng đăng ký tool để Harness kiểm soát quyền thực thi (whitelist)
TOOLS = {
    "lookup_order": lookup_order,
    "check_inventory": check_inventory,
}

# Tool schemas theo chuẩn OpenAI Function Calling để gửi kèm cho LLM
TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_order",
            "description": (
                "Tra cứu trạng thái đơn thuê thiết bị sự kiện của Viet Eventory "
                "theo mã đơn hàng (vd: ORD-001) hoặc số điện thoại khách hàng."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "Mã đơn hàng, ví dụ: ORD-001",
                    },
                    "phone": {
                        "type": "string",
                        "description": "Số điện thoại khách hàng, ví dụ: 0909123456",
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
                "Kiểm tra tồn kho, giá thuê dự kiến và tình trạng sẵn sàng của thiết bị sự kiện "
                "trong kho Viet Eventory theo tên hoặc mã SKU (vd: 'bàn tròn', 'loa kéo', 'sân khấu', 'EQ-001')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "Từ khóa tên thiết bị hoặc mã SKU cần tra cứu.",
                    }
                },
                "required": ["keyword"],
                "additionalProperties": False,
            },
        },
    },
]


if __name__ == "__main__":
    print("=== Test lookup_order (tìm thấy) ===")
    print(json.dumps(lookup_order(order_id="ORD-001"), indent=2, ensure_ascii=False))

    print("\n=== Test lookup_order (không tìm thấy) ===")
    print(json.dumps(lookup_order(order_id="ORD-999"), indent=2, ensure_ascii=False))

    print("\n=== Test check_inventory (tìm thấy) ===")
    print(json.dumps(check_inventory("bàn tròn"), indent=2, ensure_ascii=False))

    print("\n=== Test check_inventory (không tìm thấy) ===")
    print(json.dumps(check_inventory("máy chiếu"), indent=2, ensure_ascii=False))
