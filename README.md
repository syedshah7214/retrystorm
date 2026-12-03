<div align="center">

# ⚡ RetryStorm

**Your retries are a DDoS waiting for a bad day.**
RetryStorm simulates a whole call chain under a short database slowdown and shows what your retry, timeout and
circuit-breaker settings do: retries that multiply across layers, queues that grow past every timeout, wasted work,
and systems that stay down after the fault is gone (metastable failure).

`fluid queueing model` · `per-attempt retry tracking` · `backoff + jitter` · `retry budgets` · `circuit breakers` · `metastable failure detection` · `CLI + API + dashboard`

![Dashboard](docs/screenshots/dashboard.png)

</div>

## The model

`client → edge-api → checkout → inventory-db`, simulated in 100 ms ticks.

- **Tiers** have a capacity (req/s), a base latency and a bounded queue. Latency = base + queue wait + downstream time.
- **Edges** (the caller's policy on each hop) have a timeout, retry count, exponential backoff, optional full jitter,
  an optional **retry budget** (retries ≤ X % of first attempts) and an optional **circuit breaker** (> 50 % failures → fail fast).
- Retries are tracked **per attempt number**, so 3 retries at each of 3 layers really can become 4 × 4 × 4 attempts.
- Timed-out requests **still sit in the queue and still get processed**: that is wasted work, and it is what keeps
  a system down after the fault ends.
- Output per policy: client success (overall / during / after the fault), recovery time to 99 % success,
  peak load per tier as a multiple of client traffic, wasted work, and findings
  (`RETRY_AMPLIFICATION`, `METASTABLE_FAILURE`, `SLOW_RECOVERY`, `WASTED_WORK`).

## Result for the built-in scenario (database at 35 % capacity for 30 s, 300 rps)

| Policy | Client success | Recovery after the fault | Peak load (× client) | Wasted work |
|---|---:|---|---:|---:|
| Naive: 3 retries at every layer, no backoff | 26.9 % | **never (metastable)** | 62× | 87.7 % |
| Backoff + jitter, same retries | 26.9 % | **never (metastable)** | 32.9× | 87.7 % |
| Retry budget 10 % + circuit breakers | 89.9 % | 4.5 s | 6× | 11.5 % |
| Retry at one layer only + shrinking timeouts | 89.2 % | 1.5 s | 4.5× | 12.5 % |

These numbers come from the simulation model, not from a production system. The lesson matches what large
operators describe publicly: backoff and jitter spread retries out but do not reduce total work during an overload;
**retry budgets, circuit breakers, retrying at one layer and load shedding** do.

## Quick start

```bash
cd backend
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
uvicorn retrystorm.api:app --port 8408                  # dashboard: http://localhost:8408
```

### CLI

```bash
python -m retrystorm compare                                  # four policies, built-in fault
python -m retrystorm compare --capacity 0.2 --duration 60     # harsher fault
python -m retrystorm check ../examples/policy.json            # your own tiers + policies
```

`check` exit codes: `0` recovers within `--max-recovery` seconds · `1` metastable or slow · `2` invalid input —
so a resilience policy can be tested in CI like any other config.

### API

`POST /api/compare` · `POST /api/simulate` (tiers, edges, fault, client_rps) · `GET /api/policies` · `GET /health` · OpenAPI at `/docs`.

## Engineering

Pure-Python simulation (no dependencies beyond FastAPI), strict input validation with Pydantic limits, request size
limit, security headers and CSP, pytest with a ≥ 85 % coverage gate, ruff, pip-audit, Dependabot and GitHub Actions CI.

## Limits

It is a fluid (average-flow) model, not a packet-level simulator: it shows the shape of the failure and compares
policies, it does not predict exact numbers for your system. Calibrate capacities and timeouts with your own load tests.

## License

MIT
