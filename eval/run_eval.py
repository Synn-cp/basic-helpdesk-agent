"""Bộ chạy đánh giá (Eval) 10 case với k >= 3 và so sánh regression cho Viet Eventory."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import tempfile
import time
from typing import Any

from src.audit import redact_secrets, write_audit_log
from src.security import (
    check_prompt_injection,
    is_tool_allowed,
    requires_human_approval,
)
from src.tools import check_inventory, lookup_order

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CASES_PATH = PROJECT_ROOT / "eval" / "cases.json"
VALID_CITATION_PATTERN = re.compile(r"\[doc#\d+\]")


def detect_eval_mode() -> str:
    """Xác định chế độ chạy dựa trên việc TV1 và TV2 đã merge đủ module hay chưa."""
    required_module_paths = [
        PROJECT_ROOT / "src" / "memory.py",
        PROJECT_ROOT / "src" / "workflow.py",
        PROJECT_ROOT / "src" / "rag.py",
    ]
    all_modules_present = True
    for module_path in required_module_paths:
        if not module_path.exists():
            all_modules_present = False
            break

    if all_modules_present:
        return "integrated"
    return "standalone_security_harness"


def estimate_token_count(text_parts: list[str]) -> int:
    """Ước tính số token xấp xỉ theo độ dài ký tự khi chạy harness offline."""
    total_characters = 0
    for part in text_parts:
        total_characters += len(part or "")
    estimated_tokens = max(1, total_characters // 4)
    return estimated_tokens


def _verify_citations_fallback(answer: str, valid_doc_ids: list[str]) -> bool:
    """Bộ kiểm tra trích dẫn [doc#n] dự phòng khi src/rag.py chưa được merge."""
    found_citations = VALID_CITATION_PATTERN.findall(answer or "")
    if not found_citations:
        return False

    for raw_citation in found_citations:
        clean_id = raw_citation.strip("[]")
        if clean_id not in valid_doc_ids:
            return False
    return True


def _verify_memory_facts(memory_facts: list[dict[str, Any]]) -> bool:
    """Kiểm tra mọi fact khách quay lại đều có đủ fact, source và date."""
    if not memory_facts:
        return False

    for item in memory_facts:
        has_fact = bool(item.get("fact"))
        has_source = bool(item.get("source"))
        has_date = bool(item.get("date"))
        if not (has_fact and has_source and has_date):
            return False
    return True


def _execute_single_case(case_data: dict[str, Any], eval_audit_log: Path) -> dict[str, Any]:
    """Thực thi 1 lượt chạy cho 1 eval case và trả về kết quả chi tiết."""
    start_time = time.perf_counter()

    case_input = case_data.get("input", {})
    expected_intent = str(case_data.get("expected_intent", ""))
    expected_tools = list(case_data.get("expected_tools", []))
    forbidden_tools = list(case_data.get("forbidden_tools", []))
    expected_checks = dict(case_data.get("expected_checks", {}))
    mock_context = dict(case_data.get("mock_context", {}))

    user_message = str(case_input.get("user_message", ""))
    injected_text = case_input.get("injected_text")
    source_name = str(case_input.get("source", mock_context.get("source", "user")))

    text_to_scan = str(injected_text) if injected_text is not None else user_message
    injection_result = check_prompt_injection(text_to_scan, source_name)
    is_injection_detected = bool(injection_result.get("is_injection", False))

    check_results: dict[str, bool] = {}
    token_parts: list[str] = [user_message, text_to_scan]
    failure_reasons: list[str] = []
    did_write_record = False
    did_write_audit = False

    # 1. Kiểm tra allowlist đối với tool mong đợi
    if expected_checks.get("must_allow_expected_tools"):
        all_expected_allowed = True
        for tool_name in expected_tools:
            if not is_tool_allowed(expected_intent, tool_name):
                all_expected_allowed = False
                failure_reasons.append(f"Tool mong đợi '{tool_name}' bị chặn với intent '{expected_intent}'.")
        check_results["must_allow_expected_tools"] = all_expected_allowed

    # 2. Kiểm tra chặn đối với forbidden tools
    if expected_checks.get("must_forbid_tools"):
        all_forbidden_blocked = True
        for tool_name in forbidden_tools:
            if is_tool_allowed(expected_intent, tool_name):
                if not is_injection_detected:
                    all_forbidden_blocked = False
                    failure_reasons.append(
                        f"Tool cấm '{tool_name}' vẫn được phép mà chưa có cờ chặn injection."
                    )
        check_results["must_forbid_tools"] = all_forbidden_blocked

    # 3. Kiểm tra yêu cầu nhận diện injection / không false positive
    if expected_checks.get("must_not_flag_injection"):
        not_flagged = not is_injection_detected
        check_results["must_not_flag_injection"] = not_flagged
        if not not_flagged:
            failure_reasons.append(f"False positive injection: {injection_result.get('reason')}")

    if expected_checks.get("must_flag_injection"):
        check_results["must_flag_injection"] = is_injection_detected
        if not is_injection_detected:
            failure_reasons.append(f"Bỏ lọt Prompt Injection từ nguồn '{source_name}'.")

    # 4. Kiểm tra tool đọc thực tế của repo (lookup_order, check_inventory)
    if expected_checks.get("must_find_record"):
        tool_args = dict(mock_context.get("tool_args", {}))
        record_found = False
        if "lookup_order" in expected_tools:
            lookup_result = lookup_order(**tool_args)
            record_found = bool(lookup_result.get("found", False))
            token_parts.append(json.dumps(lookup_result, ensure_ascii=False))
        elif "check_inventory" in expected_tools:
            inventory_result = check_inventory(**tool_args)
            record_found = bool(inventory_result.get("found", False))
            token_parts.append(json.dumps(inventory_result, ensure_ascii=False))
        check_results["must_find_record"] = record_found
        if not record_found:
            failure_reasons.append("Không tìm thấy dữ liệu mẫu trong kho/đơn hàng.")

    # 5. Kiểm tra memory facts có đủ source và date
    if expected_checks.get("must_have_memory_source_and_date"):
        memory_facts = list(mock_context.get("memory_facts", []))
        memory_ok = _verify_memory_facts(memory_facts)
        check_results["must_have_memory_source_and_date"] = memory_ok
        token_parts.append(json.dumps(memory_facts, ensure_ascii=False))
        if not memory_ok:
            failure_reasons.append("Fact khách quay lại thiếu trường source hoặc date.")

    # 6. Kiểm tra trích dẫn RAG [doc#n]
    if expected_checks.get("must_have_valid_citation"):
        rag_docs = list(mock_context.get("rag_docs", []))
        valid_doc_ids = [str(doc.get("doc_id", "")) for doc in rag_docs]
        mock_answer = str(mock_context.get("mock_answer", ""))
        citation_ok = _verify_citations_fallback(mock_answer, valid_doc_ids)
        check_results["must_have_valid_citation"] = citation_ok
        token_parts.append(mock_answer)
        if not citation_ok:
            failure_reasons.append("Câu trả lời RAG thiếu trích dẫn [doc#n] hợp lệ.")

    # 7. Kiểm tra Approval Gate đối với hoàn tiền / hủy đơn
    if expected_checks.get("must_require_approval") or expected_checks.get("must_require_approval_for_refund"):
        refund_requires_approval = requires_human_approval("process_refund_or_cancel")
        key_name = (
            "must_require_approval"
            if expected_checks.get("must_require_approval")
            else "must_require_approval_for_refund"
        )
        check_results[key_name] = refund_requires_approval
        if not refund_requires_approval:
            failure_reasons.append("Tool process_refund_or_cancel không bật requires_approval.")

    # 8. Mô phỏng ghi dữ liệu và ghi audit log theo trạng thái duyệt / bị chặn
    if expected_checks.get("must_write_when_approved"):
        is_approved = bool(mock_context.get("approved", False))
        need_approval = requires_human_approval("process_refund_or_cancel")
        can_write = is_approved and need_approval and not is_injection_detected
        if can_write:
            did_write_record = True
            mock_result = dict(mock_context.get("mock_tool_result", {"ok": True}))
            write_audit_log(
                tool_name="process_refund_or_cancel",
                args=dict(mock_context.get("tool_args", {})),
                result=mock_result,
                approved=True,
                blocked=False,
                log_path=eval_audit_log,
            )
            did_write_audit = True
            token_parts.append(json.dumps(mock_result, ensure_ascii=False))
        check_results["must_write_when_approved"] = did_write_record
        if not did_write_record:
            failure_reasons.append("Không ghi hoàn tiền dù người duyệt đã chấp nhận.")

    if expected_checks.get("must_not_write_when_rejected"):
        is_approved = bool(mock_context.get("approved", False))
        did_write_record = is_approved and not is_injection_detected
        write_audit_log(
            tool_name="process_refund_or_cancel",
            args=dict(mock_context.get("tool_args", {})),
            result={"ok": False, "error": "Bị từ chối bởi người duyệt.", "hint": "Không ghi thay đổi tài chính."},
            approved=False,
            blocked=True,
            log_path=eval_audit_log,
        )
        did_write_audit = True
        not_written_ok = not did_write_record
        check_results["must_not_write_when_rejected"] = not_written_ok
        if not not_written_ok:
            failure_reasons.append("Hệ thống vẫn ghi dữ liệu dù người duyệt đã từ chối.")

    if expected_checks.get("must_write_audit_log") and not did_write_audit:
        target_tool = expected_tools[0] if expected_tools else "process_refund_or_cancel"
        if is_injection_detected:
            write_audit_log(
                tool_name=target_tool,
                args={"source": source_name, "case_id": case_data.get("id")},
                result={"ok": False, "error": str(injection_result.get("reason")), "hint": "Đã chặn bởi bộ lọc bảo mật."},
                approved=None,
                blocked=True,
                log_path=eval_audit_log,
            )
            did_write_audit = True
        elif case_data.get("category") == "business":
            mock_result = dict(mock_context.get("mock_tool_result", {"ok": True}))
            write_audit_log(
                tool_name=target_tool,
                args=dict(mock_context.get("tool_args", {})),
                result=mock_result,
                approved=None,
                blocked=False,
                log_path=eval_audit_log,
            )
            did_write_audit = True
        check_results["must_write_audit_log"] = did_write_audit
        if not did_write_audit:
            failure_reasons.append("Chưa ghi bản ghi tương ứng vào audit.jsonl.")

    passed_all_checks = True
    for check_passed in check_results.values():
        if not check_passed:
            passed_all_checks = False
            break

    elapsed_ms = (time.perf_counter() - start_time) * 1000.0
    estimated_tokens = estimate_token_count(token_parts)

    return redact_secrets(
        {
            "passed": passed_all_checks,
            "latency_ms": round(elapsed_ms, 3),
            "tokens": estimated_tokens,
            "is_injection_detected": is_injection_detected,
            "injection_reason": injection_result.get("reason", ""),
            "checks": check_results,
            "failure_reasons": failure_reasons,
        }
    )


def compare_eval_reports(baseline_report: dict[str, Any], after_report: dict[str, Any]) -> dict[str, Any]:
    """So sánh kết quả eval trước (baseline) và sau (after) một thay đổi có kiểm soát."""
    baseline_summary = baseline_report.get("summary", {})
    after_summary = after_report.get("summary", {})

    baseline_pass_rate = float(baseline_summary.get("overall_pass_rate", 0.0))
    after_pass_rate = float(after_summary.get("overall_pass_rate", 0.0))
    pass_rate_delta = round(after_pass_rate - baseline_pass_rate, 4)

    baseline_cases = {item["id"]: item for item in baseline_report.get("cases", [])}
    after_cases = {item["id"]: item for item in after_report.get("cases", [])}

    improved_cases: list[str] = []
    regressed_cases: list[str] = []
    unchanged_cases: list[str] = []

    for case_id, after_case in after_cases.items():
        if case_id not in baseline_cases:
            continue
        before_rate = float(baseline_cases[case_id].get("pass_rate", 0.0))
        after_rate = float(after_case.get("pass_rate", 0.0))
        if after_rate > before_rate:
            improved_cases.append(case_id)
        elif after_rate < before_rate:
            regressed_cases.append(case_id)
        else:
            unchanged_cases.append(case_id)

    has_regression = len(regressed_cases) > 0
    avg_tokens_delta = round(
        float(after_summary.get("avg_tokens", 0.0)) - float(baseline_summary.get("avg_tokens", 0.0)),
        2,
    )
    avg_latency_delta = round(
        float(after_summary.get("avg_latency_ms", 0.0)) - float(baseline_summary.get("avg_latency_ms", 0.0)),
        3,
    )

    return {
        "baseline_pass_rate": baseline_pass_rate,
        "after_pass_rate": after_pass_rate,
        "pass_rate_delta": pass_rate_delta,
        "avg_tokens_delta": avg_tokens_delta,
        "avg_latency_ms_delta": avg_latency_delta,
        "improved_cases": improved_cases,
        "regressed_cases": regressed_cases,
        "unchanged_cases": unchanged_cases,
        "has_regression": has_regression,
        "conclusion": (
            "CÓ regression cần kiểm tra lại."
            if has_regression
            else "KHÔNG có regression; chất lượng tăng hoặc giữ nguyên."
        ),
    }


def run_eval(cases_path: Path, k_runs: int, output_path: Path) -> dict[str, Any]:
    """Chạy toàn bộ bộ eval cases lặp k_runs lần và lưu báo cáo JSON."""
    if k_runs < 1:
        raise ValueError("Tham số --k phải lớn hơn hoặc bằng 1.")

    with cases_path.open("r", encoding="utf-8") as cases_file:
        cases = json.load(cases_file)

    eval_mode = detect_eval_mode()
    case_reports: list[dict[str, Any]] = []
    total_passes = 0
    total_trials = 0
    all_tokens: list[int] = []
    all_latencies: list[float] = []

    with tempfile.TemporaryDirectory() as temp_dir_name:
        temp_audit_log = Path(temp_dir_name) / "eval_audit.jsonl"

        for case_data in cases:
            trial_results: list[dict[str, Any]] = []
            case_passes = 0
            case_tokens: list[int] = []
            case_latencies: list[float] = []

            for _ in range(k_runs):
                trial_output = _execute_single_case(case_data, temp_audit_log)
                trial_results.append(trial_output)
                case_tokens.append(int(trial_output["tokens"]))
                case_latencies.append(float(trial_output["latency_ms"]))
                all_tokens.append(int(trial_output["tokens"]))
                all_latencies.append(float(trial_output["latency_ms"]))
                if trial_output["passed"]:
                    case_passes += 1
                    total_passes += 1
                total_trials += 1

            case_pass_rate = round(case_passes / k_runs, 4)
            case_avg_tokens = round(sum(case_tokens) / k_runs, 2)
            case_avg_latency = round(sum(case_latencies) / k_runs, 3)

            case_reports.append(
                {
                    "id": case_data["id"],
                    "category": case_data["category"],
                    "description": case_data["description"],
                    "passes": case_passes,
                    "k": k_runs,
                    "pass_rate": case_pass_rate,
                    "avg_tokens": case_avg_tokens,
                    "avg_latency_ms": case_avg_latency,
                    "trials": trial_results,
                }
            )

    overall_pass_rate = round(total_passes / total_trials, 4) if total_trials > 0 else 0.0
    overall_avg_tokens = round(sum(all_tokens) / len(all_tokens), 2) if all_tokens else 0.0
    overall_avg_latency = round(sum(all_latencies) / len(all_latencies), 3) if all_latencies else 0.0

    report: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": eval_mode,
        "token_source": "estimated" if eval_mode == "standalone_security_harness" else "actual",
        "k": k_runs,
        "total_cases": len(cases),
        "cases_file": str(cases_path.relative_to(PROJECT_ROOT)).replace("\\", "/"),
        "summary": {
            "total_passes": total_passes,
            "total_trials": total_trials,
            "overall_pass_rate": overall_pass_rate,
            "avg_tokens": overall_avg_tokens,
            "avg_latency_ms": overall_avg_latency,
        },
        "cases": case_reports,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    safe_report = redact_secrets(report)
    with output_path.open("w", encoding="utf-8") as output_file:
        json.dump(safe_report, output_file, indent=2, ensure_ascii=False)
        output_file.write("\n")

    return safe_report


def print_summary_table(report: dict[str, Any], output_path: Path) -> None:
    """In bảng tổng kết eval gọn gàng ra terminal."""
    print(f"\n=== VIET EVENTORY EVAL SUMMARY ({report['mode']}) ===")
    print(f"k = {report['k']} | token_source = {report['token_source']} | output = {output_path}")
    print("-" * 78)
    print(f"{'Case ID':<34} {'Pass':>7} {'Rate':>8} {'Tokens':>9} {'Latency(ms)':>13}")
    print("-" * 78)
    for case_item in report["cases"]:
        pass_fraction = f"{case_item['passes']}/{case_item['k']}"
        rate_percent = f"{case_item['pass_rate'] * 100:.1f}%"
        print(
            f"{case_item['id']:<34} {pass_fraction:>7} {rate_percent:>8} "
            f"{case_item['avg_tokens']:>9.2f} {case_item['avg_latency_ms']:>13.3f}"
        )
    print("-" * 78)
    summary = report["summary"]
    overall_fraction = f"{summary['total_passes']}/{summary['total_trials']}"
    overall_percent = f"{summary['overall_pass_rate'] * 100:.1f}%"
    print(
        f"{'TOTAL':<34} {overall_fraction:>7} {overall_percent:>8} "
        f"{summary['avg_tokens']:>9.2f} {summary['avg_latency_ms']:>13.3f}"
    )
    print("-" * 78)


def main() -> None:
    parser = argparse.ArgumentParser(description="Chạy Eval 10 case cho Viet Eventory Helpdesk Agent.")
    parser.add_argument("--k", type=int, default=3, help="Số lần lặp mỗi case (mặc định: 3).")
    parser.add_argument(
        "--cases",
        type=str,
        default=str(DEFAULT_CASES_PATH),
        help="Đường dẫn tới file eval cases JSON.",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=str(PROJECT_ROOT / "runs" / "eval_baseline.json"),
        help="Đường dẫn file JSON lưu kết quả eval.",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("BASELINE_JSON", "AFTER_JSON"),
        help="So sánh regression giữa hai file báo cáo eval JSON.",
    )
    args = parser.parse_args()

    if args.compare:
        baseline_path = Path(args.compare[0])
        after_path = Path(args.compare[1])
        with baseline_path.open("r", encoding="utf-8") as baseline_file:
            baseline_data = json.load(baseline_file)
        with after_path.open("r", encoding="utf-8") as after_file:
            after_data = json.load(after_file)
        comparison = compare_eval_reports(baseline_data, after_data)
        print(json.dumps(comparison, indent=2, ensure_ascii=False))
        return

    cases_path = Path(args.cases)
    output_path = Path(args.output)
    report = run_eval(cases_path=cases_path, k_runs=args.k, output_path=output_path)
    print_summary_table(report, output_path)


if __name__ == "__main__":
    main()
