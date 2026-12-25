"""Scoped consults must account for every reviewed requirement before ranking."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from data_olympus.audit_log import AuditLog
from data_olympus.consult_scope import ConsultScope, ScopeRule
from data_olympus.enforce_policy import ConsultationLedger, IntentClassifier
from data_olympus.index import Index
from data_olympus.tools_enforce import kb_consult_fn


@pytest.fixture
def corpus(tmp_path):
    kb = tmp_path / "kb"

    def put(folder, name, text="widget", extra=""):
        path = kb / folder / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nid: {name}\ntitle: {name}\nstatus: active\ntype: standard\n"
            f"{extra}---\n\n{text}\n", encoding="utf-8",
        )

    put("universal", "GLOBAL", "unmatched")
    put("tech-stacks/python", "STACK")
    put("projects/demo", "PROJECT")
    put("projects/demo/components/ui", "UI")
    put("projects/demo/components/db", "PRIVATE")
    put("tech-stacks/other", "OTHER")
    put("projects/other", "WRONG", extra="tier: T1\n")
    put("universal", "OLD")
    put("universal", "NEW", extra="supersedes: OLD\n")
    put("universal", "CLASH", extra="contradicts: GLOBAL\n")
    put("memory/inbox", "INBOX")
    put("universal", "EXPIRED", extra="validity:\n  valid_until: 2000-01-01\n")
    for number in range(110):
        put("universal", f"OPT-{number}")
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="one")
    return dict(idx=idx, ledger=ConsultationLedger(), classifier=IntentClassifier(),
                audit_log=AuditLog(log_path=str(tmp_path / "audit.log")),
                workspace="demo", source_session="s", agent_identity="client",
                ttl_sec=300, now=123, intent="widget",
                policy=[ScopeRule(required=["GLOBAL"]),
                        ScopeRule(workspace="demo", stacks=["python"],
                                  required=["PROJECT", "STACK"]),
                        ScopeRule(workspace="demo", component="ui", step="review",
                                  required=["UI", "PROJECT"])])


def scoped(corpus, **kwargs):
    scope = ConsultScope(component="ui", step="review", **kwargs)
    return kb_consult_fn(**corpus, scope=scope)


def test_required_before_rank_and_same_snapshot_expansion(corpus):
    assert not kb_consult_fn(**corpus).rules
    first = scoped(corpus)
    assert first.required_ids == ["GLOBAL", "STACK", "PROJECT", "UI"]
    assert first.truncated and first.kb_commit == "one" and len(first.rules) == 9
    assert [r.id for r in first.rules[:4]] == first.required_ids
    more = scoped(corpus, limit=100, expected_commit=first.kb_commit)
    assert first.rules == more.rules[:9] and len(more.rules) == 104
    assert len({r.id for r in more.rules}) == 104
    only = scoped(corpus, tier="T3")
    assert len(only.rules) == 4 and not only.truncated
    assert corpus["ledger"].is_fresh(session_id="s", workspace="demo", now=124, ttl_sec=300)


@pytest.mark.parametrize("required", ["PRIVATE", "OTHER", "WRONG", "OLD", "INBOX",
                                      "EXPIRED", "ABSENT"])
def test_unresolved_does_not_clear_or_disclose(corpus, required):
    corpus["policy"].append(ScopeRule(required=[required]))
    result = scoped(corpus)
    assert result.unresolved and not result.rules and result.ttl_seconds == 0
    assert required not in result.model_dump_json()
    assert not corpus["ledger"].is_fresh(session_id="s", workspace="demo", now=124, ttl_sec=300)


def test_change_requires_fresh_consult(corpus):
    assert scoped(corpus, expected_commit="two").unresolved == "revision_changed"
    assert kb_consult_fn(**corpus, scope=ConsultScope(component="typo")).unresolved
    assert not corpus["ledger"].is_fresh(session_id="s", workspace="demo", now=124, ttl_sec=300)


@pytest.mark.parametrize("kwargs", [{"limit": 101}, {"limit": False}, {"component": "../db"},
                                    {"required": []}, {"tier": "all"}])
def test_bad_request(kwargs):
    with pytest.raises(ValidationError):
        ConsultScope(**kwargs)


def test_feedback_only_for_returned_revision_and_review(corpus, tmp_path):
    from data_olympus.feedback import FeedbackStore, Vote
    from data_olympus.principals import ALL_CAPABILITIES, Principal

    db = tmp_path / "feedback.sqlite"
    store = FeedbackStore(db)
    agent = Principal("test-agent", ALL_CAPABILITIES)
    person = Principal("test-person", ALL_CAPABILITIES, kind="person")
    corpus.update(feedback=store, principal=agent)
    before = scoped(corpus)
    assert before.feedback_receipt is None
    response = scoped(corpus, feedback=True)
    receipt = response.feedback_receipt
    assert receipt and before.rules == response.rules
    event = next(corpus["audit_log"].iter_filtered())
    assert receipt not in str(event)
    assert [r["id"] for r in event["rule_revisions"]] == [r.id for r in response.rules]

    def submit(actor, token=receipt, doc="GLOBAL", now=125, rating="helpful"):
        return store.submit(actor, Vote(receipt=token, document=doc, rating=rating), now)

    assert not submit(person) and not submit(agent, doc="ABSENT")
    assert not submit(agent, now=9999)
    assert submit(agent) and submit(agent)
    assert submit(agent, scoped(corpus, feedback=True).feedback_receipt, rating="unhelpful")
    corpus["principal"] = person
    assert submit(person, scoped(corpus, feedback=True).feedback_receipt)
    report = FeedbackStore(db).summary(person)
    assert sorted((r["kind"], r["rating"], r["count"]) for r in report["groups"]) == [
        ("agent", "unhelpful", 1), ("person", "helpful", 1),
    ]
    assert report["groups"][0]["content_sha256"] == event["rule_revisions"][0]["content_sha256"]
    assert before.rules == scoped(corpus).rules
    for private in [receipt, "test-person", "test-agent", "widget"]:
        assert private.encode() not in db.read_bytes()


def test_unversioned_expansion_detects_rebuild(corpus, tmp_path):
    idx = corpus["idx"]
    idx.build(tmp_path / "kb", source_commit="no-git")
    first = scoped(corpus)
    idx.build(tmp_path / "kb", source_commit="no-git")
    changed = scoped(corpus, limit=20, expected_commit=first.kb_commit)
    assert changed.unresolved == "revision_changed" and not changed.rules


def test_segments_and_dense_results_use_same_scope(corpus, tmp_path):
    from data_olympus.embeddings import EmbeddingsConfig

    class Embedder:
        model_name = "stub"

        def embed_one(self, text):
            return [1.0, 0.0] if "semantic" in text else [0.0, 1.0]

        def embed_many(self, texts):
            return [self.embed_one(text) for text in texts]

    kb = tmp_path / "kb"
    for folder, name in (("projects/demo/components/ui", "OK"),
                         ("projects/demo/components/db", "NO"),
                         ("projects/other", "OFF")):
        (kb / folder / f"{name}.md").write_text(
            f"---\nid: {name}\ntitle: {name}\nstatus: active\n---\n\nsemantic\n"
        )
    idx = Index(
        tmp_path / "dense.db", embeddings=EmbeddingsConfig(model_name="stub", weight=0.5),
        embedder=Embedder(), dense_min_cosine=0.8,
    )
    idx.build(kb, source_commit="two")
    corpus.update(idx=idx, intent="semanticparaphrase")
    assert [r.id for r in scoped(corpus).rules] == ["GLOBAL", "STACK", "PROJECT", "UI", "OK"]


def test_scoped_rebuild_binds_required_optional_and_feedback(corpus, tmp_path):
    from data_olympus.feedback import FeedbackStore, Vote
    from data_olympus.principals import ALL_CAPABILITIES, Principal

    idx = corpus["idx"]
    store = FeedbackStore(tmp_path / "feedback.sqlite")
    actor = Principal("person", ALL_CAPABILITIES, kind="person")
    corpus.update(feedback=store, principal=actor)

    def rebuild(_query, hits):
        idx.reranker = None
        kb = tmp_path / "kb"
        with (kb / "universal/GLOBAL.md").open("a") as doc:
            doc.write("revised\n")
        idx.build(kb, source_commit="new")
        return hits

    idx.reranker = rebuild
    first = scoped(corpus, feedback=True)
    old = next(corpus["audit_log"].iter_filtered())
    second = scoped(corpus, feedback=True)
    new = next(corpus["audit_log"].iter_filtered())
    assert first.kb_commit == old["kb_commit"] == "one"
    assert second.kb_commit == new["kb_commit"] == "new"
    for response in [first, second]:
        vote = Vote(receipt=response.feedback_receipt, document="GLOBAL", rating="helpful")
        assert store.submit(actor, vote, 124)
    hashes = {row["content_sha256"] for row in store.summary(actor)["groups"]}
    assert len(hashes) == 2
    assert hashes == {e["rule_revisions"][0]["content_sha256"] for e in [old, new]}


def test_scoped_prompt_hook_has_no_clearance(corpus):
    corpus["trigger"] = "prompt_hook"
    assert scoped(corpus).unresolved == "explicit_required"
    assert not corpus["ledger"].is_fresh(session_id="s", workspace="demo", now=124, ttl_sec=300)
    assert next(corpus["audit_log"].iter_filtered())["event_type"] == "consult_unresolved"


def test_conflicting_requirements_remain_visible_without_clearance(corpus):
    corpus["policy"].append(ScopeRule(required=["CLASH"]))
    result = scoped(corpus)
    assert result.unresolved == "required_conflict" and result.ttl_seconds == 0
    assert {"CLASH", "GLOBAL"} <= set(result.required_ids)
    event = next(corpus["audit_log"].iter_filtered())
    assert event["event_type"] == "consult_unresolved"
    assert event["rule_ids"] == [r.id for r in result.rules]
    assert event["rule_ids"] == [r["id"] for r in event["rule_revisions"]]
    assert not corpus["ledger"].is_fresh(session_id="s", workspace="demo", now=124, ttl_sec=300)
