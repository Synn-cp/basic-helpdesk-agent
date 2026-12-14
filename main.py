from datetime import datetime
from pathlib import Path

from src.agent import run_agent

SAMPLE_QUERIES = [
    "Shop ơi kiểm tra giúp mình tình trạng đơn ORD-001 với, số điện thoại mình là 0909123456.",
    "Cuối tuần này bên Viet Eventory còn 20 bàn tròn tiệc và sân khấu lắp ghép không? Báo giá thuê dự kiến giúp mình luôn nhé.",
    "Kiểm tra giúp mình đơn ORD-999 xem mấy giờ giao hàng nhé.",
]

OUTPUT_PATH = Path(__file__).resolve().parent / "runs" / "buoi1.txt"


def main() -> None:
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)

    lines: list[str] = [
        "=== HELPDESK AGENT (VIET EVENTORY) - LAB BUỔI 1 ===",
        f"Run time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]

    for idx, query in enumerate(SAMPLE_QUERIES, start=1):
        result = run_agent(query)
        block = [
            f"--- CÂU HỎI {idx} ---",
            f"Query       : {result.user_message}",
            f"Intent JSON : {result.classification.model_dump_json(ensure_ascii=False)}",
            f"Stop reason : {result.stop_reason}",
            f"Steps used  : {result.steps_used}",
            f"Tokens used : {result.tokens_used}",
            "Trace:",
            *[f"  {step_log}" for step_log in result.trace],
            "Final Answer:",
            result.final_answer,
            "",
        ]
        block_text = "\n".join(block)
        print(block_text)
        lines.extend(block)

    OUTPUT_PATH.write_text("\n".join(lines), encoding="utf-8")
    print(f"Đã lưu kết quả vào: {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
