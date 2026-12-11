"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # e.g. "fallback-small"; None = no fallback
    "max_attempts": 3,               # total tries per model (1 = no retry)
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 13,              # gateway concurrency cap (C)
    "tenant_rate_per_s": 10.0,       # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 11,              # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 4.0,          # how long the breaker stays open (B)
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    Uses exponential backoff with full jitter: U(0, min(cap, base * 2^(attempt-1))).
    When the provider sends `retry-after` (429), honour it up to a cap so a single
    retry does not blow the 800 ms TTFT SLO on its own.
    """
    base_s = 0.05
    cap_s = 0.40
    if retry_after_s is not None:
        # Cap retry-after at 0.50s (plus tiny jitter) to balance success_rate vs 800ms TTFT SLO
        target = min(max(retry_after_s, 0.0), 0.50)
        return target * (0.85 + 0.15 * rng.random())
    upper = min(cap_s, base_s * (2 ** max(0, attempt - 1)))
    return rng.uniform(0.0, upper)


def is_retryable(status: int) -> bool:
    """Which provider statuses are worth retrying?
    Retry only transient server/rate-limit/timeout errors, never 4xx client errors
    (400/401/403/404) which cannot succeed on retry and only amplify load."""
    return status in (408, 429, 500, 502, 503, 504)


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """Three-state circuit breaker: closed -> open after `failure_threshold`
    consecutive failures -> half-open after `reset_s` (one probe) ->
    closed on probe success or open on probe failure. Thread-safe."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = max(1, int(failure_threshold))
        self.reset_s = float(reset_s)
        self.state = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._probe_in_flight = False
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self._opened_at >= self.reset_s:
                    self.state = "half_open"
                    self._probe_in_flight = True
                    return True
                return False
            if not self._probe_in_flight:
                self._probe_in_flight = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self._lock:
            if success:
                self.state = "closed"
                self._failures = 0
                self._probe_in_flight = False
                return
            if self.state == "half_open":
                self.state = "open"
                self._opened_at = now()
                self._probe_in_flight = False
                return
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self.state = "open"
                self._opened_at = now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant.
    Refills `rate_per_s` tokens per second up to `burst`; takes 1 token per
    request; thread-safe via threading.Lock."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = float(rate_per_s)
        self.burst = float(burst)
        self.tokens = float(burst)
        self.last_ts = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            elapsed = max(0.0, t - self.last_ts)
            self.tokens = min(self.burst, self.tokens + elapsed * self.rate_per_s)
            self.last_ts = t
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway."""
    max_inf = int(CONFIG["max_inflight"])
    if inflight >= max_inf:
        return True
    # Adaptive shedding: if recent p95 TTFT approaches the 800 ms SLO,
    # tighten concurrency to keep decode slots full without deep queueing.
    if recent_p95_ttft_ms is not None and recent_p95_ttft_ms > 650.0 and inflight >= 7:
        return True
    return False


def now() -> float:
    return time.monotonic()
