"""Unit tests for the Principal / PrincipalRegistry identity+capability model."""
from __future__ import annotations

import pytest

from data_olympus.principals import (
    ALL_CAPABILITIES,
    ANONYMOUS,
    CAP_AUTO_COMMIT,
    CAP_PROPOSE,
    CAP_RESOLVE,
    LOCAL_TRUSTED,
    PrincipalRegistry,
    parse_principals_env,
)

TOKEN = "operator-secret"


@pytest.mark.parametrize("separator", list("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029\x00"))
def test_principal_name_must_fit_one_git_trailer(separator) -> None:
    with pytest.raises(ValueError, match="principal name") as exc:
        PrincipalRegistry(principals=[{"name": f"alice{separator}bob", "token": TOKEN}])
    assert "alice" not in str(exc.value)
    assert TOKEN not in str(exc.value)


@pytest.mark.parametrize("escape", [r"\ud800", r"\udfff", r"\udc80"])
def test_unpaired_surrogate_rejected_without_disclosing_identity(escape) -> None:
    specs = parse_principals_env(
        '[{"name":"alice' + escape + '","token":"' + TOKEN + '"}]'
    )
    with pytest.raises(ValueError, match="principal name") as exc:
        PrincipalRegistry(principals=specs)
    assert "alice" not in str(exc.value)
    assert TOKEN not in str(exc.value)


def test_principal_name_accepts_valid_unicode_pair() -> None:
    specs = parse_principals_env(r'[{"name":"Jos\u00e9 \ud83c\udf10","token":"ta"}]')
    principal = PrincipalRegistry(principals=specs).resolve("Bearer ta")
    assert principal.name == "José \U0001f310"


def test_no_auth_configured_resolves_local_trusted() -> None:
    reg = PrincipalRegistry()
    assert reg.auth_configured is False
    p = reg.resolve(None)
    assert p is LOCAL_TRUSTED
    assert p.can_auto_commit is True
    assert p.has(CAP_PROPOSE)


def test_auth_token_maps_to_full_operator() -> None:
    reg = PrincipalRegistry(auth_token=TOKEN)
    assert reg.auth_configured is True
    p = reg.resolve(f"Bearer {TOKEN}")
    assert p.name == "operator"
    assert p.capabilities == ALL_CAPABILITIES
    assert p.authenticated is True


def test_missing_or_wrong_token_is_anonymous_when_configured() -> None:
    reg = PrincipalRegistry(auth_token=TOKEN)
    assert reg.resolve(None) is ANONYMOUS
    assert reg.resolve("Bearer nope") is ANONYMOUS
    assert reg.resolve("Basic xyz") is ANONYMOUS
    # Anonymous can read but cannot propose/auto-commit.
    assert not ANONYMOUS.has(CAP_PROPOSE)
    assert not ANONYMOUS.can_auto_commit


def test_per_agent_principal_capabilities() -> None:
    reg = PrincipalRegistry(
        auth_token=TOKEN,
        principals=[
            {"name": "proposer", "token": "ptok",
             "capabilities": ["read", "propose"]},
            {"name": "resolver", "token": "rtok",
             "capabilities": ["read", "propose", "resolve", "auto_commit"]},
        ],
    )
    proposer = reg.resolve("Bearer ptok")
    assert proposer.name == "proposer"
    assert proposer.has(CAP_PROPOSE)
    assert not proposer.can_auto_commit  # clamp: writes go to pending
    resolver = reg.resolve("Bearer rtok")
    assert resolver.has(CAP_RESOLVE)
    assert resolver.has(CAP_AUTO_COMMIT)


def test_principal_omitting_capabilities_defaults_to_least_privilege() -> None:
    """item 5: a KB_AUTH_PRINCIPALS entry with no explicit capabilities gets
    read+propose ONLY, never resolve/auto_commit. Otherwise an agent could
    approve its own proposals."""
    from data_olympus.principals import (
        CAP_BOOTSTRAP,
        CAP_READ,
        DEFAULT_PRINCIPAL_CAPABILITIES,
    )
    reg = PrincipalRegistry(
        auth_token=TOKEN,
        principals=[{"name": "agent", "token": "atok"}],  # no "capabilities" key
    )
    p = reg.resolve("Bearer atok")
    assert p.name == "agent"
    assert p.capabilities == DEFAULT_PRINCIPAL_CAPABILITIES
    assert p.has(CAP_READ)
    assert p.has(CAP_PROPOSE)
    # The dangerous capabilities must NOT be granted by default.
    assert not p.has(CAP_RESOLVE)
    assert not p.has(CAP_AUTO_COMMIT)
    assert not p.has(CAP_BOOTSTRAP)
    assert not p.can_auto_commit


def test_operator_token_still_gets_all_capabilities() -> None:
    """The back-compat single KB_AUTH_TOKEN operator keeps full capabilities;
    the least-privilege default applies only to KB_AUTH_PRINCIPALS entries."""
    reg = PrincipalRegistry(auth_token=TOKEN)
    p = reg.resolve(f"Bearer {TOKEN}")
    assert p.capabilities == ALL_CAPABILITIES
    assert p.has(CAP_RESOLVE)
    assert p.can_auto_commit


def test_principal_without_token_is_skipped() -> None:
    reg = PrincipalRegistry(principals=[{"name": "x", "capabilities": ["read"]}])
    # No token => no usable principal => auth not configured.
    assert reg.auth_configured is False


def test_cleanup_plan_is_auth_required() -> None:
    """item 6: the MCP enforcement plane must gate kb_cleanup_plan behind auth when
    configured, matching the REST /onboarding/cleanup-plan gating. The middleware
    (server.py) consults AUTH_REQUIRED_TOOLS, so membership here is the mechanism."""
    from data_olympus.principals import AUTH_REQUIRED_TOOLS
    assert "kb_cleanup_plan" in AUTH_REQUIRED_TOOLS
    # And the pre-existing enforcement tools stay gated.
    assert "kb_consult" in AUTH_REQUIRED_TOOLS
    assert "kb_gate_check" in AUTH_REQUIRED_TOOLS


def test_parse_principals_env_accepts_empty_and_valid_values() -> None:
    assert parse_principals_env("") == []
    assert parse_principals_env("  ") == []
    assert parse_principals_env('[{"name":"a","token":"t"}]') == [
        {"name": "a", "token": "t"}
    ]


@pytest.mark.parametrize("raw", [
    "not json",
    '{"not": "a list"}',
    "[]",
    '["a"]',
    '[{"name":"a","tokens":"t"}]',
    '[{"name":"a","token":""}]',
    '[{"name":"a","token":7}]',
    '[{"name":"a","token":"t"},{"name":"b"}]',
])
def test_parse_principals_env_rejects_unusable_values(raw: str) -> None:
    with pytest.raises(ValueError, match="KB_AUTH_PRINCIPALS"):
        parse_principals_env(raw)


def test_principal_names_must_be_unique() -> None:
    """Ownership of a parked proposal is the principal NAME (issue #256), so two
    credentials sharing a name share ownership.

    Reproduced in review with two unnamed principals: both default to "agent",
    and a read-only credential read the proposer's complete postimage because
    the names matched. An accidental collision must be refused rather than
    silently collapsing two identities into one.
    """
    import pytest

    from data_olympus.principals import PrincipalRegistry

    with pytest.raises(ValueError, match="duplicate principal name"):
        PrincipalRegistry(auth_token="", principals=[
            {"token": "t1", "capabilities": ["read", "propose"]},
            {"token": "t2", "capabilities": ["read"]},
        ])

    with pytest.raises(ValueError, match="duplicate principal name"):
        PrincipalRegistry(auth_token="", principals=[
            {"token": "t1", "name": "svc", "capabilities": ["read"]},
            {"token": "t2", "name": "svc", "capabilities": ["read"]},
        ])

    # Distinct names are fine, and so is a single unnamed principal.
    registry = PrincipalRegistry(auth_token="", principals=[
        {"token": "t1", "name": "a", "capabilities": ["read"]},
        {"token": "t2", "name": "b", "capabilities": ["read"]},
    ])
    assert registry.auth_configured
    assert PrincipalRegistry(auth_token="", principals=[
        {"token": "t1", "capabilities": ["read"]},
    ]).auth_configured


def test_a_principal_cannot_take_the_operator_name() -> None:
    """The operator token is registered as "operator", so a configured
    principal claiming that name would inherit its ownership."""
    import pytest

    from data_olympus.principals import PrincipalRegistry

    with pytest.raises(ValueError, match="duplicate principal name"):
        PrincipalRegistry(auth_token="optok", principals=[
            {"token": "t1", "name": "operator", "capabilities": ["read"]},
        ])


def test_duplicate_name_error_identifies_entry_without_printing_values() -> None:
    import pytest

    from data_olympus.principals import PrincipalRegistry

    with pytest.raises(ValueError, match="duplicate principal name") as failure:
        PrincipalRegistry(principals=[
            {"name": "private-identifier", "token": "first-credential"},
            {"name": "private-identifier", "token": "second-credential"},
        ])
    assert "private-identifier" not in str(failure.value)
    assert "first-credential" not in str(failure.value)
    assert "second-credential" not in str(failure.value)
    assert "KB_AUTH_PRINCIPALS entry 2" in str(failure.value)
