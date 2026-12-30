"""Module RAG chính sách thuần Python (Okapi BM25 lai tiếng Việt) và kiểm chứng trích dẫn."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import sys
import unicodedata
from typing import Any

POLICIES_DIR: Path = Path(__file__).resolve().parent.parent / "data" / "policies"
GOLDEN_FILE: Path = Path(__file__).resolve().parent.parent / "eval" / "rag_golden.json"

MAX_CHUNK_CHARS: int = 1000
BM25_K1: float = 1.5
BM25_B: float = 0.75
WEIGHT_ACCENTED: float = 0.60
WEIGHT_UNACCENTED: float = 0.25
WEIGHT_BIGRAM: float = 0.15
RECALL_THRESHOLD: float = 0.75

# Stopwords tối thiểu: TUYỆT ĐỐI KHÔNG loại từ nghiệp vụ quan trọng
# như "không", "trước", "sau", "ngày", "giờ", "phí", "hủy", "đổi".
_STOPWORDS_ACCENTED: frozenset[str] = frozenset(
    {
        "và",
        "của",
        "là",
        "các",
        "những",
        "này",
        "đó",
        "thì",
        "mà",
        "như",
        "với",
        "tại",
        "ở",
    }
)
_STOPWORDS_UNACCENTED: frozenset[str] = frozenset(
    {
        "va",
        "cua",
        "la",
        "cac",
        "nhung",
        "nay",
        "do",
        "thi",
        "ma",
        "nhu",
        "voi",
        "tai",
        "o",
    }
)

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_CITATION_RE = re.compile(r"(?<![A-Za-z0-9_])doc#\d+(?![0-9])", re.IGNORECASE)
_VALID_DOC_ID_RE = re.compile(r"^doc#\d+$", re.IGNORECASE)


@dataclass(frozen=True)
class PolicyChunk:
    doc_id: str
    source: str
    content: str


@dataclass(frozen=True)
class _BM25Index:
    chunks: list[PolicyChunk]
    accented_tfs: list[Counter[str]]
    accented_lens: list[int]
    accented_avgdl: float
    accented_df: dict[str, int]
    folded_tfs: list[Counter[str]]
    folded_lens: list[int]
    folded_avgdl: float
    folded_df: dict[str, int]
    bigram_tfs: list[Counter[str]]
    bigram_lens: list[int]
    bigram_avgdl: float
    bigram_df: dict[str, int]


_INDEX_CACHE: dict[str, Any] = {"key": None, "index": None}


def _ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def _err(error: str, hint: str) -> dict[str, Any]:
    return {"ok": False, "error": error, "hint": hint}


def normalize_text(text: str) -> str:
    """Chuẩn hóa văn bản về chữ thường, bỏ dấu tiếng Việt (NFD + đ/Đ -> d), gom khoảng trắng."""
    if not isinstance(text, str):
        text = str(text)
    lowered = text.lower().replace("đ", "d")
    decomposed = unicodedata.normalize("NFD", lowered)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", stripped).strip()


def _tokenize_accented(text: str) -> list[str]:
    nfc = unicodedata.normalize("NFC", text).lower()
    tokens = _TOKEN_RE.findall(nfc)
    return [tok for tok in tokens if tok not in _STOPWORDS_ACCENTED]


def _tokenize_folded(text: str) -> list[str]:
    folded = normalize_text(text)
    tokens = _ASCII_TOKEN_RE.findall(folded)
    return [tok for tok in tokens if tok not in _STOPWORDS_UNACCENTED]


def _build_bigrams(tokens: list[str]) -> list[str]:
    if len(tokens) < 2:
        return []
    return [f"{tokens[i]}_{tokens[i + 1]}" for i in range(len(tokens) - 1)]


def _split_oversized_text(header: str, body: str, max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    """Tách văn bản dài theo đoạn \\n\\n, giữ tiêu đề ngữ cảnh cho từng đoạn con."""
    prefix = f"{header}\n" if header else ""
    full_text = f"{prefix}{body}".strip()
    if len(full_text) <= max_chars:
        return [full_text] if full_text else []

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body.strip()) if p.strip()]
    if not paragraphs:
        return [header.strip()] if header.strip() else []

    chunks: list[str] = []
    current_parts: list[str] = []
    current_len = len(prefix)

    for para in paragraphs:
        candidate_len = current_len + (2 if current_parts else 0) + len(para)
        if current_parts and candidate_len > max_chars:
            joined_parts = "\n\n".join(current_parts)
            chunks.append(f"{prefix}{joined_parts}".strip())
            current_parts = []
            current_len = len(prefix)

        if len(prefix) + len(para) > max_chars:
            # Fallback cuối cùng: tách theo từng dòng đơn nếu 1 đoạn quá dài
            lines = [ln.strip() for ln in para.splitlines() if ln.strip()]
            line_buf: list[str] = []
            line_len = len(prefix)
            for line in lines:
                next_len = line_len + (1 if line_buf else 0) + len(line)
                if line_buf and next_len > max_chars:
                    joined_lines = "\n".join(line_buf)
                    chunks.append(f"{prefix}{joined_lines}".strip())
                    line_buf = []
                    line_len = len(prefix)
                if len(prefix) + len(line) > max_chars:
                    available = max(100, max_chars - len(prefix))
                    for start in range(0, len(line), available):
                        piece = line[start : start + available].strip()
                        if piece:
                            chunks.append(f"{prefix}{piece}".strip())
                else:
                    line_buf.append(line)
                    line_len += (1 if len(line_buf) > 1 else 0) + len(line)
            if line_buf:
                joined_lines = "\n".join(line_buf)
                chunks.append(f"{prefix}{joined_lines}".strip())
        else:
            current_parts.append(para)
            current_len += (2 if len(current_parts) > 1 else 0) + len(para)

    if current_parts:
        joined_parts = "\n\n".join(current_parts)
        chunks.append(f"{prefix}{joined_parts}".strip())

    return chunks


def _chunk_markdown_file(path: Path) -> list[PolicyChunk]:
    """Tách 1 file Markdown theo heading ## / ### kèm tiêu đề # cha."""
    raw = path.read_text(encoding="utf-8")
    lines = raw.splitlines()

    h1_title = ""
    h2_title = ""
    section_heading = ""
    section_lines: list[str] = []
    sections: list[tuple[str, str]] = []

    def _flush() -> None:
        body = "\n".join(section_lines).strip()
        if not body:
            return
        header_parts = [p for p in (h1_title, section_heading) if p]
        header = "\n".join(header_parts)
        sections.append((header, body))

    for line in lines:
        match = _HEADING_RE.match(line)
        if match:
            level = len(match.group(1))
            heading_line = f"{match.group(1)} {match.group(2).strip()}"
            if level == 1:
                _flush()
                section_lines = []
                h1_title = heading_line
                h2_title = ""
                section_heading = ""
            elif level == 2:
                _flush()
                section_lines = []
                h2_title = heading_line
                section_heading = heading_line
            else:  # level == 3
                _flush()
                section_lines = []
                if h2_title:
                    section_heading = f"{h2_title}\n{heading_line}"
                else:
                    section_heading = heading_line
        else:
            section_lines.append(line)

    _flush()

    # Fallback nếu file không có heading ##/### hoặc không có heading nào
    if not sections and raw.strip():
        sections.append((h1_title, raw.strip()))

    chunks: list[PolicyChunk] = []
    for header, body in sections:
        for piece in _split_oversized_text(header, body, MAX_CHUNK_CHARS):
            if piece.strip():
                chunks.append(PolicyChunk(doc_id="", source=path.name, content=piece))
    return chunks


def _build_posting_stats(token_lists: list[list[str]]) -> tuple[list[Counter[str]], list[int], float, dict[str, int]]:
    tfs: list[Counter[str]] = []
    lens: list[int] = []
    df: dict[str, int] = {}

    for tokens in token_lists:
        counter = Counter(tokens)
        tfs.append(counter)
        lens.append(len(tokens))
        for term in counter:
            df[term] = df.get(term, 0) + 1

    avgdl = (sum(lens) / len(lens)) if lens else 0.0
    return tfs, lens, avgdl, df


def _load_and_build_index(policies_dir: Path) -> tuple[_BM25Index | None, dict[str, Any] | None]:
    if not policies_dir.exists() or not policies_dir.is_dir():
        return None, _err(
            f"Không tìm thấy thư mục chính sách: {policies_dir}.",
            "Kiểm tra lại đường dẫn POLICIES_DIR hoặc đảm bảo thư mục data/policies đã tồn tại.",
        )

    md_files = sorted(
        (p for p in policies_dir.glob("*.md") if p.is_file()),
        key=lambda p: p.name,
    )
    if not md_files:
        return None, _err(
            f"Thư mục chính sách rỗng (không có file .md): {policies_dir}.",
            "Bổ sung các tài liệu chính sách Markdown (*.md) vào thư mục chính sách.",
        )

    try:
        cache_key = (
            str(policies_dir.resolve()),
            tuple((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in md_files),
        )
    except OSError as exc:
        return None, _err(
            f"Không thể đọc thông tin file chính sách: {exc}.",
            "Kiểm tra quyền đọc của các file trong data/policies.",
        )

    if _INDEX_CACHE["key"] == cache_key and _INDEX_CACHE["index"] is not None:
        return _INDEX_CACHE["index"], None

    raw_chunks: list[PolicyChunk] = []
    for path in md_files:
        try:
            raw_chunks.extend(_chunk_markdown_file(path))
        except (OSError, UnicodeDecodeError) as exc:
            return None, _err(
                f"Không thể đọc tài liệu chính sách '{path.name}': {exc}.",
                "Đảm bảo tài liệu chính sách được lưu bằng mã hóa UTF-8 hợp lệ.",
            )

    if not raw_chunks:
        return None, _err(
            f"Không trích xuất được nội dung nào từ các file .md trong {policies_dir}.",
            "Kiểm tra các file chính sách không bị rỗng.",
        )

    # Gán doc_id cố định cấp corpus (doc#1..doc#N)
    indexed_chunks = [
        PolicyChunk(doc_id=f"doc#{idx}", source=chunk.source, content=chunk.content)
        for idx, chunk in enumerate(raw_chunks, start=1)
    ]

    accented_lists = [_tokenize_accented(chunk.content) for chunk in indexed_chunks]
    folded_lists = [_tokenize_folded(chunk.content) for chunk in indexed_chunks]
    bigram_lists = [_build_bigrams(tokens) for tokens in folded_lists]

    acc_tfs, acc_lens, acc_avgdl, acc_df = _build_posting_stats(accented_lists)
    fol_tfs, fol_lens, fol_avgdl, fol_df = _build_posting_stats(folded_lists)
    big_tfs, big_lens, big_avgdl, big_df = _build_posting_stats(bigram_lists)

    index = _BM25Index(
        chunks=indexed_chunks,
        accented_tfs=acc_tfs,
        accented_lens=acc_lens,
        accented_avgdl=acc_avgdl,
        accented_df=acc_df,
        folded_tfs=fol_tfs,
        folded_lens=fol_lens,
        folded_avgdl=fol_avgdl,
        folded_df=fol_df,
        bigram_tfs=big_tfs,
        bigram_lens=big_lens,
        bigram_avgdl=big_avgdl,
        bigram_df=big_df,
    )
    _INDEX_CACHE["key"] = cache_key
    _INDEX_CACHE["index"] = index
    return index, None


def _bm25_scores(
    query_tokens: list[str],
    doc_tfs: list[Counter[str]],
    doc_lens: list[int],
    avgdl: float,
    df: dict[str, int],
    k1: float = BM25_K1,
    b: float = BM25_B,
) -> list[float]:
    n_docs = len(doc_tfs)
    scores = [0.0] * n_docs
    if n_docs == 0 or avgdl <= 0.0 or not query_tokens:
        return scores

    unique_terms = dict.fromkeys(query_tokens)
    for term in unique_terms:
        doc_freq = df.get(term, 0)
        if doc_freq == 0:
            continue
        idf = math.log((n_docs - doc_freq + 0.5) / (doc_freq + 0.5) + 1.0)
        for idx in range(n_docs):
            tf = doc_tfs[idx].get(term, 0)
            if tf == 0:
                continue
            denom = tf + k1 * (1.0 - b + b * (doc_lens[idx] / avgdl))
            scores[idx] += idf * (tf * (k1 + 1.0)) / denom

    return scores


def search_policy(query: str, top_k: int = 3) -> dict[str, Any]:
    """Tìm kiếm đoạn chính sách/FAQ liên quan nhất bằng Okapi BM25 lai tiếng Việt.

    Trả về Tool Contract chuẩn:
    - Thành công: {"ok": True, "data": [{"doc_id": "doc#N", "source": "file.md", "content": "..."}]}
    - Lỗi: {"ok": False, "error": "...", "hint": "..."}
    """
    if not isinstance(query, str) or not query.strip():
        return _err(
            "Câu truy vấn chính sách (query) phải là chuỗi không rỗng.",
            "Truyền câu hỏi hoặc từ khóa chính sách bằng tiếng Việt (ví dụ: 'chính sách đặt cọc').",
        )

    if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1 or top_k > 10:
        return _err(
            "Tham số top_k phải là số nguyên trong khoảng từ 1 đến 10.",
            "Truyền giá trị top_k nguyên hợp lệ từ 1 đến 10 (mặc định là 3).",
        )

    index, error = _load_and_build_index(POLICIES_DIR)
    if error is not None or index is None:
        return error  # type: ignore[return-value]

    q_accented = _tokenize_accented(query)
    q_folded = _tokenize_folded(query)
    q_bigrams = _build_bigrams(q_folded)

    if not q_accented and not q_folded:
        return _ok([])

    s_acc = _bm25_scores(
        q_accented,
        index.accented_tfs,
        index.accented_lens,
        index.accented_avgdl,
        index.accented_df,
    )
    s_fol = _bm25_scores(
        q_folded,
        index.folded_tfs,
        index.folded_lens,
        index.folded_avgdl,
        index.folded_df,
    )
    s_big = _bm25_scores(
        q_bigrams,
        index.bigram_tfs,
        index.bigram_lens,
        index.bigram_avgdl,
        index.bigram_df,
    )

    ranked: list[tuple[float, int]] = []
    for idx in range(len(index.chunks)):
        score = (
            WEIGHT_ACCENTED * s_acc[idx]
            + WEIGHT_UNACCENTED * s_fol[idx]
            + WEIGHT_BIGRAM * s_big[idx]
        )
        if score > 0.0:
            ranked.append((score, idx))

    if not ranked:
        return _ok([])

    ranked.sort(key=lambda item: (-item[0], item[1]))
    results = [
        {
            "doc_id": index.chunks[idx].doc_id,
            "source": index.chunks[idx].source,
            "content": index.chunks[idx].content,
        }
        for _, idx in ranked[:top_k]
    ]
    return _ok(results)


def verify_citations(answer: str, valid_doc_ids: list[str]) -> dict[str, Any]:
    """Kiểm tra trích dẫn doc#N trong câu trả lời so với danh sách valid_doc_ids."""
    if not isinstance(answer, str) or not answer.strip():
        return {"ok": False, "missing_or_invalid": ["INVALID_ANSWER"]}

    found_raw = _CITATION_RE.findall(answer)
    if not found_raw:
        return {"ok": False, "missing_or_invalid": ["NO_CITATION"]}

    cited: list[str] = list(dict.fromkeys(tok.lower() for tok in found_raw))

    valid_set: set[str] = set()
    if isinstance(valid_doc_ids, (list, tuple, set, frozenset)):
        for item in valid_doc_ids:
            if isinstance(item, str):
                cleaned = item.strip().lower()
                if _VALID_DOC_ID_RE.match(cleaned):
                    valid_set.add(cleaned)

    invalid = [doc_id for doc_id in cited if doc_id not in valid_set]
    return {"ok": len(invalid) == 0, "missing_or_invalid": invalid}


def evaluate_recall(golden_path: Path | str = GOLDEN_FILE, top_k: int = 3) -> dict[str, Any]:
    """Đánh giá Recall@k trên tập golden JSON đối chiếu theo tên file nguồn (.md)."""
    path = Path(golden_path)
    cases = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"Golden set không hợp lệ hoặc rỗng: {path}")

    details: list[dict[str, Any]] = []
    recall_sum = 0.0

    for case in cases:
        case_id = case["id"]
        query = case["query"]
        expected_sources = list(dict.fromkeys(case["expected_sources"]))
        response = search_policy(query, top_k=top_k)

        if response.get("ok"):
            docs = response["data"]
            retrieved_sources = list(dict.fromkeys(doc["source"] for doc in docs))
            doc_ids = [doc["doc_id"] for doc in docs]
        else:
            retrieved_sources = []
            doc_ids = []

        if expected_sources:
            hit_count = len(set(retrieved_sources) & set(expected_sources))
            case_recall = hit_count / len(expected_sources)
        else:
            case_recall = 0.0

        recall_sum += case_recall
        details.append(
            {
                "id": case_id,
                "query": query,
                "expected_sources": expected_sources,
                "retrieved_sources": retrieved_sources,
                "doc_ids": doc_ids,
                "recall": case_recall,
                "hit": case_recall == 1.0,
            }
        )

    recall_at_k = recall_sum / len(details)
    return {
        "top_k": top_k,
        "total_cases": len(details),
        "recall_at_k": recall_at_k,
        "passed_threshold": recall_at_k >= RECALL_THRESHOLD,
        "results": details,
    }


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    try:
        report = evaluate_recall(GOLDEN_FILE, top_k=3)
    except Exception as exc:  # pragma: no cover - CLI safety
        print(f"LỖI đánh giá RAG: {exc}", file=sys.stderr)
        sys.exit(1)

    print(f"=== ĐÁNH GIÁ RAG (Recall@{report['top_k']}) — {report['total_cases']} câu hỏi ===")
    for item in report["results"]:
        status = "PASS" if item["recall"] >= 1.0 else f"PARTIAL/MISS ({item['recall']:.2f})"
        print(f"[{status}] {item['id']}: {item['query']}")
        print(f"  Mong đợi : {item['expected_sources']}")
        print(f"  Thực tế  : {item['retrieved_sources']} | doc_ids={item['doc_ids']}")

    print(
        f"\nRecall@{report['top_k']} = {report['recall_at_k']:.4f} "
        f"(ngưỡng đạt >= {RECALL_THRESHOLD:.2f})"
    )
    if not report["passed_threshold"]:
        print("KẾT LUẬN: KHÔNG ĐẠT ngưỡng Recall@3.", file=sys.stderr)
        sys.exit(1)
    print("KẾT LUẬN: ĐẠT ngưỡng Recall@3.")
