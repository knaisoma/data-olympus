"""Wall-clock latency of search and of the pre-tool gate check.

Usage:
    python -m benchmarks.latency [--n 250] [--repeats 5] [--out PATH]

``--out`` is optional; without it the report is only printed. It refuses to
overwrite anything inside benchmarks/ or any existing file that is not a latency result.

Measures, over the synthetic corpus (``generate_corpus``, seed 0):

- ``search``: ``Index.search`` called directly (``index``), ``GET /api/v1/search``
  through the ASGI app with no socket (``in_process``), and the same request over
  loopback HTTP to a running uvicorn server (``loopback_http``).
- ``gate_check``: ``POST /api/v1/gate/check`` in process and over loopback HTTP,
  once for an ungoverned action (``allow``) and once for a governed action with
  no consultation (``consult_required``).

``in_process`` leaves out the socket and the HTTP server but still includes the
ASGI app, routing, JSON handling and the client's request building, so it is not
a pure server figure. The gap to ``loopback_http`` is mostly socket and HTTP
server cost, measured on one machine with client and server sharing the CPUs.
Each figure is a median and a p95 in milliseconds. Every gate response is
checked for the verdict it is reported under, and every search for HTTP 200 and
a hits list (some queries are negative and legitimately return none). The
figures are machine specific, so this module never touches the committed result
files or the receipt, and writes JSON only when ``--out`` is given.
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


def _gate_body(action: dict[str, str]) -> dict[str, str]:
    return {"workspace": GATE_WORKSPACE, "session_id": GATE_SESSION, **action}


def _check_gate(response: Any, verdict: str) -> None:
    response.raise_for_status()
    got = response.json().get("verdict")
    if got != verdict:
        raise RuntimeError(f"gate check returned verdict {got!r}, expected {verdict!r}")


def _check_search(response: Any) -> None:
    response.raise_for_status()
    if not isinstance(response.json().get("hits"), list):
        raise RuntimeError("search response has no hits list")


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
            bootstrap_now=True,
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

                async def timed(kind: str, request: Any, verdict: str | None) -> None:
                    t0 = time.perf_counter()
                    r = await request
                    res[kind].append((time.perf_counter() - t0) * 1000.0)
                    if verdict is None:
                        _check_search(r)
                    else:
                        _check_gate(r, verdict)

                for q in queries:
                    await timed("search", c.get(
                        "/api/v1/search", params=_search_params(q)), None)
                for _ in queries:
                    await timed("gate_allow", c.post(
                        "/api/v1/gate/check", json=_gate_body(UNGOVERNED)), "allow")
                    await timed("gate_block", c.post(
                        "/api/v1/gate/check", json=_gate_body(GOVERNED)),
                        "consult_required")
            return res

        proc = asyncio.run(in_process())

        # Loopback HTTP: a real uvicorn server on 127.0.0.1.
        # The listening socket is bound here and handed to uvicorn, so the port
        # cannot be taken by another process between choosing it and serving.
        sock = socket.socket()
        # TCP_NODELAY on the listener is inherited by accepted connections; without
        # it a pre-bound socket adds a delayed-ACK stall of about 40 ms per call.
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        port = int(sock.getsockname()[1])
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="error", access_log=False))
        thread = threading.Thread(
            target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()
        loop = fresh()
        try:
            deadline = time.time() + 30
            while not server.started:
                if time.time() > deadline:
                    raise RuntimeError("benchmark server did not start")
                time.sleep(0.05)
            # trust_env=False: proxy variables must not route loopback traffic.
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
                for q in queries[:WARMUP]:
                    c.get("/api/v1/search", params=_search_params(q))

                def timed(kind: str, method: str, url: str,
                          verdict: str | None, **kw: Any) -> None:
                    t0 = time.perf_counter()
                    r = c.request(method, url, **kw)
                    loop[kind].append((time.perf_counter() - t0) * 1000.0)
                    if verdict is None:
                        _check_search(r)
                    else:
                        _check_gate(r, verdict)

                for q in queries:
                    timed("search", "GET", "/api/v1/search", None, params=_search_params(q))
                for _ in queries:
                    timed("gate_allow", "POST", "/api/v1/gate/check", "allow",
                          json=_gate_body(UNGOVERNED))
                    timed("gate_block", "POST", "/api/v1/gate/check",
                          "consult_required", json=_gate_body(GOVERNED))
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()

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


def check_out_path(path: Path) -> Path:
    """Refuse an ``--out`` that would replace an existing benchmark artifact.

    Anything under ``benchmarks/`` other than a new file, and any existing file
    that is not a previous latency result, is rejected.
    """
    target = path.resolve()
    bench = Path(__file__).resolve().parent
    if target.is_relative_to(bench) and (target.is_dir() or target.exists()):
        raise SystemExit(f"refusing to overwrite {path}: it is inside benchmarks/")
    if target.is_dir():
        raise SystemExit(f"refusing to write {path}: it is a directory")
    if target.exists():
        try:
            data = json.loads(target.read_text())
            ok = isinstance(data, dict) and "corpus_size" in data and "search" in data
        except (ValueError, OSError):
            ok = False
        if not ok:
            raise SystemExit(f"refusing to overwrite {path}: not a latency result")
    return target


def main() -> None:
    ap = argparse.ArgumentParser(description="Measure search and gate check latency.")
    ap.add_argument("--n", type=int, default=250, help="corpus size (default: 250)")
    ap.add_argument("--repeats", type=int, default=5, help="passes over the query set")
    ap.add_argument("--out", type=Path, default=None,
                    help="also write the figures as JSON to this path")
    args = ap.parse_args()
    out = check_out_path(args.out) if args.out is not None else None
    result = measure(n=args.n, repeats=args.repeats)
    print(format_report(result))
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2) + "\n")
        print(f"\nWritten to {args.out}")


if __name__ == "__main__":
    main()
