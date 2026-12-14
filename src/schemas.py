from typing import Literal
from pydantic import BaseModel, Field

class IntentClassification(BaseModel):
    intent: Literal["order_lookup", "inventory_check", 
                    "create_ticket", "refund_cancel",
                    "policy_inquiry", "other"]= Field(
                        description= "Phân loại ý định chính của user" 
                    )
    order_id: str | None = Field(
        default= None,
        description= "Mã đơn thuê của user nếu khách có đề cập (vd:ORD-001), không có thì để null"
    )
    phone: str | None = Field(
        default= None, 
        description= "Số điện thoại của user nếu có nhắc tới (vd: 0909123123), không có thì để null"
    )