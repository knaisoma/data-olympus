"""Wall-clock latency of search and of the pre-tool gate check.

Usage:
    python -m benchmarks.latency [--n 250] [--repeats 5] [--out PATH]

Measures, over the synthetic corpus (``generate_corpus``, seed 0):

- ``search``: ``Index.search`` called directly (``index``), ``GET /api/v1/search``
  through the ASGI app with no socket (``in_process``), and the same request over
  loopback HTTP to a running uvicorn server (``loopback_http``).
- ``gate_check``: ``POST /api/v1/gate/check`` in process and over loopback HTTP,
  once for an ungoverned action (``allow``) and once for a governed action with
  no consultation (``consult_required``).

The difference between ``loopback_http`` and ``in_process`` is the transport cost
(socket, HTTP parsing, serialisation). Each figure is a median and a p95 in
milliseconds. This module does not touch the committed result files or the
receipt: the figures are machine specific, so they are printed and written to
``benchmarks/results/latency.json`` only when this command is run.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import socket
import statistics
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

GATE_WORKSPACE = "/bench/workspace"
GATE_SESSION = "bench-session"
UNGOVERNED = {"tool_name": "Edit", "action_path": "README.md", "action_diff": "x"}
GOVERNED = {"tool_name": "Edit", "action_path": "migrations/001_init.sql", "action_diff": "x"}
WARMUP = 5


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile (q in 0..100) of a non-empty list."""
    if not values:
        raise ValueError("percentile of an empty sample")
    if not 0 <= q <= 100:
        raise ValueError("q must be between 0 and 100")
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[rank - 1]


def summarize(samples_ms: list[float]) -> dict[str, float | int]:
    """Count, median and p95 of a list of per-call times in milliseconds."""
    return {
        "n": len(samples_ms),
        "median_ms": round(statistics.median(samples_ms), 3),
        "p95_ms": round(percentile(samples_ms, 95), 3),
    }


def machine_description() -> dict[str, str | int | None]:
    return {
        "platform": platform.platform(),
        "processor": platform.processor() or platform.machine(),
        "cpu_count": os.cpu_count(),
        "python": platform.python_version(),
    }


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _gate_body(action: dict[str, str]) -> dict[str, str]:
    return {"workspace": GATE_WORKSPACE, "session_id": GATE_SESSION, **action}


def _search_params(q: str) -> dict[str, Any]:
    return {"q": q, "limit": 5, "in_force": "true"}


def measure(*, n: int = 250, repeats: int = 5) -> dict[str, Any]:
    """Build a corpus of ``n`` concepts and a server over it; time every path."""
    import httpx
    import uvicorn

    from benchmarks.corpus_gen import generate_corpus
    from benchmarks.query_gen import build_queries
    from data_olympus.index import Index
    from data_olympus.server import build_app

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        corpus = tmp / "corpus"
        manifest = generate_corpus(corpus, n=n, seed=0)
        queries = [q.text for q in build_queries(manifest)] * repeats

        # Direct index call, no server.
        idx = Index(tmp / "direct.db")
        idx.build(corpus, source_commit="latency")
        for q in queries[:WARMUP]:
            idx.search(q, limit=5, in_force=True)
        index_ms: list[float] = []
        for q in queries:
            t0 = time.perf_counter()
            idx.search(q, limit=5, in_force=True)
            index_ms.append((time.perf_counter() - t0) * 1000.0)

        app = build_app(
            kb_main_path=corpus, kb_index_path=tmp / "server.db",
            sync_interval_sec=3600, staleness_degraded_sec=10**9,
            bootstrap_now=True, audit_log_path=str(tmp / "audit.jsonl"),
        ).http_app()

        def fresh() -> dict[str, list[float]]:
            return {"search": [], "gate_allow": [], "gate_block": []}

        # In process: the ASGI app is called directly, no socket.
        async def in_process() -> dict[str, list[float]]:
            res = fresh()
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://bench") as c:
                for q in queries[:WARMUP]:
                    await c.get("/api/v1/search", params=_search_params(q))

                async def timed(kind: str, request: Any) -> None:
                    t0 = time.perf_counter()
                    r = await request
                    res[kind].append((time.perf_counter() - t0) * 1000.0)
                    r.raise_for_status()

                for q in queries:
                    await timed("search", c.get("/api/v1/search", params=_search_params(q)))
                for _ in queries:
                    await timed("gate_allow", c.post(
                        "/api/v1/gate/check", json=_gate_body(UNGOVERNED)))
                    await timed("gate_block", c.post(
                        "/api/v1/gate/check", json=_gate_body(GOVERNED)))
            return res

        proc = asyncio.run(in_process())

        # Loopback HTTP: a real uvicorn server on 127.0.0.1.
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        loop = fresh()
        try:
            deadline = time.time() + 30
            while not server.started:
                if time.time() > deadline:
                    raise RuntimeError("benchmark server did not start")
                time.sleep(0.05)
            with httpx.Client(base_url=f"http://127.0.0.1:{port}") as c:
                for q in queries[:WARMUP]:
                    c.get("/api/v1/search", params=_search_params(q))

                def timed(kind: str, method: str, url: str, **kw: Any) -> None:
                    t0 = time.perf_counter()
                    r = c.request(method, url, **kw)
                    loop[kind].append((time.perf_counter() - t0) * 1000.0)
                    r.raise_for_status()

                for q in queries:
                    timed("search", "GET", "/api/v1/search", params=_search_params(q))
                for _ in queries:
                    timed("gate_allow", "POST", "/api/v1/gate/check",
                          json=_gate_body(UNGOVERNED))
                    timed("gate_block", "POST", "/api/v1/gate/check",
                          json=_gate_body(GOVERNED))
        finally:
            server.should_exit = True
            thread.join(timeout=10)

    return {
        "corpus_size": n,
        "corpus_seed": 0,
        "queries": len(queries),
        "machine": machine_description(),
        "unit": "milliseconds",
        "search": {
            "index": summarize(index_ms),
            "in_process": summarize(proc["search"]),
            "loopback_http": summarize(loop["search"]),
        },
        "gate_check": {
            "allow": {
                "in_process": summarize(proc["gate_allow"]),
                "loopback_http": summarize(loop["gate_allow"]),
            },
            "consult_required": {
                "in_process": summarize(proc["gate_block"]),
                "loopback_http": summarize(loop["gate_block"]),
            },
        },
    }


def format_report(r: dict[str, Any]) -> str:
    m = r["machine"]
    lines = [
        f"Latency over a synthetic corpus of {r['corpus_size']} documents "
        f"({r['queries']} timed calls per row), ms",
        f"Machine: {m['platform']}, {m['processor']}, {m['cpu_count']} CPUs, "
        f"Python {m['python']}",
        "",
        f"{'operation':<46}{'median':>9}{'p95':>9}",
    ]

    def row(name: str, s: dict[str, Any]) -> None:
        lines.append(f"{name:<46}{s['median_ms']:>9.2f}{s['p95_ms']:>9.2f}")

    for mode, s in r["search"].items():
        row(f"search, {mode}", s)
    for kind, modes in r["gate_check"].items():
        for mode, s in modes.items():
            row(f"gate check ({kind}), {mode}", s)
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="Measure search and gate check latency.")
    ap.add_argument("--n", type=int, default=250, help="corpus size (default: 250)")
    ap.add_argument("--repeats", type=int, default=5, help="passes over the query set")
    ap.add_argument("--out", type=Path, default=Path("benchmarks/results/latency.json"))
    args = ap.parse_args()
    result = measure(n=args.n, repeats=args.repeats)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(format_report(result))
    print(f"\nWritten to {args.out}")


if __name__ == "__main__":
    main()
