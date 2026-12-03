"""Retry-storm simulator: how retries, timeouts and circuit breakers turn a short slowdown into an outage.

A chain of services (client -> edge -> ... -> database) is simulated as a fluid queueing model in 100 ms ticks.
Every caller->callee edge has its own timeout, retry count, backoff, jitter, retry budget and circuit breaker.
Retries are tracked per attempt number, so 3 retries at each of 3 layers really can become 4^3 = 64 attempts.

Key mechanics that make retry storms real:
- timed-out requests still sit in the queue and still get processed (wasted work),
- every attempt at layer i calls layer i+1, which retries again (multiplicative amplification),
- once a queue is longer than the caller's timeout, *everything* times out, retries keep the load high, and the
  system can stay down after the original fault is gone (metastable failure).
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

DT = 0.1


class SimError(ValueError):
    pass


@dataclass
class Tier:
    name: str
    capacity_rps: float
    base_ms: float = 20.0
    max_queue_s: float = 2.0  # queue limit, in seconds of work; beyond it requests are rejected


@dataclass
class Edge:
    """Policy of the caller that calls a tier."""

    timeout_ms: float = 1000.0
    retries: int = 3
    backoff_ms: float = 0.0  # base of exponential backoff (attempt k waits backoff * 2^k)
    jitter: bool = False  # full jitter: wait uniformly in [0, backoff]
    budget_ratio: float | None = None  # retries allowed per first attempt (e.g. 0.1), None = unlimited
    breaker: bool = False  # circuit breaker: open at > 50 % failures, fail fast for open_s
    open_s: float = 5.0


@dataclass
class Fault:
    tier: int = -1  # index of the tier that degrades (-1 = deepest)
    start_s: float = 60.0
    duration_s: float = 30.0
    capacity_factor: float = 0.35  # capacity during the fault, as a share of normal
    extra_ms: float = 0.0  # added latency during the fault


@dataclass
class Scenario:
    tiers: list[Tier]
    edges: list[Edge]  # edges[i] = policy of the caller of tiers[i]; edges[0] is the client
    client_rps: float = 300.0
    duration_s: float = 240.0
    fault: Fault = field(default_factory=Fault)

    def validate(self) -> None:
        if not 1 <= len(self.tiers) <= 6:
            raise SimError("1 to 6 tiers")
        if len(self.edges) != len(self.tiers):
            raise SimError("need one edge policy per tier (edges[0] is the client)")
        if not 0 < self.client_rps <= 100_000:
            raise SimError("client_rps must be in (0, 100000]")
        if not 30 <= self.duration_s <= 1800:
            raise SimError("duration_s must be 30-1800")
        for t in self.tiers:
            if t.capacity_rps <= 0 or t.base_ms < 0 or t.max_queue_s <= 0:
                raise SimError(f"tier {t.name}: capacity > 0, base_ms >= 0, max_queue_s > 0")
        for e in self.edges:
            if e.timeout_ms <= 0 or not 0 <= e.retries <= 10 or e.backoff_ms < 0:
                raise SimError("edge: timeout > 0, retries 0-10, backoff >= 0")
            if e.budget_ratio is not None and not 0 <= e.budget_ratio <= 10:
                raise SimError("edge: budget_ratio 0-10")
        f = self.fault
        if not -len(self.tiers) <= f.tier < len(self.tiers):
            raise SimError("fault.tier out of range")
        if not 0 <= f.capacity_factor <= 1 or f.duration_s < 0 or f.start_s < 0 or f.extra_ms < 0:
            raise SimError("fault: capacity_factor 0-1, times >= 0")


def p_slow(mean_s: float, timeout_s: float, sigma: float = 0.5) -> float:
    """P(latency > timeout) when latency is log-normal with the given mean."""
    if mean_s <= 0:
        return 0.0
    mu = math.log(mean_s) - sigma * sigma / 2
    z = (math.log(timeout_s) - mu) / sigma
    return 0.5 * math.erfc(z / math.sqrt(2))


def simulate(sc: Scenario) -> dict:
    sc.validate()
    n = len(sc.tiers)
    T = int(sc.duration_s / DT)
    ftier = sc.fault.tier % n
    f0, f1 = int(sc.fault.start_s / DT), int((sc.fault.start_s + sc.fault.duration_s) / DT)
    # per-edge, per-attempt-number future arrival buffers
    buf = [[[0.0] * (T + 1) for _ in range(e.retries + 1)] for e in sc.edges]
    Q = [0.0] * n
    p_logical = [0.0] * n  # failure rate of a logical call into tier i (after retries), as seen by its caller
    lat_logical = [t.base_ms / 1000 for t in sc.tiers]
    p_ema = [0.0] * n
    open_until = [-1] * n
    tokens = [0.0] * n
    rec = {
        "success": [],
        "sent": [[] for _ in range(n)],
        "wait_ms": [[] for _ in range(n)],
        "open": [[] for _ in range(n)],
    }
    tot = {"client": 0.0, "ok": 0.0, "processed": [0.0] * n, "wasted": [0.0] * n, "sent": [0.0] * n}
    peak = [0.0] * n
    for t in range(T):
        upstream_processed = sc.client_rps * DT
        new_p, new_lat = p_logical[:], lat_logical[:]
        for i in range(n):
            tier, e = sc.tiers[i], sc.edges[i]
            first = upstream_processed
            buf[i][0][t] += first
            # retry budget: earn tokens with first attempts, spend them on retries
            if e.budget_ratio is not None:
                tokens[i] = min(tokens[i] + e.budget_ratio * first, max(10.0, e.budget_ratio * first * 100))
            att = [buf[i][k][t] for k in range(e.retries + 1)]
            dropped = 0.0
            want_retries = sum(att[1:])
            if e.budget_ratio is not None:
                want = want_retries
                if want > tokens[i]:
                    scale = tokens[i] / want if want else 0.0
                    dropped = want * (1 - scale)
                    att = [att[0]] + [a * scale for a in att[1:]]
                    tokens[i] = 0.0
                else:
                    tokens[i] -= want
            is_open = e.breaker and t < open_until[i]
            total_att = sum(att)
            if is_open:
                sent, rej_frac = 0.0, 1.0
            else:
                sent = total_att
                rej_frac = 0.0
            cap = tier.capacity_rps * (sc.fault.capacity_factor if i == ftier and f0 <= t < f1 else 1.0)
            extra = sc.fault.extra_ms / 1000 if i == ftier and f0 <= t < f1 else 0.0
            Q[i] += sent
            qmax = tier.max_queue_s * tier.capacity_rps
            if Q[i] > qmax:
                rejected = Q[i] - qmax
                Q[i] = qmax
                rej_frac = rejected / sent if sent else 0.0
            processed = min(Q[i], cap * DT)
            Q[i] -= processed
            wait = Q[i] / cap if cap > 0 else 1e9
            down_p = p_logical[i + 1] if i + 1 < n else 0.0
            down_lat = lat_logical[i + 1] if i + 1 < n else 0.0
            mean_lat = tier.base_ms / 1000 + extra + wait + down_lat
            tau = e.timeout_ms / 1000
            f_to = p_slow(mean_lat, tau)
            p = 1.0 if is_open else rej_frac + (1 - rej_frac) * (1 - (1 - f_to) * (1 - down_p))
            # where failed attempts spend their time before the caller notices
            if p > 0:
                fail_delay = (
                    0.0
                    if is_open
                    else (rej_frac * 0.005 + (1 - rej_frac) * (f_to * tau + (1 - f_to) * down_p * min(mean_lat, tau)))
                    / p
                )
            else:
                fail_delay = 0.0
            for k, a in enumerate(att):
                if a <= 0:
                    continue
                fails = a * p
                if k < e.retries:
                    back = e.backoff_ms / 1000 * (2**k)
                    start = t + max(1, round((fail_delay + (0 if e.jitter else back)) / DT))
                    span = max(1, round(back / DT)) if e.jitter and back > 0 else 1
                    share = fails / span
                    for j in range(start, min(T, start + span)):
                        buf[i][k + 1][j] += share
            # a logical call fails only if every attempt it is allowed to make fails
            allow = 1.0 - (dropped / want_retries if want_retries > 1e-9 else 0.0)
            pl = 1.0 if is_open else p ** (1 + e.retries * allow)
            new_p[i] = 0.5 * p_logical[i] + 0.5 * pl
            attempts_per_call = total_att / first if first > 1e-9 else 1.0
            new_lat[i] = min(mean_lat, tau) * max(1.0, min(attempts_per_call, e.retries + 1))
            # circuit breaker
            if not is_open:
                p_ema[i] = 0.9 * p_ema[i] + 0.1 * p
            if e.breaker and t >= open_until[i] and p_ema[i] > 0.5 and total_att > 0:
                open_until[i] = t + int(e.open_s / DT)
                p_ema[i] = 0.25  # half-open: start from a neutral estimate after the break
            # accounting
            tot["sent"][i] += sent
            tot["processed"][i] += processed
            tot["wasted"][i] += processed * (1 - (1 - f_to) * (1 - down_p))
            peak[i] = max(peak[i], sent / DT)
            if i == 0:
                tot["client"] += first
                tot["ok"] += first * (1 - new_p[0])
            if t % 5 == 0:
                rec["sent"][i].append(round(sent / DT, 1))
                rec["wait_ms"][i].append(round(wait * 1000, 1))
                rec["open"][i].append(1 if is_open else 0)
            upstream_processed = processed
        p_logical, lat_logical = new_p, new_lat
        if t % 5 == 0:
            rec["success"].append(round(100 * (1 - p_logical[0]), 2))
    return _summarize(sc, rec, tot, peak)


def _summarize(sc: Scenario, rec: dict, tot: dict, peak: list[float]) -> dict:
    step = 0.5
    succ = rec["success"]
    fs, fe = sc.fault.start_s, sc.fault.start_s + sc.fault.duration_s
    recovered_at = None
    need = int(5 / step)
    for idx in range(int(fe / step), len(succ)):
        window = succ[idx : idx + need]
        if len(window) == need and min(window) >= 99.0:
            recovered_at = idx * step
            break
    before = succ[: int(fs / step)] or [100.0]
    during = succ[int(fs / step) : int(fe / step)] or [100.0]
    after = succ[int(fe / step) :] or [100.0]
    n = len(sc.tiers)
    processed = sum(tot["processed"])
    return {
        "success_pct": round(100 * tot["ok"] / tot["client"], 2) if tot["client"] else 100.0,
        "success_before_pct": round(sum(before) / len(before), 2),
        "success_during_pct": round(sum(during) / len(during), 2),
        "success_after_pct": round(sum(after) / len(after), 2),
        "recovery_s": round(recovered_at - fe, 1) if recovered_at is not None else None,
        "metastable": recovered_at is None,
        "amplification": [round(p / sc.client_rps, 1) for p in peak],
        "wasted_pct": round(100 * sum(tot["wasted"]) / processed, 1) if processed else 0.0,
        "series": {
            "t": [round(i * step, 1) for i in range(len(succ))],
            "success": succ,
            "sent": rec["sent"],
            "wait_ms": rec["wait_ms"],
            "open": rec["open"],
        },
        "tiers": [t.name for t in sc.tiers],
        "_n": n,
    }


# ---------------------------------------------------------------- presets


def default_tiers() -> list[Tier]:
    return [
        Tier("edge-api", 2500, 10, 2.0),
        Tier("checkout", 1500, 25, 2.0),
        Tier("inventory-db", 650, 15, 2.0),
    ]


POLICIES: dict[str, dict] = {
    "naive": {
        "label": "Naive retries",
        "help": "3 retries at every layer, no backoff, same 1 s timeout everywhere",
        "edges": [Edge(3000, 2, 0), Edge(1000, 3, 0), Edge(1000, 3, 0)],
    },
    "backoff": {
        "label": "Backoff + jitter",
        "help": "same retries, exponential backoff (100 ms base) with full jitter",
        "edges": [Edge(3000, 2, 500, True), Edge(1000, 3, 100, True), Edge(1000, 3, 100, True)],
    },
    "budget": {
        "label": "Retry budget + breaker",
        "help": "retries capped at 10 % of traffic, circuit breakers on internal calls",
        "edges": [
            Edge(3000, 2, 500, True),
            Edge(1000, 3, 100, True, 0.1, True),
            Edge(1000, 3, 100, True, 0.1, True),
        ],
    },
    "edge-only": {
        "label": "One retry layer + deadlines",
        "help": "only the client retries; inner calls fail fast with shrinking timeouts and breakers",
        "edges": [Edge(3000, 2, 500, True), Edge(800, 0, 0, False, None, True), Edge(500, 0, 0, False, None, True)],
    },
}


def run_policy(name: str, fault: Fault | None = None, client_rps: float = 300.0, duration_s: float = 240.0) -> dict:
    if name not in POLICIES:
        raise SimError(f"unknown policy {name!r}")
    pol = POLICIES[name]
    edges = [Edge(**asdict(e)) for e in pol["edges"]]
    res = simulate(Scenario(default_tiers(), edges, client_rps, duration_s, fault or Fault()))
    res["policy"] = name
    res["label"] = pol["label"]
    res["help"] = pol["help"]
    res["edges"] = [asdict(e) for e in edges]
    return res


def findings(res: dict, sc_fault: Fault) -> list[dict]:
    out = []
    amp = max(res["amplification"])
    if amp >= 3:
        worst = res["tiers"][res["amplification"].index(amp)]
        out.append({"kind": "RETRY_AMPLIFICATION", "detail": f"{worst} saw {amp}× the client traffic at peak"})
    if res["metastable"]:
        out.append(
            {
                "kind": "METASTABLE_FAILURE",
                "detail": f"the fault ended at {sc_fault.start_s + sc_fault.duration_s:.0f} s but the system never recovered — retries keep it down",
            }
        )
    elif res["recovery_s"] and res["recovery_s"] > 10:
        out.append(
            {
                "kind": "SLOW_RECOVERY",
                "detail": f"took {res['recovery_s']} s after the fault ended to get back to 99 % success",
            }
        )
    if res["wasted_pct"] > 20:
        out.append(
            {
                "kind": "WASTED_WORK",
                "detail": f"{res['wasted_pct']} % of all processing was for requests that had already failed",
            }
        )
    return out


def compare(fault: Fault | None = None, client_rps: float = 300.0, duration_s: float = 240.0) -> dict:
    fault = fault or Fault()
    runs = []
    for name in POLICIES:
        r = run_policy(name, fault, client_rps, duration_s)
        r["findings"] = findings(r, fault)
        runs.append(r)
    best = max(runs, key=lambda r: (not r["metastable"], r["success_pct"]))
    return {"runs": runs, "best": best["policy"], "fault": asdict(fault), "client_rps": client_rps}


def from_config(cfg: dict) -> Scenario:
    """Build a scenario from a JSON-style dict (used by the CLI and the API)."""
    try:
        tiers = [Tier(**t) for t in cfg["tiers"]] if cfg.get("tiers") else default_tiers()
        edges = [Edge(**e) for e in cfg["edges"]]
        fault = Fault(**cfg.get("fault", {}))
        sc = Scenario(tiers, edges, float(cfg.get("client_rps", 300)), float(cfg.get("duration_s", 240)), fault)
    except (KeyError, TypeError) as exc:
        raise SimError(f"invalid config: {exc}") from exc
    sc.validate()
    return sc


def run_custom(sc: Scenario) -> dict:
    res = simulate(sc)
    res["policy"] = "custom"
    res["label"] = "Your policy"
    res["help"] = "edited in the dashboard or loaded from a config file"
    res["edges"] = [asdict(e) for e in sc.edges]
    res["findings"] = findings(res, sc.fault)
    return res
