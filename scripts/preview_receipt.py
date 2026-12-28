"""Read-only contract for an inert preview authorization rehearsal.

No CLI, token lookup or publisher integration. A trusted caller supplies the pinned
issuer (isolated from the workflow and reviewers) and trusted observations. The injected GET reader
must reject incomplete responses. Discover once, then rediscover with previous
at the reservation boundary. A match alone never grants publication rights.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = "/repos/knaisoma/data-olympus"
NAME = "data-olympus/preview-authorization"


@dataclass(frozen=True)
class Preview:
    """Observed event and run IDs plus digests from the verified download."""

    repository_id: int
    build_workflow_id: int
    publisher_workflow_id: int
    branch: str
    build_attempt: int
    publisher_attempt: int
    source_sha: str
    main_sha: str
    build_id: int
    publisher_id: int
    artifact_id: int
    artifact_digest: str
    manifest_digest: str


@dataclass(frozen=True)
class Receipt:
    check_id: int
    issuer_id: int
    request_id: str
    evidence_digest: str
    issued_at: int
    expires_at: int
    preview: Preview


def _positive(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("expected a positive integer")
    return value


def _sha(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("invalid commit")
    return value


def _digest(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch("sha256:[0-9a-f]{64}", value):
        raise ValueError("invalid SHA-256 digest")
    return value


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate receipt field")
    return result


def _receipt(check: dict[str, Any], preview: Preview, issuer: int, now: int,
             max_lifetime: int) -> Receipt:
    app = check.get("app")
    if (check.get("name") != NAME or check.get("head_sha") != preview.source_sha
            or not isinstance(app, dict) or _positive(app.get("id")) != issuer
            or check.get("status") != "completed" or check.get("conclusion") != "success"):
        raise ValueError("unexpected issuer, candidate or check state")
    output = check.get("output")
    raw = output.get("summary") if isinstance(output, dict) else None
    if not isinstance(raw, str) or len(raw.encode()) > 4096:
        raise ValueError("missing or oversized receipt")
    data = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError("expected a receipt object")
    request = _sha(data.pop("request_id", None))
    evidence = _digest(data.pop("evidence_digest", None))
    issued = _positive(data.pop("issued_at", None))
    expires = _positive(data.pop("expires_at", None))
    expected = {"schema": 1, **asdict(preview)}
    # JSON booleans and floating-point values must not compare equal to integer IDs.
    if (not issued <= now < expires or expires - issued > max_lifetime or data != expected
            or any(type(data[k]) is not type(v) for k, v in expected.items())):
        raise ValueError("expired or mismatched authorization")
    return Receipt(_positive(check.get("id")), issuer, request, evidence, issued, expires, preview)


def discover(preview: Preview, *, get: Callable[[str], dict[str, Any]], issuer_id: int,
             now: Callable[[], int], max_lifetime: int, previous: Receipt | None = None) -> Receipt:
    """Identify a single check on the source SHA and confirm it by ID, failing closed."""
    _positive(max_lifetime)  # Seconds from trusted policy, never from the receipt.
    pins = {
        "repository_id": 1279181033, "build_workflow_id": 378252424,
        "publisher_workflow_id": 378284849, "build_attempt": 1, "publisher_attempt": 2,
    }
    if preview.branch != "release/new" or any(
        _positive(getattr(preview, key)) != value for key, value in pins.items()
    ):
        raise ValueError("unexpected workflow or attempt")
    for value in (issuer_id, preview.build_id, preview.publisher_id, preview.artifact_id):
        _positive(value)
    # A workflow cannot itself be the independent issuer. The trusted configuration
    # must also exclude all Apps accessible to the caller or reviewer.
    if issuer_id == 15368:
        raise ValueError("GitHub Actions cannot authorize its own publication")
    _sha(preview.main_sha)
    _sha(preview.source_sha)
    for digest in (preview.artifact_digest, preview.manifest_digest):
        _digest(digest)
    if preview.build_id == preview.publisher_id:
        raise ValueError("build and publisher must be distinct")
    commit = f"{ROOT}/commits/{preview.source_sha}"
    # The reference API only considers the most recent 1,000 suites. Reject the
    # boundary too. After filtering, any second result or page is disqualifying.
    if _positive(get(f"{commit}/check-suites?per_page=1").get("total_count")) >= 1000:
        raise ValueError("cannot prove suite coverage")
    listing = get(f"{commit}/check-runs?filter=all&per_page=100&app_id={issuer_id}"
                  f"&check_name={quote(NAME, safe='')}")
    runs = listing.get("check_runs")
    if (_positive(listing.get("total_count")) != 1 or not isinstance(runs, list)
            or len(runs) != 1 or not isinstance(runs[0], dict)):
        raise ValueError("expected exactly one receipt")
    found = _receipt(runs[0], preview, issuer_id, _positive(now()), max_lifetime)
    if previous is not None and found != previous:
        raise ValueError("authorization changed before reservation")
    current = get(f"{ROOT}/check-runs/{found.check_id}")
    if _receipt(current, preview, issuer_id, _positive(now()), max_lifetime) != found:
        raise ValueError("authorization changed during lookup")
    return found
