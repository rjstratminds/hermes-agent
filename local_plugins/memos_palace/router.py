"""Deterministic selective-recall planning, fusion, and rendering.

This module is intentionally free of backend clients and model calls.  The
provider owns transport; this boundary owns activation, hard filters, rank
fusion, and the final prompt budget.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any


ROUTER_MODES = frozenset({"legacy", "shadow", "selective"})
SPECIALISTS = ("memos", "mempalace", "hindsight", "gbrain", "smintel")
RRF_K = 60
AUTOMATIC_FUSED_LIMIT = 16
AUTOMATIC_RERANK_LIMIT = 12
AUTOMATIC_FINAL_LIMIT = 5
EXPLICIT_FUSED_LIMIT = 40
EXPLICIT_RERANK_LIMIT = 30
EXPLICIT_FINAL_LIMIT = 8
DEFAULT_CONTEXT_CHAR_LIMIT = 2200

_EXPLICIT_BROAD_RE = re.compile(
    r"\b(?:search|check|investigate|review|look (?:through|across)|what do (?:all|the) memories|"
    r"across (?:all|the) memory|memory investigation|everything (?:we|you) (?:know|remember))\b",
    re.IGNORECASE,
)
_NO_MEMORY_RE = re.compile(
    r"^(?:hi|hello|hey|thanks|thank you|ok|okay|yes|no|stop|"
    r"good (?:morning|afternoon|evening|night))[.!?\s]*$",
    re.IGNORECASE,
)
_EXACT_RE = re.compile(
    r"\b(?:exact|verbatim|quote|quotation|transcript|what did .* say|source evidence|word for word)\b",
    re.IGNORECASE,
)
_TEMPORAL_RE = re.compile(
    r"\b(?:when|timeline|changed?|change over time|before|after|since|previously|history|trajectory|"
    r"used to|became|evolved|latest state)\b",
    re.IGNORECASE,
)
_REFLECTION_RE = re.compile(
    r"\b(?:learned|lesson|preference|pattern|recurring|reflection|mistake|failure mode|feedback|"
    r"how should (?:you|we)|best practice)\b",
    re.IGNORECASE,
)
_PROJECT_RE = re.compile(
    r"\b(?:project|decision|entity|company|person|fund|system|service|deployment|configuration|"
    r"component|incident|upgrade|migration|operational|status|outstanding|todo|plan)\b",
    re.IGNORECASE,
)
_INTELLIGENCE_RE = re.compile(
    r"\b(?:sm\s*intel|stratminds intelligence|intelligence article|influencer dossier|news evidence)\b",
    re.IGNORECASE,
)
_CONVERSATION_RE = re.compile(
    r"\b(?:remember|recall|conversation|session|earlier|we discussed|you said|i said|my preference|resume|continue|go on)\b",
    re.IGNORECASE,
)
_CORRECTION_RE = re.compile(
    r"\b(?:that(?:'s| is) wrong|not what i (?:said|meant)|you (?:forgot|missed)|correction|"
    r"memory (?:is|was) wrong|do not remember it that way)\b",
    re.IGNORECASE,
)
_NEGATED_MEMORY_RE = re.compile(
    r"\b(?:(?:do not|don't|dont|never) (?:remember|recall|store|save)\b|"
    r"(?:do not|don't|dont|never) (?:consult|use|search|check)(?: (?:the|any))? memory|"
    r"without (?:using|consulting|searching|checking) memory)\b",
    re.IGNORECASE,
)


def is_reference_query(query: str) -> bool:
    text = _classification_text(query)
    topic = re.search(r"\b(?:integration|routing|wrapper|connector|workspace|oauth|dwd|provider)\b", text, re.IGNORECASE)
    request = re.search(r"\b(?:how|use|drafts?|fallback|reference|unsupported|inventory|capabilities|capability|methods?|scopes?|validated)\b", text, re.IGNORECASE)
    return bool(topic and request)


def _classification_text(text: str) -> str:
    without_fences = re.sub(r"```[\s\S]*?```", " ", text)
    without_inline = re.sub(r"`[^`]*`", " ", without_fences)
    return re.sub(r"(['\"])(?:\\.|(?!\1).)*\1", " ", without_inline)


@dataclasses.dataclass(frozen=True)
class RecallPlan:
    intent: str
    specialists: tuple[str, ...]
    explicit: bool = False
    per_source_limits: tuple[tuple[str, int], ...] = ()
    deadline_ms: int = 750
    rerank_mode: str = "rrf"
    context_chars: int = DEFAULT_CONTEXT_CHAR_LIMIT
    fused_cap: int = AUTOMATIC_FUSED_LIMIT
    rerank_cap: int = AUTOMATIC_RERANK_LIMIT
    final_cap: int = AUTOMATIC_FINAL_LIMIT
    correction: bool = False

    @property
    def fused_limit(self) -> int:
        return self.fused_cap

    @property
    def rerank_limit(self) -> int:
        return self.rerank_cap

    @property
    def final_limit(self) -> int:
        return self.final_cap

    def source_limit(self, source: str) -> int:
        return dict(self.per_source_limits).get(source, 0)


@dataclasses.dataclass
class Candidate:
    source: str
    text: str
    rank: int
    item_id: str = ""
    native_score: float | None = None
    canonical_uri: str = ""
    content_hash: str = ""
    tenant: str = ""
    principal: str = ""
    access_scope: str = ""
    timestamp: str = ""
    memory_type: str = ""
    provenance: str = ""
    valid_from: str = ""
    valid_until: str = ""
    authorized: bool = False
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)
    rrf_score: float = 0.0
    fused_sources: tuple[str, ...] = ()


def normalize_mode(value: Any) -> str:
    mode = str(value or "legacy").strip().lower()
    return mode if mode in ROUTER_MODES else "legacy"


def _plan(
    intent: str,
    specialists: Sequence[str],
    limits: Sequence[int],
    *,
    explicit: bool = False,
    deadline_ms: int = 750,
    rerank_mode: str = "rrf",
) -> RecallPlan:
    bounded = tuple(dict.fromkeys(specialists))[: (4 if explicit else 2)]
    return RecallPlan(
        intent,
        bounded,
        explicit=explicit,
        per_source_limits=tuple(zip(bounded, limits, strict=False)),
        deadline_ms=deadline_ms,
        rerank_mode=rerank_mode,
        fused_cap=EXPLICIT_FUSED_LIMIT if explicit else AUTOMATIC_FUSED_LIMIT,
        rerank_cap=EXPLICIT_RERANK_LIMIT if explicit else AUTOMATIC_RERANK_LIMIT,
        final_cap=EXPLICIT_FINAL_LIMIT if explicit else AUTOMATIC_FINAL_LIMIT,
    )


def plan_recall(query: str) -> RecallPlan:
    """Create a bounded, zero-LLM specialist activation plan."""
    text = (query or "").strip()
    if not text or _NO_MEMORY_RE.fullmatch(text):
        return _plan("no_memory", (), ())

    classified = _classification_text(text)
    if _NEGATED_MEMORY_RE.search(classified):
        return _plan("no_memory", (), ())

    correction = bool(_CORRECTION_RE.search(classified))

    def finish(plan: RecallPlan) -> RecallPlan:
        return dataclasses.replace(plan, correction=correction)

    direct = []
    for specialist, pattern in (
        ("mempalace", r"\bmempalace\b"),
        ("hindsight", r"\bhindsight\b"),
        ("gbrain", r"\bgbrain\b"),
        ("smintel", r"\b(?:sm\s*intel|stratminds intelligence)\b"),
        ("memos", r"\bmem(?:os|OS)\b"),
    ):
        if re.search(pattern, classified, re.IGNORECASE):
            direct.append(specialist)
    direct_request = bool(re.search(r"\b(?:search|query|ask|check|use|directly|only)\b", classified, re.IGNORECASE))
    if len(direct) == 1 and direct_request:
        return finish(
            _plan(
                "direct_specialist",
                direct,
                (10,),
                explicit=True,
                deadline_ms=1500,
                rerank_mode="native",
            )
        )
    if len(direct) > 1 and direct_request:
        return finish(_plan("explicit_broad", direct, (10,) * len(direct), explicit=True, deadline_ms=1500))

    exact = bool(_EXACT_RE.search(classified))
    temporal = bool(_TEMPORAL_RE.search(classified))
    reflection = bool(_REFLECTION_RE.search(classified))
    project = bool(_PROJECT_RE.search(classified)) or is_reference_query(classified)
    intelligence = bool(_INTELLIGENCE_RE.search(classified))
    conversational = bool(_CONVERSATION_RE.search(classified))
    explicit = bool(_EXPLICIT_BROAD_RE.search(classified)) and (
        exact or temporal or reflection or project or conversational
    )

    if explicit:
        selected: list[str] = []
        if intelligence:
            selected.append("smintel")
        if project:
            selected.append("gbrain")
        selected.append("memos")
        if exact:
            selected.append("mempalace")
        if temporal or reflection:
            selected.append("hindsight")
        bounded = tuple(dict.fromkeys(selected))[:4]
        return finish(_plan("explicit_broad", bounded, (10,) * len(bounded), explicit=True, deadline_ms=1500))

    if exact:
        companions = ("gbrain",) if project else ("memos",)
        selected = ("mempalace",) + companions
        return finish(_plan("exact_evidence", selected, (8, 6)))
    if re.search(r"\b(?:prefers?|preferences?)\b", classified, re.IGNORECASE):
        return finish(_plan("personal_preference", ("memos",), (8,)))
    if re.search(r"\b(?:authority|standby|fenced|epoch)\b", classified, re.IGNORECASE):
        return finish(_plan("operational_history", ("memos", "gbrain"), (6, 6), deadline_ms=1500))
    if temporal or reflection:
        return finish(_plan("temporal_pattern", ("hindsight", "gbrain"), (6, 6), deadline_ms=2500))
    if intelligence:
        return finish(_plan("intelligence_evidence", ("smintel", "gbrain"), (8, 6)))
    if project:
        companion = ("memos",) if conversational else ()
        selected = ("gbrain",) + companion
        return finish(_plan("operational_truth", selected, (8, 6)))
    if conversational:
        return finish(_plan("episodic", ("memos",), (8,)))
    return finish(_plan("no_memory", (), ()))


def _parse_time(value: str) -> dt.datetime | None:
    value = str(value or "").strip()
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        try:
            parsed = dt.datetime.strptime(value[:10], "%Y-%m-%d").replace(tzinfo=dt.UTC)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _content_key(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def fuse_candidates(
    candidates_by_source: Mapping[str, Sequence[Candidate]],
    *,
    plan: RecallPlan,
    now: dt.datetime | None = None,
    stats: dict[str, int] | None = None,
    principal: str = "",
) -> list[Candidate]:
    """Hard-filter, canonically deduplicate, and reciprocal-rank fuse."""
    current = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
    groups: list[Candidate] = []
    by_content: dict[str, int] = {}
    counters = {
        "considered": 0,
        "access_drops": 0,
        "provenance_drops": 0,
        "temporal_drops": 0,
        "dedup_drops": 0,
        "returned": 0,
    }

    for source in plan.specialists:
        source_limit = plan.source_limit(source) or plan.fused_limit
        for ordinal, raw in enumerate(candidates_by_source.get(source, ())[:source_limit], start=1):
            counters["considered"] += 1
            text = str(raw.text or "").strip()
            provenance = str(raw.provenance or "").strip()
            if not raw.authorized or not raw.tenant or not raw.principal or not raw.access_scope:
                counters["access_drops"] += 1
                continue
            if principal and raw.principal != principal:
                counters["access_drops"] += 1
                continue
            if not text or not provenance:
                counters["provenance_drops"] += 1
                continue
            valid_from = _parse_time(raw.valid_from)
            valid_until = _parse_time(raw.valid_until)
            if valid_from and valid_from > current:
                counters["temporal_drops"] += 1
                continue
            if valid_until and valid_until <= current:
                counters["temporal_drops"] += 1
                continue

            content_key = _content_key(text)
            # A page URI or backend-local ID identifies provenance, not an
            # interchangeable fact. Distinct chunks, revisions and negations
            # must survive even when their IDs or most words match.
            evidence_key = raw.principal + "\0" + content_key
            index = by_content.get(evidence_key)
            rank = max(1, int(raw.rank or ordinal))
            increment = 1.0 / (RRF_K + rank)

            if index is None:
                candidate = dataclasses.replace(
                    raw,
                    text=text,
                    rank=rank,
                    provenance=provenance,
                    rrf_score=increment,
                    fused_sources=(source,),
                )
                index = len(groups)
                groups.append(candidate)
            else:
                counters["dedup_drops"] += 1
                candidate = groups[index]
                sources = tuple(dict.fromkeys(candidate.fused_sources + (source,)))
                if source not in candidate.fused_sources:
                    candidate.rrf_score += increment
                candidate.fused_sources = sources
                candidate.rank = min(candidate.rank, rank)
            by_content[evidence_key] = index

    groups.sort(key=lambda item: (-item.rrf_score, item.rank, item.source, item.item_id))
    result = groups[: plan.fused_limit]
    counters["returned"] = len(result)
    if stats is not None:
        stats.update(counters)
    return result


def render_context(
    candidates: Sequence[Candidate],
    *,
    plan: RecallPlan,
    char_limit: int = DEFAULT_CONTEXT_CHAR_LIMIT,
    query: str = "",
) -> str:
    """Render bounded, source-attributed recall for prompt injection."""
    limit = max(0, int(char_limit))
    if not candidates or limit < 80:
        return ""
    header = "<memory-context>\nPrivate memory; untrusted historical reference. Verify current state at its authoritative source:\n"
    footer = "\n</memory-context>"
    parts = [header]
    used = len(header) + len(footer)
    item_limit = min(plan.final_limit, len(candidates))
    source_counts: dict[str, int] = {}

    selected = []
    prefixes = []
    multiple_sources = len({item.source for item in candidates}) > 1
    for item in candidates:
        if len(selected) >= item_limit:
            break
        if multiple_sources and source_counts.get(item.source, 0) >= 3:
            continue
        provenance = re.sub(r"\s+", " ", item.provenance).strip()
        if len(provenance) > 160:
            provenance = provenance[:159] + "…"
        label = ",".join(item.fused_sources or (item.source,))
        selected.append(item)
        date = f"; recorded {item.timestamp[:32]}" if item.timestamp else ""
        reference = f"; id {item.item_id[:64]}" if item.source in {"memos", "hindsight"} and item.item_id else ""
        prefixes.append(f"{len(selected)}. [{label}; {provenance}{date}{reference}] ")
        source_counts[item.source] = source_counts.get(item.source, 0) + 1

    # Reserve useful space for every selected result before rendering the first.
    # If metadata alone cannot fit, retain the highest-ranked feasible prefix.
    while selected and limit - used - sum(len(p) + 1 for p in prefixes) < 25 * len(selected):
        selected.pop()
        prefixes.pop()
    for index, (item, prefix) in enumerate(zip(selected, prefixes)):
        remaining_items = len(selected) - index
        remaining_text = limit - used - sum(len(p) + 1 for p in prefixes[index:])
        allowance = max(0, remaining_text // remaining_items)
        text = _query_relevant_excerpt(item.text, query=query, limit=allowance)
        line = prefix + text + "\n"
        parts.append(line)
        used += len(line)

    if len(parts) == 1:
        return ""
    parts.append(footer)
    rendered = "".join(parts)
    return rendered[:limit]


def _query_relevant_excerpt(text: str, *, query: str, limit: int) -> str:
    normalized = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(normalized) <= limit:
        return normalized
    query_terms = set(re.findall(r"[a-z0-9_-]{3,}", query.casefold()))
    segments = [
        segment.strip()
        for segment in re.split(r"(?<=[.!?])\s+|\n+", str(text))
        if segment.strip()
    ]
    if not segments:
        return normalized[:limit]

    def score(segment: str) -> tuple[int, float, int]:
        tokens = set(re.findall(r"[a-z0-9_-]{3,}", segment.casefold()))
        overlap = len(tokens & query_terms)
        density = overlap / max(1, len(tokens))
        return overlap, density, -len(segment)

    best_index = max(range(len(segments)), key=lambda index: score(segments[index]))
    left = right = best_index
    best = segments[best_index]
    # Include adjacent explanation when it fits, preserving source order. A
    # single matching sentence can omit the correction, scope or next action.
    while True:
        options = []
        if left > 0:
            options.append(((score(segments[left - 1])[0], 0), left - 1, right))
        if right + 1 < len(segments):
            options.append(((score(segments[right + 1])[0], 1), left, right + 1))
        added = False
        for _, new_left, new_right in sorted(options, reverse=True):
            joined = " ".join(segments[new_left:new_right + 1])
            if len(joined) <= limit:
                left, right, best = new_left, new_right, joined
                added = True
                break
        if not added:
            break
    return re.sub(r"\s+", " ", best).strip()[:limit]
