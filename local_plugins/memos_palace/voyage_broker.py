"""Hermes-owned, fail-closed Voyage reranking boundary.

This module is inert by default.  It never discovers credentials and accepts
only the dedicated OneCLI proxy route when explicitly enabled.  Callers must
pass candidates after local authorization, temporal filtering, deduplication,
and RRF fusion; this boundary revalidates those properties before transmission.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import os
import shlex
import stat
import time
import urllib.parse
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

import requests

from .router import Candidate


AUTOMATIC_MODEL = "rerank-2.5-lite"
EXPLICIT_MODEL = "rerank-2.5"
VOYAGE_RERANK_URL = "https://api.voyageai.com/v1/rerank"
ONECLI_PROXY_HOST = "127.0.0.1"
ONECLI_PROXY_PORT = 10255
DIRECT_KEY_PLACEHOLDER = "ONECLI_PROXY_PLACEHOLDER_VOYAGE_API_KEY"
PROXY_ENV_KEYS = frozenset({
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
})


class VoyageTransport(Protocol):
    def rerank(
        self,
        *,
        model: str,
        query: str,
        documents: Sequence[str],
        top_k: int,
        timeout_seconds: float,
    ) -> dict[str, Any]: ...


class VoyageTransportError(RuntimeError):
    def __init__(self, reason: str, *, retryable: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


def load_onecli_proxy_environment(path: str | os.PathLike[str]) -> dict[str, str]:
    """Read the owner-only OneCLI proxy file without mutating ambient process env."""
    proxy_path = Path(path)
    try:
        descriptor = os.open(proxy_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_size > 65_536
            ):
                raise VoyageTransportError("unsafe_proxy_environment")
            raw = b""
            while len(raw) <= 65_536:
                block = os.read(descriptor, min(8192, 65_537 - len(raw)))
                if not block:
                    break
                raw += block
        finally:
            os.close(descriptor)
    except (OSError, ValueError) as exc:
        raise VoyageTransportError("proxy_environment_unavailable") from exc
    if len(raw) > 65_536:
        raise VoyageTransportError("unsafe_proxy_environment")

    values: dict[str, str] = {}
    try:
        lines = raw.decode("utf-8", errors="strict").splitlines()
    except UnicodeError as exc:
        raise VoyageTransportError("unsafe_proxy_environment") from exc
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, separator, encoded = line.partition("=")
        name = name.strip()
        if not separator or name not in PROXY_ENV_KEYS:
            continue
        try:
            tokens = shlex.split(encoded.strip(), comments=False, posix=True)
        except ValueError as exc:
            raise VoyageTransportError("unsafe_proxy_environment") from exc
        if name in values or len(tokens) != 1 or not tokens[0]:
            raise VoyageTransportError("unsafe_proxy_environment")
        values[name] = tokens[0]
    if set(values) != set(PROXY_ENV_KEYS):
        raise VoyageTransportError("unsafe_proxy_environment")
    return values


@dataclasses.dataclass(frozen=True)
class VoyageBrokerConfig:
    enabled: bool = False
    automatic_model: str = AUTOMATIC_MODEL
    explicit_model: str = EXPLICIT_MODEL
    automatic_deadline_ms: int = 250
    explicit_deadline_ms: int = 1000
    automatic_candidate_cap: int = 12
    explicit_candidate_cap: int = 30
    automatic_token_limit: int = 12_000
    explicit_token_limit: int = 30_000
    max_retries: int = 1
    failure_threshold: int = 3
    cooldown_seconds: float = 60.0
    daily_request_budget: int = 0
    monthly_request_budget: int = 0
    daily_token_budget: int = 0
    monthly_token_budget: int = 0
    approved_sources: frozenset[str] = frozenset({"memos", "gbrain"})

    def validate(self) -> None:
        if self.automatic_model != AUTOMATIC_MODEL or self.explicit_model != EXPLICIT_MODEL:
            raise ValueError("unapproved Voyage reranker model split")
        if not 1 <= self.automatic_candidate_cap <= 12:
            raise ValueError("automatic candidate cap exceeds contract")
        if not 1 <= self.explicit_candidate_cap <= 30:
            raise ValueError("explicit candidate cap exceeds contract")
        if not 1 <= self.automatic_deadline_ms <= 750:
            raise ValueError("automatic deadline exceeds prefetch contract")
        if not 1 <= self.explicit_deadline_ms <= 1500:
            raise ValueError("explicit deadline exceeds request contract")
        if not self.approved_sources or not self.approved_sources <= {"memos", "gbrain"}:
            raise ValueError("unapproved private provider scope")


@dataclasses.dataclass(frozen=True)
class RerankResult:
    candidates: tuple[Candidate, ...]
    telemetry: dict[str, Any]


class OneCLIVoyageTransport:
    """Exact Voyage wire dialect over the dedicated OneCLI CONNECT proxy."""

    def __init__(self, *, environ: dict[str, str] | None = None) -> None:
        env = dict(os.environ if environ is None else environ)
        proxy = env.get("HTTPS_PROXY") or env.get("https_proxy") or ""
        parsed = urllib.parse.urlsplit(proxy)
        try:
            port = parsed.port
        except ValueError as exc:
            raise VoyageTransportError("unsafe_proxy_binding") from exc
        if (
            parsed.scheme != "http"
            or parsed.hostname != ONECLI_PROXY_HOST
            or port != ONECLI_PROXY_PORT
            or not parsed.username
            or not parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise VoyageTransportError("unsafe_proxy_binding")
        direct_key = (env.get("VOYAGE_API_KEY") or "").strip()
        if direct_key and direct_key != DIRECT_KEY_PLACEHOLDER:
            raise VoyageTransportError("direct_key_forbidden")
        ca_file = env.get("REQUESTS_CA_BUNDLE") or env.get("SSL_CERT_FILE") or ""
        if not ca_file or not Path(ca_file).is_file():
            raise VoyageTransportError("unsafe_ca_binding")
        self._proxy = proxy
        self._ca_file = ca_file

    def rerank(
        self,
        *,
        model: str,
        query: str,
        documents: Sequence[str],
        top_k: int,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        if model not in {AUTOMATIC_MODEL, EXPLICIT_MODEL}:
            raise VoyageTransportError("model_forbidden")
        try:
            response = requests.post(
                VOYAGE_RERANK_URL,
                headers={"Content-Type": "application/json"},
                json={
                    "model": model,
                    "query": query,
                    "documents": list(documents),
                    "top_k": top_k,
                },
                timeout=timeout_seconds,
                allow_redirects=False,
                proxies={"http": self._proxy, "https": self._proxy},
                verify=self._ca_file,
            )
        except requests.Timeout as exc:
            raise TimeoutError("Voyage rerank timeout") from exc
        except requests.RequestException as exc:
            raise VoyageTransportError("network_error", retryable=True) from exc
        if not 200 <= response.status_code < 300:
            if response.status_code == 429:
                raise VoyageTransportError("rate_limited", retryable=True)
            if response.status_code in {500, 502, 503, 504}:
                raise VoyageTransportError("provider_unavailable", retryable=True)
            if response.status_code in {401, 403}:
                raise VoyageTransportError("credential_rejected")
            raise VoyageTransportError("provider_rejected")
        try:
            payload = response.json()
        except ValueError as exc:
            raise VoyageTransportError("malformed_response") from exc
        if not isinstance(payload, dict):
            raise VoyageTransportError("malformed_response")
        return payload


class VoyageRerankBroker:
    """Bounded reranking with exact index validation and RRF fallback."""

    def __init__(
        self,
        transport: VoyageTransport | None = None,
        *,
        config: VoyageBrokerConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self._transport = transport
        self._config = config or VoyageBrokerConfig()
        self._config.validate()
        self._clock = clock
        self._wall_clock = wall_clock
        self._sleeper = sleeper
        self._consecutive_failures = 0
        self._open_until = 0.0
        self._day_key = -1
        self._month_key = -1
        self._day_requests = self._month_requests = 0
        self._day_tokens = self._month_tokens = 0

    def rerank(
        self,
        query: str,
        candidates: Sequence[Candidate],
        *,
        request_class: str,
        top_k: int,
        remaining_ms: int | None = None,
    ) -> RerankResult:
        started = self._clock()
        explicit = request_class in {"explicit", "high_value"}
        candidate_cap = self._config.explicit_candidate_cap if explicit else self._config.automatic_candidate_cap
        bounded = tuple(candidates[: min(max(0, top_k), candidate_cap)])
        model = self._config.explicit_model if explicit else self._config.automatic_model
        token_limit = self._config.explicit_token_limit if explicit else self._config.automatic_token_limit
        deadline_ms = self._config.explicit_deadline_ms if explicit else self._config.automatic_deadline_ms
        if remaining_ms is not None:
            deadline_ms = min(deadline_ms, max(0, remaining_ms))
        base = {
            "request_class": "explicit" if explicit else "automatic",
            "model": model,
            "candidate_count": len(bounded),
            "allowed_candidate_count": len(bounded),
            "queue_ms": 0,
            "attempts": 0,
        }
        # Disabled means no provider boundary is crossed, so preserve the caller's
        # existing RRF order exactly. Authorization is revalidated before any
        # enabled transport receives text.
        if not self._config.enabled or self._transport is None:
            return self._fallback(bounded, base, "disabled", started)
        locally_allowed = tuple(candidate for candidate in bounded if self._locally_authorized(candidate))
        base["allowed_candidate_count"] = len(locally_allowed)
        principals = {(candidate.tenant, candidate.principal) for candidate in locally_allowed}
        if len(locally_allowed) != len(bounded) or len(principals) > 1:
            return self._fallback(locally_allowed, base, "authorization_rejected", started)
        if any(not self._provider_scope_approved(candidate) for candidate in locally_allowed):
            return self._fallback(locally_allowed, base, "provider_scope_rejected", started)
        if not query.strip() or not locally_allowed:
            return self._fallback(locally_allowed, base, "empty_request", started)
        if deadline_ms <= 0:
            return self._fallback(locally_allowed, base, "deadline", started)
        if self._clock() < self._open_until:
            return self._fallback(locally_allowed, base, "circuit_open", started)
        documents = tuple(candidate.text for candidate in locally_allowed)
        token_estimate = max(1, (len(query) + sum(len(item) for item in documents) + 2) // 3)
        base["token_estimate"] = token_estimate
        if token_estimate > token_limit:
            return self._fallback(locally_allowed, base, "token_limit", started)
        if not self._budget_available(token_estimate):
            return self._fallback(locally_allowed, base, "budget_exhausted", started)

        deadline_at = started + max(0.001, deadline_ms / 1000.0)
        last_reason = "provider_error"
        for attempt in range(1, max(1, self._config.max_retries + 1) + 1):
            remaining = deadline_at - self._clock()
            if remaining <= 0:
                last_reason = "deadline"
                break
            base["attempts"] = attempt
            self._record_request(token_estimate)
            try:
                payload = self._transport.rerank(
                    model=model,
                    query=query,
                    documents=documents,
                    top_k=len(documents),
                    timeout_seconds=remaining,
                )
                ranked = self._map_response(payload, locally_allowed)
            except TimeoutError:
                last_reason, retryable = "timeout", False
            except VoyageTransportError as exc:
                last_reason, retryable = exc.reason, exc.retryable
            except Exception:
                last_reason, retryable = "provider_error", False
            else:
                self._consecutive_failures = 0
                return RerankResult(ranked, {
                    **base,
                    "outcome": "reranked",
                    "fallback_reason": "",
                    "elapsed_ms": int((self._clock() - started) * 1000),
                    "budget_counters": self._budget_counters(),
                })
            if not retryable or attempt > self._config.max_retries:
                break
            backoff = min(0.05 * (2 ** (attempt - 1)), max(0.0, deadline_at - self._clock()))
            if backoff <= 0:
                last_reason = "deadline"
                break
            self._sleeper(backoff)
        self._record_failure()
        return self._fallback(locally_allowed, base, last_reason, started)

    def _locally_authorized(self, candidate: Candidate) -> bool:
        return bool(
            candidate.authorized
            and str(candidate.item_id or "").strip()
            and str(candidate.source or "").strip()
            and str(candidate.canonical_uri or "").strip()
            and str(candidate.tenant or "").strip()
            and str(candidate.principal or "").strip()
            and str(candidate.access_scope or "").strip()
            and str(candidate.provenance or "").strip()
            and str(candidate.text or "").strip()
            and self._temporally_valid(candidate)
        )

    def _temporally_valid(self, candidate: Candidate) -> bool:
        now = dt.datetime.fromtimestamp(self._wall_clock(), tz=dt.UTC)

        def parsed(value: str) -> dt.datetime | None | bool:
            raw = str(value or "").strip()
            if not raw:
                return None
            try:
                result = dt.datetime.fromisoformat(raw)
            except ValueError:
                return False
            if result.tzinfo is None:
                result = result.replace(tzinfo=dt.UTC)
            return result.astimezone(dt.UTC)

        valid_from = parsed(candidate.valid_from)
        valid_until = parsed(candidate.valid_until)
        if valid_from is False or valid_until is False:
            return False
        return not (
            isinstance(valid_from, dt.datetime) and valid_from > now
            or isinstance(valid_until, dt.datetime) and valid_until <= now
        )

    def _provider_scope_approved(self, candidate: Candidate) -> bool:
        sources = set(candidate.fused_sources or (candidate.source,))
        return bool(sources) and sources <= set(self._config.approved_sources)

    @staticmethod
    def _map_response(payload: dict[str, Any], fallback: tuple[Candidate, ...]) -> tuple[Candidate, ...]:
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or len(rows) != len(fallback):
            raise VoyageTransportError("partial_response")
        seen: set[int] = set()
        scored: list[tuple[float, int, Candidate]] = []
        for row in rows:
            if not isinstance(row, dict):
                raise VoyageTransportError("malformed_response")
            index, score = row.get("index"), row.get("relevance_score")
            if not isinstance(index, int) or isinstance(index, bool) or index < 0 or index >= len(fallback) or index in seen:
                raise VoyageTransportError("malformed_index")
            if not isinstance(score, (int, float)) or isinstance(score, bool):
                raise VoyageTransportError("malformed_score")
            seen.add(index)
            scored.append((float(score), index, fallback[index]))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return tuple(candidate for _, _, candidate in scored)

    def _roll_budget_windows(self) -> None:
        epoch = int(self._wall_clock())
        day_key = epoch // 86_400
        tm = time.gmtime(epoch)
        month_key = tm.tm_year * 12 + tm.tm_mon
        if day_key != self._day_key:
            self._day_key, self._day_requests, self._day_tokens = day_key, 0, 0
        if month_key != self._month_key:
            self._month_key, self._month_requests, self._month_tokens = month_key, 0, 0

    def _budget_available(self, tokens: int) -> bool:
        self._roll_budget_windows()
        c = self._config
        return not (
            (c.daily_request_budget > 0 and self._day_requests >= c.daily_request_budget)
            or (c.monthly_request_budget > 0 and self._month_requests >= c.monthly_request_budget)
            or (c.daily_token_budget > 0 and self._day_tokens + tokens > c.daily_token_budget)
            or (c.monthly_token_budget > 0 and self._month_tokens + tokens > c.monthly_token_budget)
        )

    def _record_request(self, tokens: int) -> None:
        self._roll_budget_windows()
        self._day_requests += 1
        self._month_requests += 1
        self._day_tokens += tokens
        self._month_tokens += tokens

    def _record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= max(1, self._config.failure_threshold):
            self._open_until = self._clock() + max(0.0, self._config.cooldown_seconds)

    def _budget_counters(self) -> dict[str, int]:
        self._roll_budget_windows()
        return {
            "daily_requests": self._day_requests,
            "monthly_requests": self._month_requests,
            "daily_estimated_tokens": self._day_tokens,
            "monthly_estimated_tokens": self._month_tokens,
        }

    def _fallback(self, candidates: tuple[Candidate, ...], base: dict[str, Any], reason: str, started: float) -> RerankResult:
        return RerankResult(candidates, {
            **base,
            "outcome": "fallback",
            "fallback_reason": reason,
            "elapsed_ms": int((self._clock() - started) * 1000),
            "budget_counters": self._budget_counters(),
        })
