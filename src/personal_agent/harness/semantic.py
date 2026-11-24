from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

EMBEDDING_DIM = 128

# Compact bilingual concept map so paraphrased queries (e.g. "deploy" <-> "发布/部署", "verify" <-> "健康检查/验证")
# share dense vector dimensions even in fully offline mode without an external embedding API.
_CONCEPT_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("concept_deploy", ("deploy", "deployment", "release", "publish", "rollout", "部署", "发布", "上线")),
    ("concept_verify", ("verify", "verification", "health", "healthcheck", "check", "validate", "验证", "健康检查", "校验", "检查")),
    ("concept_error", ("error", "fail", "failed", "failure", "exception", "timeout", "502", "429", "报错", "错误", "失败", "异常", "超时")),
    ("concept_port", ("port", "listen", "bind", "endpoint", "socket", "端口", "监听", "地址")),
    ("concept_env", ("python", "uv", "venv", "pip", "pytest", "dependency", "dependencies", "依赖", "环境", "测试")),
    ("concept_db", ("sqlite", "database", "ledger", "fts", "wal", "schema", "数据库", "账本", "索引")),
    ("concept_auth", ("auth", "token", "key", "secret", "credential", "login", "认证", "密钥", "凭证", "权限")),
    ("concept_config", ("config", "setting", "profile", "model", "gateway", "magpie", "配置", "模型", "网关")),
    ("concept_file", ("file", "attach", "attachment", "blob", "revoke", "document", "文件", "附件", "撤销", "文档")),
)


def _compile_concept_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for concept, aliases in _CONCEPT_GROUPS:
        parts: list[str] = []
        for alias in aliases:
            escaped = re.escape(alias)
            if re.fullmatch(r"[A-Za-z0-9_]+", alias):
                parts.append(rf"\b{escaped}\b")
            else:
                parts.append(escaped)
        compiled.append((concept, re.compile("|".join(parts), re.IGNORECASE)))
    return tuple(compiled)


_CONCEPT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = _compile_concept_patterns()

_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-/]{2,}|[\u4e00-\u9fff]{2,}")
_FACT_SIGNAL_RE = re.compile(
    r"(?:\b(?:port|uv|pytest|sqlite|wal|deploy|deployment|release|rollout|health|healthcheck|"
    r"error|config|endpoint|gateway|magpie|staging|prod)\b|\berr_[a-z0-9_]+\b|"
    r"端口|部署|发布|健康检查|报错|配置)",
    re.IGNORECASE,
)


def extract_salient_terms(text: str, *, max_terms: int = 24) -> list[str]:
    """Extract normalized ASCII/identifier/CJK terms and concept tags for vectors & associative graph."""
    if not text:
        return []
    lowered = text.lower()
    terms: list[str] = []
    seen: set[str] = set()

    def _add(term: str) -> None:
        if term and term not in seen and len(terms) < max_terms:
            seen.add(term)
            terms.append(term)

    for concept, pattern in _CONCEPT_PATTERNS:
        if pattern.search(text):
            _add(concept)

    for raw in _TOKEN_RE.findall(text):
        clean = raw.strip("._-/").lower()
        if len(clean) < 2:
            continue
        if re.fullmatch(r"[\u4e00-\u9fff]+", clean) and len(clean) > 4:
            # Emit 2-char overlapping CJK bigrams so Chinese phrases share graph/vector features
            for i in range(0, min(len(clean) - 1, 12)):
                _add(clean[i : i + 2])
        else:
            _add(clean)
    return terms


def embed_text(text: str, *, dim: int = EMBEDDING_DIM) -> list[float]:
    """Deterministic L2-normalized local dense vector using concept tags + word/char n-grams."""
    vec = [0.0] * dim
    terms = extract_salient_terms(text, max_terms=48)
    if not terms:
        return vec
    for term in terms:
        weight = 2.0 if term.startswith("concept_") else 1.0
        digest = hashlib.blake2b(term.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign * weight
        # Character 3-grams for fuzzy identifier/morphological similarity
        if not term.startswith("concept_") and len(term) >= 4:
            for i in range(min(len(term) - 2, 10)):
                gram = term[i : i + 3]
                gd = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
                gb = int.from_bytes(gd[:4], "little") % dim
                gs = 1.0 if (gd[4] & 1) == 0 else -1.0
                vec[gb] += gs * 0.35

    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return vec
    return [round(v / norm, 5) for v in vec]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return float(sum(x * y for x, y in zip(a, b, strict=True)))


def infer_topic(text: str) -> str:
    """Classify a candidate semantic fact into a stable topic slug for topics/<topic>.md."""
    for concept, pattern in _CONCEPT_PATTERNS:
        if pattern.search(text):
            return concept.removeprefix("concept_")
    return "general"


_QUESTION_PREFIX_RE = re.compile(
    r"^(?:what|which|how|why|where|when|who|whom|whose|does|do|did|is|are|was|were|can|could|would|should|will|have|has)\b"
    r"|^(?:请问|怎么|如何|为什么|为何|哪|什么|是否|能否|能不能|可不可以)",
    re.IGNORECASE,
)
_QUESTION_SUFFIXES = (
    "?", "？", "吗", "嗎", "呢", "对不对", "對不對", "是不是", "对吧", "對吧", "是吧",
    "有没有", "有沒有", "好不好", "行不行",
)


def _is_question_sentence(sentence: str) -> bool:
    s = sentence.strip().rstrip("。.!！…").rstrip()
    if not s:
        return True
    if s.endswith(_QUESTION_SUFFIXES):
        return True
    return bool(_QUESTION_PREFIX_RE.search(s))


_SKILL_BLOCK_RE = re.compile(r"<skill\b[^>]*>.*?</skill>", re.IGNORECASE | re.DOTALL)


def extract_candidate_facts(text: str) -> list[tuple[str, str]]:
    """Deterministically screen committed user turn text for reusable environment/project facts (redacted, no questions/skills)."""
    from ..permissions import redact_audit_text

    if not text or text.startswith("[REDACTED:"):
        return []
    stripped_text = _SKILL_BLOCK_RE.sub(" ", text).strip()
    if not stripped_text:
        return []
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    # Keep sentence-ending punctuation so questions (? / ？) are detected and skipped
    for raw_part in re.split(r"(?<=[。！？!?])|\n+", stripped_text):
        clean = " ".join(raw_part.strip().split())
        if _is_question_sentence(clean):
            continue
        clean = clean.rstrip("。!！")
        if len(clean) < 10 or len(clean) > 200:
            continue
        if not _FACT_SIGNAL_RE.search(clean):
            continue
        safe = redact_audit_text(clean)
        key = safe.lower()
        if key in seen:
            continue
        seen.add(key)
        candidates.append((infer_topic(safe), safe))
        if len(candidates) >= 3:
            break
    return candidates


@dataclass(frozen=True, slots=True)
class RecallHit:
    message_id: str
    session_id: str
    seq: int
    role: str
    preview: str
    score: float
    channels: tuple[str, ...]
    created_at: str


def sync_topic_markdown(topics_dir: Path, topic: str, facts: Sequence[tuple[str, str, str]]) -> Path:
    """Render active semantic facts for a topic to ~/.personal-agent/topics/<ws>/<topic>.md (redacted)."""
    from ..permissions import redact_audit_text

    safe_topic = re.sub(r"[^a-z0-9_-]", "_", topic.lower()).strip("_") or "general"
    topics_dir.mkdir(parents=True, exist_ok=True)
    path = topics_dir / f"{safe_topic}.md"
    lines = [f"# Topic: {safe_topic}", ""]
    for fact_id, fact_text, source_msg_id in facts:
        lines.append(f"- [{fact_id}] {redact_audit_text(fact_text)} (source: `{source_msg_id}`)")
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return path
