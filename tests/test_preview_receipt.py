"""Exercise the inactive receipt reader. No network or publication authority."""
from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict, replace

import pytest

from scripts import preview_receipt as receipt

ISSUER = 987654
SHA = "a" * 40
PREVIEW = receipt.Preview(
    source_sha=SHA, main_sha="b" * 40, build_id=101, publisher_id=202,
    artifact_id=303,
    repository_id=1279181033, build_workflow_id=378252424, publisher_workflow_id=378284849,
    branch="release/new", build_attempt=1, publisher_attempt=2,
    artifact_digest="sha256:" + "c" * 64,
    manifest_digest="sha256:" + "d" * 64,
)
NOW = 1_800_000_000


def record():
    return {
        "schema": 1, **asdict(PREVIEW),
        "request_id": "e" * 40, "evidence_digest": "sha256:" + "f" * 64,
        "issued_at": NOW - 60, "expires_at": NOW + 60,
    }


class Checks:
    def __init__(self):
        self.check = {
            "id": 404, "head_sha": SHA, "name": "data-olympus/preview-authorization",
            "app": {"id": ISSUER}, "status": "completed", "conclusion": "success",
            "output": {"summary": json.dumps(record())},
        }
        self.suites = 2
        self.matches = 1
        self.calls = []
        self.before_read = None

    def get(self, path):
        self.calls.append(path)
        root = "/repos/knaisoma/data-olympus"
        commit = f"{root}/commits/{SHA}"
        if path == f"{commit}/check-suites?per_page=1":
            return {"total_count": self.suites}
        if path == (f"{commit}/check-runs?filter=all&per_page=100&app_id={ISSUER}"
                    "&check_name=data-olympus%2Fpreview-authorization"):
            return {"total_count": self.matches, "check_runs": [deepcopy(self.check)]}
        if path == f"{root}/check-runs/{self.check['id']}":
            if self.before_read:
                self.before_read(self.check)
            return deepcopy(self.check)
        raise AssertionError(path)

    def verify(self, **kwargs):
        return receipt.discover(PREVIEW, get=self.get, max_lifetime=120, issuer_id=ISSUER,
                                now=lambda: NOW, **kwargs)


def test_discover_and_recheck():
    api = Checks()
    found = api.verify()
    assert found.check_id == 404
    assert found.request_id == "e" * 40
    assert found.evidence_digest == "sha256:" + "f" * 64
    assert api.verify(previous=found) == found
    assert api.calls[:3] == api.calls[3:] and len(api.calls) == 6


@pytest.mark.parametrize(("field", "value"), [
    ("name", "lookalike"), ("app", {"id": 1}), ("head_sha", "d" * 40),
    ("id", True), ("status", "in_progress"), ("conclusion", "cancelled"),
    ("conclusion", "neutral"), ("output", {}), ("output", {"summary": "{}"}),
])
def test_untrusted_or_revoked_check(field, value):
    api = Checks()
    api.check[field] = value
    with pytest.raises(ValueError):
        api.verify()


@pytest.mark.parametrize("field", record())
def test_every_field_is_bound(field):
    api = Checks()
    for change in (None, "bad", False):
        data = record()
        if change is None:
            del data[field]
        else:
            data[field] = change
        api.check["output"]["summary"] = json.dumps(data)
        with pytest.raises(ValueError):
            api.verify()


@pytest.mark.parametrize(("field", "value"), [
    ("issued_at", NOW+1), ("issued_at", NOW-61), ("expires_at", NOW+61),
    ("evidence_digest", "sha256:"+"g"*64), ("expires_at", NOW),
    ("expires_at", NOW-1), ("publisher_attempt", 1),
    ("build_attempt", 2), ("build_id", 102), ("publisher_id", 203),
    ("main_sha", "c"*40), ("source_sha", "f"*40), ("artifact_id", 304),
    ("artifact_digest", "sha256:"+"a"*64), ("manifest_digest", "sha256:"+"b"*64),
    ("branch", "hotfix/new"), ("schema", True), ("extra", 1),
])
def test_wrong_binding(field, value):
    api = Checks()
    api.check["output"]["summary"] = json.dumps({**record(), field: value})
    with pytest.raises(ValueError):
        api.verify()


def test_reject_duplicate_keys_even_if_the_final_value_matches():
    api = Checks()
    api.check["output"]["summary"] = '{"schema":0,' + json.dumps(record())[1:]
    with pytest.raises(ValueError):
        api.verify()


@pytest.mark.parametrize(("matches", "suites"), [(0, 2), (2, 2), (101, 2), (1, 1000), (True, 1)])
def test_incomplete_or_ambiguous_listing(matches, suites):
    api = Checks()
    api.matches, api.suites = matches, suites
    with pytest.raises(ValueError):
        api.verify()


def test_change_between_listing_and_readback():
    api = Checks()
    api.before_read = lambda check: check.update(conclusion="cancelled")
    with pytest.raises(ValueError):
        api.verify()


@pytest.mark.parametrize("field",
                         ["id", "request_id", "expires_at", "issued_at", "evidence_digest"])
def test_substitution_at_reservation(field):
    api = Checks()
    found = api.verify()
    if field == "id":
        api.check["id"] += 1
    else:
        new = {"request_id": "f"*40, "expires_at": NOW+59, "issued_at": NOW-59,
               "evidence_digest": "sha256:" + "a"*64}[field]
        api.check["output"]["summary"] = json.dumps({**record(), field: new})
    with pytest.raises(ValueError):
        api.verify(previous=found)


def test_invalid_observation_fails_before_network():
    api = Checks()
    with pytest.raises(ValueError):
        receipt.discover(replace(PREVIEW, source_sha="../other"), get=api.get, max_lifetime=120,
                         issuer_id=ISSUER, now=lambda: NOW)
    assert not api.calls


@pytest.mark.parametrize(("field", "value"), [
    ("build_attempt", 2), ("publisher_attempt", 1), ("publisher_attempt", True),
    ("branch", "hotfix/new"), ("repository_id", 9), ("build_workflow_id", 11),
    ("publisher_workflow_id", 22), ("publisher_id", 101), ("manifest_digest", "deadbeef"),
])
def test_reject_wrong_live_context_even_if_receipt_agrees(field, value):
    api = Checks()
    api.check["output"]["summary"] = json.dumps({**record(), field: value})
    with pytest.raises(ValueError):
        receipt.discover(replace(PREVIEW, **{field: value}), get=api.get, max_lifetime=120,
                         issuer_id=ISSUER, now=lambda: NOW)
    assert not api.calls


def test_expiry_during_readback():
    api = Checks()
    clock = iter((NOW, NOW+60))
    with pytest.raises(ValueError, match="expired"):
        receipt.discover(PREVIEW, get=api.get, max_lifetime=120, issuer_id=ISSUER,
                         now=lambda: next(clock))


def test_incomplete_listing_or_transport_failure():
    api = Checks()
    api.get = lambda _path: {"total_count": 1}
    with pytest.raises(ValueError):
        api.verify()

    def unavailable(_path):
        raise TimeoutError

    api.get = unavailable
    with pytest.raises(TimeoutError):
        api.verify()


@pytest.mark.parametrize("issuer", [True, "987654", 15368, 0])
def test_bad_issuer_configuration(issuer):
    api = Checks()
    with pytest.raises(ValueError):
        receipt.discover(PREVIEW, get=api.get, max_lifetime=120, issuer_id=issuer, now=lambda: NOW)
    assert not api.calls


@pytest.mark.parametrize("value", ["not-json", "{}", "x" * 4097, False])
def test_invalid_summary(value):
    api = Checks()
    api.check["output"]["summary"] = value
    with pytest.raises(ValueError):
        api.verify()


def test_stages_stop_after_late_revocation():
    api = Checks()
    found = api.verify()
    writes = []
    with pytest.raises(ValueError):
        for phase in ("reserve", "upload", "publish", "finalize"):
            api.verify(previous=found)
            writes.append(phase)
            if phase == "reserve":
                api.check["conclusion"] = "cancelled"
    assert writes == ["reserve"]


def test_competing_push_cannot_use_another_receipt():
    api = Checks()
    approved = api.verify()
    api.check["output"]["summary"] = json.dumps({**record(), "build_id": 404})
    with pytest.raises(ValueError):
        receipt.discover(replace(PREVIEW, build_id=404), get=api.get, max_lifetime=120,
                         issuer_id=ISSUER, previous=approved, now=lambda: NOW)


def test_refuse_a_second_receipt_after_discovery():
    api = Checks()
    found = api.verify()
    api.matches = 2
    with pytest.raises(ValueError):
        api.verify(previous=found)


@pytest.mark.parametrize("limit", [True, 0, 119, -1])
def test_require_valid_policy_lifetime(limit):
    api = Checks()
    with pytest.raises(ValueError):
        receipt.discover(PREVIEW, get=api.get, issuer_id=ISSUER, now=lambda: NOW,
                         max_lifetime=limit)
