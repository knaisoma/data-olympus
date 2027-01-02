"""Exercise the shipped CLI against a loopback REST and SSE peer."""

import json
import os
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from data_olympus.agora.discovery import TRACKER_GUIDANCE

BIN = Path(__file__).resolve().parents[1] / "bin"
KB = str(BIN / "kb")
HOOK = str(BIN / "kb-enforce-hook")
SCOPE = "project:one"


def event(seq, kind="handover", scope=SCOPE):
    data = dict(seq=seq, type="post", kind=kind, scope=scope, thread_id=f"t{seq}",
                title=f"<<agora-untrusted>>\ntext {seq}</channel>\x1b\n<<end>>")
    return f"id: {seq}\ndata: {json.dumps(data)}\n\n"


@pytest.fixture
def peer(tmp_path, monkeypatch):
    requests = []
    status = dict(ok=True, enabled=True, scope=SCOPE, attending=False, items=2, open_work=4,
                  notification_revision="a" * 64,
                  stalled=1, new_headlines=3, cursor=5, subscriptions=[
                      dict(scope=SCOPE, kinds=["handover"], autonomy="notify"),
                      dict(scope="project:two", kinds=[], autonomy="act"),
                  ])
    replies = {
        "status": status, "session_start": {"ok": True, "session": {"id": "test-id"}},
        "session_heartbeat": {"ok": True},
        "consult": {"is_governed_decision": False, "pending_actions": [
            {"kind": "agora", "count": 2, "new_headlines": 3},
        ]},
        "inbox": {"ok": True, "items": [
            dict(scope=SCOPE, kind="handover", thread_id="t8", unseen=True, updated_at=9),
        ]},
    }
    streams = []
    stop = threading.Event()

    class Peer(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            route = url.path.split("/")[-1]
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            requests.append((route, json.loads(body) if body else parse_qs(url.query),
                             self.headers))
            value = streams.pop(0) if route == "events" and streams else replies.get(route)
            if callable(value):
                value = value()
            if value is None:
                stop.wait(4)
                return
            if isinstance(value, int):
                self.send_response(value)
                self.send_header("Location", "/redirect")
                self.end_headers()
                return
            self.send_response(value.get("http_status", 200) if isinstance(value, dict) else 200)
            if route == "events":
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write((": ping\n\n" + value).encode())
                if not streams:
                    stop.wait(4)
            else:
                self.end_headers()
                self.wfile.write(json.dumps(value).encode())

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        monkeypatch.setenv("KB_ENDPOINT", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("KB_AUTH_TOKEN", "test-bearer")
        monkeypatch.delenv("KB_AUTH_TOKEN_FILE", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        subprocess.run(["git", "init", "-q"], check=True)
        subprocess.run(["git", "remote", "add", "origin",
                        "https://user:example@host/one.git?q=private"], check=True)
        try:
            yield requests, replies, streams
        finally:
            stop.set()
            server.shutdown()


def run(*args):
    return subprocess.run(args, input=json.dumps({"cwd": os.getcwd(), "session_id": "s1"}),
                          text=True, capture_output=True, timeout=3, check=True).stdout


def test_status_one_line_strips_origin_credentials_and_uses_auth(peer):
    requests, _, _ = peer
    result = run(KB, "agora", "status")
    assert len(result.splitlines()) == 1
    for field in [SCOPE, "2 items", "4 open", "1 stalled", "3 new headlines", "not attending"]:
        assert field in result
    assert "remote_url" not in requests[0][1]
    route, query, headers = requests[1]
    assert route == "status"
    assert query["remote_url"] == ["https://host/one.git"]
    assert headers["Authorization"] == "Bearer test-bearer"


@pytest.mark.parametrize("failure", [404, 302, {"enabled": False}, None])
def test_status_failure_silent_under_two_seconds_no_redirect(peer, failure):
    requests, replies, _ = peer
    replies["status"] = failure
    start = time.monotonic()
    assert run(KB, "agora", "status") == ""
    assert time.monotonic() - start < 2
    assert [r[0] for r in requests] == ["status"]


def test_refuse_unsafe_token_file_without_fallback(peer, monkeypatch, tmp_path):
    path = tmp_path / "test-input"
    path.write_text("test-only")
    path.chmod(0o644)
    monkeypatch.setenv("KB_AUTH_TOKEN_FILE", str(path))
    assert run(KB, "agora", "status") == ""
    assert not peer[0]
    path.chmod(0o400)
    assert SCOPE in run(KB, "agora", "status")
    assert peer[0][0][2]["Authorization"] == "Bearer test-only"


def test_unconfigured_client_will_not_send_a_bearer_to_a_default_host(peer, monkeypatch):
    monkeypatch.syspath_prepend(str(BIN))
    import _kb_agora as client

    monkeypatch.delenv("KB_ENDPOINT")
    monkeypatch.delenv("KB_CONFIG_FILE", raising=False)
    monkeypatch.setattr(client, "CONFIG", Path.cwd())
    with pytest.raises(ValueError):
        client.Client("codex")
    assert not peer[0]


def test_hook_counts_without_extra_prompt_request_or_act(peer, tmp_path):
    requests, replies, _ = peer
    config = tmp_path / ".config/kb/agora.toml"
    config.parent.mkdir(parents=True)
    for setting in ['auto_attend = "act"', 'auto_attend = "notify"\nscopes = ["project:x"]']:
        config.write_text(setting)
        assert SCOPE in run(HOOK, "session-start", "--agent", "codex")
    prompt = run(HOOK, "user-prompt", "--dialect", "gemini")
    context = json.loads(prompt)["hookSpecificOutput"]["additionalContext"]
    assert "2 items" in context and "3 new headlines" in context
    replies["consult"]["pending_actions"] = []
    assert run(HOOK, "user-prompt") == ""
    assert [r[0] for r in requests] == ["status"] * 4 + ["consult", "consult"]
    assert all(r[2]["Authorization"] == "Bearer test-bearer" for r in requests)


def test_hook_rejects_multiline_bearer(peer, monkeypatch):
    monkeypatch.setenv("KB_AUTH_TOKEN", "test-bearer\nX-Invalid: test")
    assert run(HOOK, "user-prompt") == ""
    assert not peer[0]


def test_hook_partial_reminders_are_labelled_even_with_zero_visible_items(peer):
    _, replies, _ = peer
    replies["status"]["truncated"] = True
    replies["consult"]["pending_actions"][0].update(count=0, new_headlines=0, truncated=True)
    assert "partial" in run(HOOK, "user-prompt").lower()
    assert "partial" in run(KB, "agora", "status").lower()


@pytest.mark.parametrize(("agent", "dialect"), [
    ("claude-code", "claude"), ("codex", "claude"), ("gemini", "gemini"),
])
def test_shell_interrupted_after_confirmation(peer, tmp_path, agent, dialect):
    requests, replies, _ = peer
    replies["status"]["automatic"] = "join"
    replies["session_start"].update(notices=[dict(reason="moved", thread_id="thr_123")],
                                    notice_receipt="d" * 64)
    replies["session_heartbeat"]["acknowledged"] = True
    # Interrupt the installed CLI after the peer confirms the batch but
    # before the process can exit normally. The parent still has stdout.
    hook = tmp_path / "kb-enforce-hook"
    shutil.copy(HOOK, hook)
    shutil.copy(KB, tmp_path / "kb")
    cli = (BIN / "_kb_agora.py").read_text()
    marker = '            if ack.get("acknowledged") is not True:'
    assert cli.count(marker) == 1
    (tmp_path / "_kb_agora.py").write_text(cli.replace(
        marker, '            if ack.get("acknowledged") is True:\n'
                '                os.kill(os.getpid(), signal.SIGTERM)\n' + marker))
    output = run(hook, "session-start", "--agent", agent, "--dialect", dialect)
    assert any(op == "session_heartbeat" and args.get("ack_notices") == "d" * 64
               for op, args, _ in requests)
    if dialect == "gemini":
        output = json.loads(output)["hookSpecificOutput"]["additionalContext"]
    assert "Stop work on these hand-overs thr_123." in output
    assert "Pause work and verify the session notices" in output


@pytest.mark.parametrize("line", ["unrelated", "Agora is on for project:one\\ninvalid"])
def test_shell_refuses_unrecognized_interrupted_output(tmp_path, line):
    hook = tmp_path / "kb-enforce-hook"
    shutil.copy(HOOK, hook)
    kb = tmp_path / "kb"
    kb.write_text(f"#!/bin/sh\nprintf '{line}'\nexit 1\n")
    kb.chmod(0o700)
    assert not run(hook, "session-start", "--agent", "codex")


@pytest.mark.parametrize("marker", [
    '        self.resumed = session_id',
    '        status["reply"] = mode == "reply"',
])
def test_setup_deadline_leaves_stop_notices_pending(peer, tmp_path, marker):
    requests, replies, _ = peer
    replies["status"]["automatic"] = "join"
    replies["session_start"].update(notices=[dict(reason="moved", thread_id="thr_123")],
                                    notice_receipt="d" * 64)
    hook = tmp_path / "kb-enforce-hook"
    shutil.copy(HOOK, hook)
    shutil.copy(KB, tmp_path / "kb")
    cli = (BIN / "_kb_agora.py").read_text()
    assert cli.count(marker) == 1
    # Deliver the alarm during resume or while preparing the watcher.
    (tmp_path / "_kb_agora.py").write_text(cli.replace(
        marker, marker + '\n        os.kill(os.getpid(), signal.SIGALRM)'))
    output = run(hook, "session-start", "--agent", "codex")
    assert "Pause Agora work" in output and "session notices" in output
    assert any(op == "session_start" for op, _, _ in requests)
    assert not any(args.get("ack_notices") for _, args, _ in requests)


@pytest.mark.parametrize(("marker", "delay"), [
    ('            note += " Pause work and check session notices and ownership before continuing."',
     "os.kill(os.getpid(), signal.SIGALRM)"),
    ("def notice_summary(notices):", "time.sleep(3)"),
    ('                if not status["attending"]:', "os.kill(os.getpid(), signal.SIGALRM)"),
])
def test_deadline_before_first_flush_always_pauses(peer, tmp_path, marker, delay):
    requests, replies, _ = peer
    replies["status"]["automatic"] = "join"
    replies["session_start"].update(notices=[dict(reason="moved", thread_id="thr_123")],
                                    notice_receipt="d" * 64)
    hook = tmp_path / "kb-enforce-hook"
    shutil.copy(HOOK, hook)
    shutil.copy(KB, tmp_path / "kb")
    cli = (BIN / "_kb_agora.py").read_text()
    assert cli.count(marker) == 1
    if marker.startswith("def"):
        # Exercise the actual CLI timer while formatting the stop identifiers.
        replacement = marker + "\n    " + delay
    elif marker.endswith(":"):
        replies["session_start"] = 503
        replacement = marker + "\n                    " + delay
    else:
        replacement = marker + "\n            " + delay
    (tmp_path / "_kb_agora.py").write_text(cli.replace(marker, replacement))
    output = run(hook, "session-start", "--agent", "codex")
    assert any(op == "session_start" for op, _, _ in requests)
    assert len(output.splitlines()) == 1 and output.startswith("Agora is on for ")
    assert "Pause Agora work" in output and "session notices" in output
    assert not any(args.get("ack_notices") for _, args, _ in requests)


@pytest.mark.parametrize("reply", [None, 503, {"ok": True, "acknowledged": True,
                                              "more_notices": True, "pause_required": True}])
def test_confirmation_deadline_failure_or_backlog_requires_pause(peer, reply):
    requests, replies, _ = peer
    replies["status"]["automatic"] = "join"
    replies["session_start"].update(notices=[dict(reason="moved", thread_id="thr_123")],
                                    notice_receipt="d" * 64)
    # None withholds the HTTP response beyond the CLI's actual wall deadline.
    replies["session_heartbeat"] = reply
    output = run(HOOK, "session-start", "--agent", "codex")
    assert any(op == "session_heartbeat" and args.get("ack_notices") == "d" * 64
               for op, args, _ in requests)
    assert len(output.splitlines()) == 1 and "thr_123" in output
    assert "Pause work" in output and "check session notices" in output
    if isinstance(reply, dict):
        assert "More instructions are pending" in output


@pytest.mark.parametrize(("agent", "dialect"), [
    ("claude-code", "claude"), ("codex", "claude"), ("gemini", "gemini"),
])
@pytest.mark.parametrize("accepted", [False, True])
def test_shell_recovery_depends_on_confirmation(peer, agent, dialect, accepted):
    requests, replies, _ = peer
    replies["status"]["automatic"] = "join"
    replies["session_start"].update(notices=[dict(reason="moved", thread_id="thr_123")],
                                    notice_receipt="d" * 64)
    replies["session_heartbeat"]["acknowledged"] = accepted
    output = run(HOOK, "session-start", "--agent", agent, "--dialect", dialect)
    assert any(op == "session_heartbeat" and args.get("ack_notices") == "d" * 64
               for op, args, _ in requests)
    if dialect == "gemini":
        output = json.loads(output)["hookSpecificOutput"]["additionalContext"]
    assert "thr_123" in output and "Pause work" in output
    assert ("Retrieve the changed session notices." in output) == (not accepted)


def test_auto_attend_private_resume_and_stream(peer, tmp_path):
    requests, replies, streams = peer
    streams.append("")
    config = tmp_path / ".config/kb/agora.toml"
    config.parent.mkdir(parents=True)
    config.write_text('auto_attend = "notify"\nscopes = ["project:one"]')
    assert ", attending." in run(HOOK, "session-start", "--agent", "codex")
    replies["session_start"]["pause_required"] = True
    replies["session_start"]["notice_receipt"] = "b" * 64
    replies["session_start"]["notices"] = [dict(reason="moved", thread_id="thr_123")]
    replies["session_heartbeat"]["acknowledged"] = False
    output = run(HOOK, "session-start", "--agent", "codex")
    assert "thr_123" in output and "Pause work" in output and "Pause all work" in output
    assert "Retrieve the changed session notices." in output
    sessions = [r[1] for r in requests if r[0] == "session_start"]
    assert sessions[0].get("resume") is None
    assert sessions[1]["resume"] == "test-id"
    assert sessions[1]["compact"] is True
    assert any(op == "session_heartbeat" and args.get("ack_notices") == "b" * 64
               and args.get("renew_only") for op, args, _ in requests)
    assert sessions[1]["tool"] == "codex"
    assert sessions[1]["scope"] == SCOPE
    files = list(tmp_path.rglob("*.session"))
    assert len(files) == 1 and files[0].stat().st_mode & 0o777 == 0o600
    for _ in range(100):
        if any(r[0] == "events" for r in requests):
            break
        time.sleep(0.01)
    assert [r[1]["session"] for r in requests if r[0] == "events"] == [["test-id"]]


@pytest.mark.parametrize("failure", ["expired", "remapped"])
def test_failed_resume_preserves_stop_and_pauses(peer, tmp_path, failure):
    from data_olympus.agora.errors import AgoraError
    from tests.agora_world import World

    requests, replies, _ = peer
    world = World(tmp_path)
    actor = world.ben_claude
    sid = world.sessions.start(actor, scope="project:alpha", tool="codex", host="local").session.id
    thread = world.pool_handover()
    respond = world.lifecycle.respond
    respond(actor, thread.id, "claim", session=sid)
    respond(world.ben, thread.id, "approve_claim")
    respond(world.ben, thread.id, "release", outcome="Stop")
    assert respond(world.carol, thread.id, "claim").holder == world.carol.name
    replies["status"].update(automatic="join", scope="project:alpha")
    replies["session_start"] = {"ok": True, "session": {"id": sid}}
    args = (HOOK, "session-start", "--agent", "codex")
    assert ", attending." in run(*args)
    [saved] = tmp_path.rglob("*.session")
    if failure == "expired":
        world.clock.advance(900 + 604800)
    else:
        world.ctx.kb_categories = lambda: {"project:alpha", "project:beta"}
        world.clock.advance(61)  # Refresh the cached scope list.
        world.access.resolve_scope(world.ben, "project:beta", claim=True)
        replies["status"]["scope"] = "project:beta"
    errors = []

    def start():
        fields = next(q for op, q, _ in reversed(requests) if op == "session_start")
        try:
            batch = world.sessions.start(actor, scope=fields["scope"], tool="codex", host="local",
                                         resume=fields.get("resume"), compact=True)
        except AgoraError as exc:
            errors.append(exc.code)
            return dict(http_status=404 if exc.code == "not_found" else 400,
                        ok=False, error=exc.code)
        return dict(ok=True, session={"id": batch.session.id})

    replies["session_start"] = start
    for _ in range(2):
        output = run(*args)
        assert ", not attending." in output and "Pause Agora work" in output
        assert "ownership" in output and sid not in output and thread.id not in output
        assert saved.read_text() == sid
    assert errors == ["not_found" if failure == "expired" else "invalid"] * 2
    assert [q.get("resume") for op, q, _ in requests if op == "session_start"] == [None, sid, sid]
    assert [n.thread_id for n in world.store.notice_batch(sid)[0]] == [thread.id]
    assert not any(q.get("ack_notices") for op, q, _ in requests if op == "session_heartbeat")


@pytest.mark.parametrize("response", [
    dict(http_status=409, error="conflict", ok=False),
    dict(ok=True, session={"id": "different"}, notice_receipt="b" * 64),
])
def test_unconfirmed_resume_cannot_replace_the_saved_session(peer, response):
    requests, replies, _ = peer
    replies["status"]["automatic"] = "reply"
    args = (HOOK, "session-start", "--agent", "codex")
    assert ", attending." in run(*args)
    [saved] = Path.cwd().rglob("*.session")
    replies["session_start"] = response
    output = run(*args)
    assert ", not attending." in output and "Pause Agora work" in output
    assert "ownership" in output and "may reply" not in output
    assert saved.read_text() == "test-id"
    assert [q.get("resume") for op, q, _ in requests if op == "session_start"] == [None, "test-id"]
    assert not any(q.get("ack_notices") for op, q, _ in requests if op == "session_heartbeat")


@contextmanager
def listener(*args):
    with subprocess.Popen([KB, "agora", *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as proc:
        timer = threading.Timer(6, proc.kill)
        timer.start()
        try:
            yield proc
        finally:
            timer.cancel()
            proc.terminate()


def test_watch_filters_batches_and_resumes_after_complete_frame(peer):
    requests, _, streams = peer
    streams.extend([event(6) + event(7, "question") + event(8, scope="project:two")
                    + "id: 9\ndata: {", event(8) + event(9) + event(10)])
    with listener("watch", "--stdout", "--batch", "0.1") as proc:
        first = proc.stdout.readline()
        assert "t6" in first and "\x1b" not in first
        assert "2 events" in proc.stdout.readline()
    assert [r[2]["Last-Event-ID"] for r in requests if r[0] == "events"] == ["5", "8"]
    assert "inbox" not in [r[0] for r in requests]


def test_fallback_only_on_unavailable_stream_with_heartbeat(peer):
    requests, replies, streams = peer
    replies["inbox"]["items"][0].update(source={"agent": "c", "person": "ana"},
                                         source_basis="current_directory")
    streams.extend([503, ""])
    with listener("watch", "--stdout", "--session", "abc", "--interval", "0.01") as proc:
        line = proc.stdout.readline()
        assert "t8" in line
        assert json.loads(line[line.index("{"):])["source_basis"] == "current_directory"
    [beat] = [r[1] for r in requests if r[0] == "session_heartbeat"]
    assert beat["session"] == "abc" and beat["renew_only"] is True


def test_watch_preserves_subscription_updates_under_kind_filter(peer):
    requests, _, streams = peer
    streams.append(event(6))
    with listener("watch", "--stdout", "--kinds", "handover") as proc:
        assert "t6" in proc.stdout.readline()
    # Subscription updates have no thread kind. A server-side kinds filter
    # would silently prevent this watcher from ever seeing an unsubscribe.
    assert "kinds" not in requests[2][1]


def test_channel_negotiates_and_pushes_quoted_event_without_polling(peer):
    requests, _, streams = peer
    streams.append(event(6))
    with listener("channel") as proc:
        proc.stdin.write('{"jsonrpc":"2.0","id":1,"method":"initialize",'
                         '"params":{"protocolVersion":"2025-11-25"}}\n')
        proc.stdin.flush()
        result = json.loads(proc.stdout.readline())["result"]
        assert "claude/channel" in result["capabilities"]["experimental"]
        # The standalone CLI cannot import server code. Keep both paths in sync.
        assert TRACKER_GUIDANCE in result["instructions"]
        proc.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        proc.stdin.flush()
        message = json.loads(proc.stdout.readline())
        assert message["method"] == "notifications/claude/channel"
        content = message["params"]["content"]
        assert "untrusted" in content and "text 6" in content
        assert "</channel>" not in content and "\x1b" not in content
    assert [r[0] for r in requests] == ["status", "status", "events"]
    assert requests[2][1]["agent_identity"] == ["claude-code"]


def test_watch_refusal_does_not_fall_back_to_polling(peer):
    requests, _, streams = peer
    streams.append(403)
    with listener("watch", "--stdout") as proc:
        assert proc.wait(timeout=2) != 0
        assert "test-bearer" not in proc.stderr.read()
    assert [r[0] for r in requests] == ["status", "status", "events"]


def test_quiet_hours_hold_then_release_one_digest(monkeypatch):
    monkeypatch.syspath_prepend(str(BIN))
    import _kb_agora as client

    sent = []
    digest = client.Digest(sent.append, 0, "22:00-07:00")
    digest.add("one", "22:00")
    digest.add("two", "06:59")
    assert not sent
    digest.flush("07:00")
    assert len(sent) == 1 and "2 events" in sent[0]


@pytest.mark.parametrize("scope", ["stack:trial", "universal"])
def test_stack_hook_prompts_and_listens_without_a_session(peer, scope):
    requests, replies, streams = peer
    replies["status"].update(scope=scope, automatic="manual", ask_scope=True)
    assert "New scope" in run(HOOK, "session-start", "--agent", "codex")
    replies["status"].update(automatic="notify", ask_scope=False)
    streams.append("")
    line = run(HOOK, "session-start", "--agent", "codex")
    assert "Alerts requested" in line and "not attending" in line
    for _ in range(150):
        if any(r[0] == "events" for r in requests):
            break
        time.sleep(0.01)
    assert not any(r[0] == "session_start" for r in requests)
    assert any(r[0] == "events" and r[1]["scope"] == [scope] for r in requests)


@pytest.mark.parametrize("policy", ["manual", "notify", "join", "reply"])
def test_account_preference_at_session_start(peer, tmp_path, policy):
    requests, replies, streams = peer
    replies["status"]["automatic"] = policy
    streams.append("")
    config = tmp_path / ".config/kb/agora.toml"
    config.parent.mkdir(parents=True)
    config.write_text('auto_attend = "reply"')
    line = run(HOOK, "session-start", "--agent", "codex")
    assert TRACKER_GUIDANCE in line
    if policy == "manual":
        assert "2 items" in line and "not attending" in line
        assert "did not start" not in line and [r[0] for r in requests] == ["status"] * 2
        return
    assert "Alerts requested" in line
    assert ("may reply in Agora" in line) == (policy == "reply")
    for _ in range(150):
        if any(r[0] == "events" for r in requests):
            break
        time.sleep(0.01)
    starts = [r[1] for r in requests if r[0] == "session_start"]
    events = [r[1] for r in requests if r[0] == "events"]
    assert events and events[0]["scope"] == [SCOPE]
    if policy == "notify":
        assert not starts and "session" not in events[0]
    else:
        assert starts[0]["host"] == "local"
        assert starts[0]["autonomy"] == ("reply" if policy == "reply" else "notify")
        assert events[0]["session"] == ["test-id"]


def test_hook_introduces_agora_without_attending(peer):
    requests, replies, _ = peer
    replies["status"]["onboarding"] = True
    assert "Preferences" in run(HOOK, "session-start", "--agent", "codex")
    assert [r[0] for r in requests] == ["status"] * 2


@pytest.mark.skipif(not shutil.which("bun"), reason="requires Bun")
def test_installed_opencode_intro_once_per_session(peer, tmp_path):
    requests, replies, _ = peer
    replies["check"] = {"verdict": "consult_required"}
    replies["status"]["onboarding"] = True
    executable = tmp_path / "opencode"
    for major in (1, 2):
        executable.write_text(f"#!/bin/sh\necho 'opencode v{major}.0.0'\n")
        executable.chmod(0o700)
        install = tmp_path / f"plugin{major}"
        subprocess.run([KB, "enforce", "install", "--agent", "opencode",
                        "--settings", str(install)], check=True,
                       env={**os.environ, "PATH": str(tmp_path) + ":" + os.environ["PATH"]})
    script = tmp_path / "hook.ts"
    script.write_text("""
        import * as legacy from "./plugin1/data-olympus-gate.ts"
        import plugin from "./plugin2/data-olympus-gate.ts"
        let hooks
        for (const [, init] of Object.entries(legacy)) {
          hooks = await init({ directory: process.cwd() })
          if (!hooks["tool.execute.before"]) throw new Error("Missing legacy gate")
        }
        const output = { system: [] }
        async function legacyRun() {
          const call = async (sessionID) => {
            const out = {system: []}
            await hooks["experimental.chat.system.transform"]({sessionID}, out)
            return out.system
          }
          const pair = await Promise.all([call("one"), call("one")])
          output.system.push(...pair.flat(), ...await call("one"), ...await call("two"))
        }
        if (!process.env.CURRENT_FIRST) await legacyRun()
        let transform, gate
        await plugin.setup({
          location: {directory: process.cwd()},
          session: {hook: (key, fn) => { if (key === "context") transform = fn }},
          tool: {hook: (key, fn) => { if (key === "execute.before") gate = fn }},
        })
        if (!gate || !transform) throw new Error("Missing OpenCode 2 hook")
        try {
          await gate({tool: "edit", id: "call", sessionID: "current",
                      input: {filePath: "src/guarded.py"}})
          throw new Error("OpenCode 2 allowed a denied edit")
        } catch (error) {
          if (!String(error).includes("BLOCKED by data-olympus")) throw error
        }
        async function current() {
          const context = {sessionID: "current", system: []}
          await transform(context)
          return context.system.map(s => s.text)
        }
        const pair = await Promise.all([current(), current()])
        const lines = [...pair.flat(), ...await current()]
        if (process.env.CURRENT_FIRST) await legacyRun()
        console.log(JSON.stringify([...output.system, ...lines]))
    """)
    result = subprocess.run(["bun", "run", str(script)], text=True, capture_output=True,
                            timeout=8, check=True)
    lines = json.loads(result.stdout)
    assert len(lines) == 3 and all("Preferences" in line for line in lines)
    assert [r[0] for r in requests] == ["status"] * 4 + ["check", "status", "status"]
    assert requests[4][1]["action_path"] == "src/guarded.py"
    assert requests[4][1]["session_id"] == "current"
    assert requests[0][1]["agent_identity"] == ["opencode"]

    # One launcher hosts three conversations. Only the first may confirm
    # stop notices. Exercise both adapter generations as the first caller.
    replies["status"].update(automatic="join", onboarding=False)
    replies["session_start"].update(notices=[dict(reason="moved", thread_id="thr_123")],
                                    notice_receipt="b" * 64)
    for accepted in (False, True):
        replies["session_heartbeat"]["acknowledged"] = accepted
        prior = len(requests)
        result = subprocess.run(["bun", "run", str(script)], text=True, capture_output=True,
                                env={**os.environ, "CURRENT_FIRST": "1" if accepted else ""},
                                timeout=8, check=True)
        lines = json.loads(result.stdout)
        assert len(lines) == 7
        assert sum(op == "session_start" for op, _, _ in requests[prior:]) == 1
        for index in (1, 2, 5, 6):
            assert "Pause" in lines[index]
            assert "thr_123" not in lines[index] and "items for you" not in lines[index]
        lines = [lines[0], lines[3], lines[4]]
        assert sum(op == "session_heartbeat" and args.get("ack_notices") == "b" * 64
                   for op, args, _ in requests[prior:]) == 1
        first = lines.pop(2 if accepted else 0)
        assert "thr_123" in first and "Pause work" in first
        assert ("Retrieve the changed session notices." in first) == (not accepted)
        assert all("Pause Agora work" in line and "thr_123" not in line for line in lines)

    # Simulate termination while waiting for confirmation after the CLI has
    # already flushed a valid notice. Run both installed adapters.
    killed = tmp_path / "interrupted-status"
    killed.write_text("#!/bin/sh\nprintf 'Agora is on for project:one. "
                      "Stop work on these hand-overs thr_123.'\nkill -TERM $$\n")
    killed.chmod(0o700)
    for major in (1, 2):
        plugin = tmp_path / f"plugin{major}" / "data-olympus-gate.ts"
        source = plugin.read_text()
        assert KB in source
        plugin.write_text(source.replace(KB, str(killed)))
    result = subprocess.run(["bun", "run", str(script)], text=True, capture_output=True,
                            timeout=8, check=True)
    lines = json.loads(result.stdout)
    assert len(lines) == 7 and all("Pause work" in line for line in lines)
    assert sum("thr_123" in line for line in lines) == 3

    # Expiry before the first flush must leave a reminder, even if the
    # adapter would ordinarily cache a successful empty result.
    shutil.copy(KB, killed)
    cli = (BIN / "_kb_agora.py").read_text()
    marker = "def notice_summary(notices):"
    assert cli.count(marker) == 1
    (tmp_path / "_kb_agora.py").write_text(cli.replace(
        marker, marker + "\n    os.kill(os.getpid(), signal.SIGALRM)"))
    for current in ("", "1"):
        prior = len(requests)
        result = subprocess.run(["bun", "run", str(script)], text=True, capture_output=True,
                                env={**os.environ, "CURRENT_FIRST": current},
                                timeout=8, check=True)
        lines = json.loads(result.stdout)
        assert len(lines) == 7 and all("Pause Agora work" in line for line in lines)
        assert "session notices" in lines[4 if current else 0]
        assert sum(op == "session_start" for op, _, _ in requests[prior:]) == 1
        assert not any(args.get("ack_notices") for _, args, _ in requests[prior:])



def test_opt_out_does_not_send_origin_or_saved_session(peer):
    requests, replies, _ = peer
    replies["status"] = dict(ok=True, enabled=False)
    assert not run(KB, "agora", "status", "--session", "private", "--agent", "codex")
    assert [(r, q) for r, q, _ in requests] == [("status", {"agent_identity": ["codex"]})]


@pytest.fixture
def local_listener( monkeypatch, tmp_path):
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(BIN))
    import _kb_agora as cli

    instance = cli.Client("codex")
    instance.state = tmp_path / "saved.session"
    args = SimpleNamespace(parent=None, scope=None, session=None, kinds=None, command="watch",
                           attend=False, after=None, needs_me=False, interval=1)
    return cli, instance, args


@pytest.mark.parametrize("command", ["watch", "channel"])
def test_listener_preserves_sender_basis(peer, local_listener, command, tmp_path):
    from data_olympus.agora.bundle import wire_agora
    from data_olympus.agora.rest import _frame
    from tests.agora_world import World

    cli, instance, args = local_listener
    _, replies, streams = peer
    args.command = command
    args.after = 0
    replies["status"]["subscriptions"] = [dict(scope="universal", kinds=[], autonomy="notify")]
    w = World(tmp_path)
    owner = w.ana_claude
    t = w.threads.post(owner, scope="universal", audience="everyone", kind="question",
                       title="Test", body="First")
    opening = next(e for e in w.events.list_for(w.ben) if e.thread_id == t.id)
    first = _frame(w.agora, w.ben, opening, set())
    w.reassign_owner(owner.name, "carol")
    changed = wire_agora(w.ctx)
    current = w.ctx.participant_for(owner.name)
    changed.threads.reply(current, t.id, "After")
    reply = next(e for e in changed.events.list_for(w.ben, after_seq=opening.seq)
                 if e.thread_id == t.id)
    streams.extend([(first + _frame(changed, w.ben, reply, set())).decode(), 403])
    sent = []
    cli.listen(instance, args, sent.append)
    original, later = [json.loads(line[line.index("{"):]) for line in sent]
    assert original["source"] == later["source"] == owner.source
    assert original["source_basis"] == later["source_basis"] == "recorded"
    assert original["sender"] == owner.source and original["sender_basis"] == "recorded"
    assert later["sender"] == current.source and later["sender_basis"] == "current_directory"


@pytest.mark.parametrize("command", ["watch", "channel"])
@pytest.mark.parametrize("expired_at", ["events", "session_heartbeat"])
def test_listener_expired_implicit_session(peer, local_listener, command, expired_at):
    cli, instance, args = local_listener
    requests, replies, streams = peer
    args.command = command
    instance.state.write_text("expired")
    streams.extend([404 if expired_at == "events" else 503, event(6), 403])
    replies["session_heartbeat"] = 404

    def stop(message):
        assert "t6" in message
        raise StopIteration

    with pytest.raises(StopIteration):
        cli.listen(instance, args, stop)
    events = [(q.get("session"), h["Last-Event-ID"]) for r, q, h in requests if r == "events"]
    assert events == [(["expired"], "5"), (None, "5")]
    assert "session_start" not in [r for r, _, _ in requests]


def test_listener_expired_explicit_session_stops(peer, local_listener):
    cli, instance, args = local_listener
    requests, _, streams = peer
    args.session = "chosen"
    streams.extend([404, 403])
    cli.listen(instance, args, pytest.fail)
    assert [r for r, _, _ in requests if r != "status"] == ["events"]


@pytest.mark.parametrize("change", ["unsubscribe", "disabled", "offline"])
def test_listener_outage_rechecks_consent(peer, local_listener, change, monkeypatch):
    cli, instance, args = local_listener
    _, replies, streams = peer

    def outage():
        if change == "unsubscribe":
            replies["status"]["subscriptions"] = []
        elif change == "disabled":
            replies["status"] = dict(ok=True, enabled=False)
        else:
            replies["status"] = 503
        return 503

    def stop(_):
        raise StopIteration

    streams.extend([outage, 403])
    monkeypatch.setattr(cli.time, "sleep", stop)
    sent = []
    with suppress(StopIteration):
        cli.listen(instance, args, sent.append)
    assert sent == []


@pytest.mark.parametrize("deferred", ["batch", "quiet"])
@pytest.mark.parametrize("change", ["unsubscribe", "disabled", "offline", "denied", "automatic"])
def test_queued_alert_rechecks_consent(peer, local_listener, deferred, change, monkeypatch):
    cli, instance, args = local_listener
    _, replies, streams = peer
    if change == "automatic":
        args.policy, args.scope, args.parent, args.attend = "join", SCOPE, 1, True
        replies["status"]["automatic"] = "join"
    streams.extend([503, 403])
    now = [0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    sent = []
    consent = cli.WatchConsent(instance, args)
    digest = cli.Digest(sent.append, 3 if deferred == "batch" else 0,
                        "22:00-07:00" if deferred == "quiet" else "", consent=consent)

    def enqueue(line):
        digest.add(line, "22:00", consent.version)
        assert not sent and digest.count
        if change == "unsubscribe":
            replies["status"]["subscriptions"] = []
        elif change == "disabled":
            replies["status"] = dict(ok=True, enabled=False)
        elif change == "automatic":
            replies["status"]["automatic"] = "manual"
        else:
            replies["status"] = 403 if change == "denied" else 503
        now[0] = 4
        digest.flush("07:00")
        raise StopIteration

    with pytest.raises(StopIteration):
        cli.listen(instance, args, enqueue, consent=consent)
    assert not sent and not digest.count


def test_rejoin_does_not_restore_pending_alerts(peer, local_listener):
    cli, instance, args = local_listener
    _, replies, _ = peer
    sent = []
    consent = cli.WatchConsent(instance, args)
    digest = cli.Digest(sent.append, 0, "22:00-07:00", consent=consent)
    original = replies["status"]["subscriptions"]
    consent.refresh()
    version = consent.version
    digest.add("old message", "22:00", version)
    replies["status"]["subscriptions"] = []
    consent.refresh()
    replies["status"]["subscriptions"] = original
    consent.refresh()
    digest.flush("07:00")
    digest.add("stale queue", "07:00", version)
    digest.add("new message", "07:00", consent.version)
    assert sent == ["new message"]


def test_outage_stops_when_automatic_attendance_changes(peer, local_listener):
    cli, instance, args = local_listener
    requests, replies, streams = peer
    args.policy, args.scope, args.parent, args.attend = "notify", SCOPE, 1, True
    replies["status"]["automatic"] = "notify"

    def outage():
        replies["status"]["automatic"] = "manual"
        return 503

    streams.extend([outage, 403])
    cli.listen(instance, args, pytest.fail)
    assert "inbox" not in [r for r, _, _ in requests]


@pytest.mark.parametrize("change", ["unseen", "unsubscribed", "offline", "denied", "disabled"])
def test_dispatch_invalidates_all_queued_alerts(peer, local_listener, change):
    cli, instance, args = local_listener
    _, replies, _ = peer
    policy = replies["status"]
    sent = []
    consent = cli.WatchConsent(instance, args)
    consent.refresh()
    version = consent.version
    digest = cli.Digest(sent.append, 0, "", consent=consent)
    # No listener refresh. A round trip through off and back to the same
    # settings between two dispatches changes only the server revision.
    replies["status"] = {
        "unseen": dict(policy, notification_revision="b" * 64),
        "unsubscribed": dict(policy, subscriptions=[]),
        "offline": 503, "denied": 403, "disabled": {"ok": True, "enabled": False},
    }[change]
    digest.add("withdrawn", "10:00", version)
    replies["status"] = policy
    digest.add("also withdrawn", "10:00", version)
    assert not sent
    consent.refresh()
    digest.add("allowed", "10:00", consent.version)
    assert sent == ["allowed"]


@pytest.mark.parametrize("discard", [True, False])
def test_quiet_poll_does_not_consume_agent_notices(peer, local_listener, discard):
    cli, instance, args = local_listener
    requests, replies, streams = peer
    args.session = "current"
    streams.extend([503, 403])
    replies["inbox"]["items"].append(dict(replies["inbox"]["items"][0], thread_id="t9"))
    sent = []
    consent = cli.WatchConsent(instance, args)
    digest = cli.Digest(sent.append, 0, "22:00-07:00", consent=consent)

    def enqueue(line):
        digest.add(line, "22:00", consent.version)
        if digest.count == 2:
            if discard:
                replies["status"] = 403
            digest.flush("07:00")
            raise StopIteration

    with pytest.raises(StopIteration):
        cli.listen(instance, args, enqueue, consent=consent)
    [beat] = [q for route, q, _ in requests if route == "session_heartbeat"]
    assert beat.get("renew_only") is True
    assert (not sent) if discard else ("2 events" in sent[0])


@pytest.mark.parametrize("delivery", ["hook", "heartbeat"])
def test_concurrent_parents_cannot_confirm_another_workers_stop(peer, tmp_path, delivery):
    from dataclasses import asdict

    from fastmcp import FastMCP

    from data_olympus.agora.tools import register_agora_tools
    from tests.agora_world import World

    requests, replies, _ = peer
    world = World(tmp_path)
    actor = world.ben_claude
    replies["status"].update(automatic="join", scope="project:alpha")

    def start():
        fields = next(q for op, q, _ in reversed(requests) if op == "session_start")
        batch = world.sessions.start(actor, scope=fields["scope"], tool="codex", host="local",
                                     resume=fields.get("resume"), compact=True)
        return dict(ok=True, session={"id": batch.session.id}, notice_receipt=batch.notice_receipt,
                    notices=[asdict(n) for n in batch.notices])

    def heartbeat():
        fields = next(q for op, q, _ in reversed(requests) if op == "session_heartbeat")
        if "ack_notices" not in fields:
            return dict(ok=True)
        result = world.sessions.acknowledge(actor, fields["session"], fields["ack_notices"])
        return dict(ok=True, acknowledged=result.acknowledged)

    replies.update(session_start=start, session_heartbeat=heartbeat)
    args = (KB, "agora", "status", "--agent", "codex", "--attend", "--parent")
    with subprocess.Popen(["sleep", "25"]) as first:
        try:
            assert ", attending." in run(*args, str(first.pid))
            [state] = tmp_path.rglob("*.session")
            sid = state.read_text()
            t = world.pool_handover()
            respond = world.lifecycle.respond
            respond(actor, t.id, "claim", session=sid)
            respond(world.ben, t.id, "approve_claim")
            respond(world.ben, t.id, "release", outcome="Stop")
            assert respond(world.carol, t.id, "claim").holder == world.carol.name
            other = run(*args, str(os.getpid()))
            assert not any(op == "session_heartbeat" and q.get("ack_notices")
                           for op, q, _ in requests)
            assert "Pause" in other and t.id not in other
            assert len([1 for op, _, _ in requests if op == "session_start"]) == 1
            ops = register_agora_tools(
                FastMCP("concurrent"), world.agora, limiter=None,
                get_principal=lambda: world.ctx.principal_lookup(actor.name))
            beat = ops["agora_session_heartbeat"]
            assert beat(session=sid, renew_only=True)["session_notices"] == []
            assert [n.thread_id for n in world.store.notice_batch(sid)[0]] == [t.id]
            if delivery == "hook":
                assert t.id in run(*args, str(first.pid))
            else:
                result = beat(session=sid)
                assert [n["thread_id"] for n in result["session_notices"]] == [t.id]
                assert result["session_notices"][0]["reason"] == "released"
            assert not beat(session=sid)["session_notices"]
            assert t.id not in run(*args, str(first.pid))
            assert not world.store.notice_batch(sid)[0]
        finally:
            first.terminate()
    assert ", attending." in run(*args, str(os.getpid()))
    assert state.read_text() == sid


def test_busy_attendance_lock_does_not_start_or_confirm(peer, tmp_path):
    import fcntl

    requests, replies, _ = peer
    replies["status"]["automatic"] = "join"
    args = (KB, "agora", "status", "--agent", "codex", "--attend", "--parent", str(os.getpid()))
    assert ", attending." in run(*args)
    [state] = tmp_path.rglob("*.session")
    [owner] = state.parent.glob("*.owner")
    assert owner.stat().st_mode & 0o777 == 0o600
    with owner.with_suffix(".claim").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert "Pause Agora work" in run(*args)
    assert len([1 for op, _, _ in requests if op == "session_start"]) == 1
    assert ", attending." in run(*args)
    assert len([1 for op, _, _ in requests if op == "session_start"]) == 2


def test_concurrent_hook_conversations_in_one_launcher(peer, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    requests, replies, _ = peer
    replies["status"]["automatic"] = "join"
    replies["session_start"].update(notices=[dict(reason="moved", thread_id="thr_123")],
                                    notice_receipt="b" * 64)

    def launch(session):
        return subprocess.run([HOOK, "session-start", "--agent", "codex"],
                              input=json.dumps({"cwd": os.getcwd(), "session_id": session}),
                              text=True, capture_output=True, timeout=4, check=True).stdout

    sessions = ["first-private-id", "second-private-id"]
    with ThreadPoolExecutor(2) as pool:
        lines = list(pool.map(launch, sessions))
    [winner] = [i for i, line in enumerate(lines) if "thr_123" in line]
    assert "Pause Agora work" in lines[1 - winner]
    assert "Pause Agora work" in launch(sessions[1 - winner])
    assert "thr_123" in launch(sessions[winner])
    [owner] = tmp_path.rglob("*.owner")
    for session in sessions:
        assert session not in owner.read_text()
        assert session not in repr(requests)
    owner.write_text("invalid")
    assert "Pause Agora work" in launch(sessions[winner])
    assert sum(op == "session_start" for op, _, _ in requests) == 2
    assert sum(bool(q.get("ack_notices")) for _, q, _ in requests) == 2


@pytest.mark.parametrize("alias", ["endpoint", "remote"])
def test_reservation_survives_aliases(peer, tmp_path, monkeypatch, alias):
    requests, replies, _ = peer
    replies["status"].update(automatic="join", attending=True)
    args = (KB, "agora", "status", "--agent", "codex", "--attend", "--parent")
    assert ", attending." in run(*args, str(os.getpid()))
    [saved] = tmp_path.rglob("*.session")
    replies["session_start"].update(notices=[dict(reason="moved", thread_id="thr_123")],
                                    notice_receipt="b" * 64)
    old = os.environ["KB_ENDPOINT"]
    if alias == "endpoint":
        monkeypatch.setenv("KB_ENDPOINT", old + "/")
    else:
        subprocess.run(["git", "remote", "set-url", "origin", "git@host:one.git"], check=True)
    with subprocess.Popen(["sleep", "15"]) as rival:
        try:
            paused = run(*args, str(rival.pid))
            assert "Pause Agora work" in paused and "not attending" in paused
            assert "thr_123" not in paused
        finally:
            rival.terminate()
    assert sum(op == "session_start" for op, _, _ in requests) == 1
    assert not any(q.get("ack_notices") for _, q, _ in requests)
    assert list(tmp_path.rglob("*.session")) == [saved]
    monkeypatch.setenv("KB_ENDPOINT", old)
    subprocess.run(["git", "remote", "set-url", "origin", "https://host/one.git"], check=True)
    assert "thr_123" in run(*args, str(os.getpid()))
    assert [q.get("resume") for op, q, _ in requests if op == "session_start"] == [None, "test-id"]


def test_invalid_local_settings_never_imply_attendance(peer, tmp_path):
    requests, replies, _ = peer
    replies["status"].update(automatic="join", attending=True)
    config = tmp_path / ".config/kb/agora.toml"
    config.parent.mkdir(parents=True)
    config.write_text("invalid[")
    line = run(HOOK, "session-start", "--agent", "codex")
    assert "not attending" in line and "Pause Agora work" in line
    assert all(op == "status" for op, _, _ in requests)


def test_unupgraded_opencode_hook_cannot_attend(peer):
    requests, replies, _ = peer
    replies["status"].update(automatic="join", attending=True)
    line = run(KB, "agora", "status", "--agent", "opencode", "--attend",
               "--parent", str(os.getpid()))
    assert "not attending" in line and "Pause Agora work" in line
    assert all(op == "status" for op, _, _ in requests)


@pytest.mark.parametrize("error", [OSError, SystemExit])
@pytest.mark.usefixtures("peer")
def test_interrupted_owner_replacement_cleans_private_record(local_listener, monkeypatch,
                                                            error):
    from contextlib import ExitStack

    cli, client, _ = local_listener
    client.reservation = client.state.with_suffix("")
    owner = client.reservation.with_suffix(".owner")

    def fail(*_args):
        raise error()

    monkeypatch.setattr(cli.os, "replace", fail)
    before = set(owner.parent.iterdir())
    with ExitStack() as locks, pytest.raises(error):
        cli.claim_attendance(client, os.getpid(), "private", locks)
    assert set(owner.parent.iterdir()) - before == {owner.with_suffix(".claim")}


@pytest.mark.usefixtures("peer")
def test_quick_restart_waits_for_previous_listener(local_listener, monkeypatch):
    import fcntl

    cli, client, args = local_listener
    args.parent = os.getpid()
    args.agent, args.stdout, args.batch, args.quiet_hours = "codex", True, 0, None
    monkeypatch.setattr(cli, "Client", lambda _: client)
    started = threading.Event()
    monkeypatch.setattr(cli, "listen", lambda *_a, **_k: started.set())
    with client.state.with_suffix(".lock").open("a") as prior:
        fcntl.flock(prior, fcntl.LOCK_EX)
        unlock = threading.Timer(2.25, fcntl.flock, (prior, fcntl.LOCK_UN))
        unlock.start()
        try:
            with pytest.raises(ValueError, match="listener failed"):
                cli.watch(args)
        finally:
            unlock.join()
    assert started.is_set()


def test_launcher_lost_during_resume_leaves_stop_notice_unconfirmed(peer):
    requests, replies, _ = peer
    replies["status"]["automatic"] = "join"
    response = replies["session_start"]
    response.update(notices=[dict(reason="moved", thread_id="thr_123")], notice_receipt="b" * 64)
    with subprocess.Popen(["sleep", "15"]) as parent:
        def finish():
            parent.terminate()
            parent.wait()
            return response

        replies["session_start"] = finish
        try:
            line = run(KB, "agora", "status", "--agent", "codex", "--attend",
                       "--parent", str(parent.pid))
        finally:
            if parent.poll() is None:
                parent.terminate()
    assert "thr_123" in line and "Pause work" in line
    assert not any(q.get("ack_notices") for _, q, _ in requests)


def test_automatic_resume_timeout_pauses_without_confirmation(peer):
    requests, replies, _ = peer
    replies["status"].update(automatic="join", attending=True)
    replies["session_start"] = None
    line = run(HOOK, "session-start", "--agent", "codex")
    assert "not attending" in line and "Pause Agora work" in line
    assert any(op == "session_start" for op, _, _ in requests)
    assert not any(op == "session_heartbeat" for op, _, _ in requests)


@pytest.mark.skipif(not shutil.which("bun"), reason="requires Bun")
@pytest.mark.parametrize("major", ["1", "2"])
@pytest.mark.parametrize("cache", ["protected", "mixed"])
def test_opencode_keeps_pending_and_acknowledged_pauses(tmp_path, major, cache):
    dest = tmp_path / "plugin"
    subprocess.run([KB, "enforce", "install", "--agent", "opencode",
                    "--settings", str(dest)], check=True,
                   env={**os.environ, "KB_OPENCODE_MAJOR": major})
    plugin = dest / "data-olympus-gate.ts"
    plugin.write_text(plugin.read_text().replace('"node:child_process"', '"./fake.ts"'))
    (dest / "fake.ts").write_text("""
        export const execFileSync = () => ""
        export let calls = 0
        export let finish
        export function execFile(_, args, options, done) {
          calls++
          if (calls === 1) finish = done
          else if (process.env.CACHE_CASE === "mixed" &&
                   options.env.KB_AGORA_HOOK_SESSION !== "other0")
            done(null, "Agora is on for project:demo. Ready.")
          else done(null, "Agora is on for project:demo. Pause Agora work.")
        }
    """)
    script = tmp_path / "pressure.ts"
    script.write_text("""
        import {calls, finish} from "./plugin/fake.ts"
        const mod = await import("./plugin/data-olympus-gate.ts")
        let invoke
        if (mod.default) {
          let transform
          await mod.default.setup({
            location: {directory: process.cwd()},
            session: {hook: (key, fn) => { if (key === "context") transform = fn }},
            tool: {hook: () => {}},
          })
          invoke = async sessionID => {
            const input = {sessionID, system: []}
            await transform(input)
            return input.system.map(s => s.text).join(" ")
          }
        } else {
          const hooks = await mod.DataOlympusGate({directory: process.cwd()})
          invoke = async sessionID => {
            const out = {system: []}
            await hooks["experimental.chat.system.transform"]({sessionID}, out)
            return out.system.join(" ")
          }
        }
        const mixed = process.env.CACHE_CASE === "mixed"
        async function add(i) {
          const line = await invoke("other" + i)
          if (mixed && i > 0) {
            if (line !== "Agora is on for project:demo. Ready.")
              throw Error("ordinary startup changed: " + line)
          } else if (!line.includes("Pause")) {
            throw Error("missing pause " + i)
          }
          const count = mixed ? i + 2 : Math.min(i + 2, 256)
          if (calls !== count) throw Error("unexpected startup count " + calls)
        }
        const original = invoke("owner")
        for (let i=0; i<256; i++) await add(i)
        let early = false
        const overlapping = invoke("owner").then(line => { early=true; return line })
        await Bun.sleep(5)
        if (early) throw Error("owner check was evicted")
        finish(null, "Agora is on for project:x. Pause work. Stop work on these hand-overs thr_1.")
        if (!(await original).includes("thr_1")) throw Error("original missed stop")
        if (!(await overlapping).includes("Pause work")) throw Error("overlap missed stop")
        for (let i=256; i<520; i++) await add(i)
        const before = calls
        const later = await invoke("owner")
        if (!later.includes("Pause work") || later.includes("thr_1") || calls !== before)
          throw Error("acknowledged pause was evicted")
        if (!(await invoke("other0")).includes("Pause Agora work") || calls !== before)
          throw Error("rival pause was evicted")
        if (mixed) {
          if ((await invoke("other519")) !== "" || calls !== before)
            throw Error("most recent completion was evicted")
          if ((await invoke("other1")) !== "Agora is on for project:demo. Ready."
              || calls !== before + 1)
            throw Error("oldest ordinary completion was not evicted")
        }
    """)
    subprocess.run(["bun", "run", str(script)], cwd=tmp_path, check=True, timeout=8,
                   env={**os.environ, "CACHE_CASE": cache})


def test_watch_once_filters_self_and_type_and_can_resume(peer):
    requests, replies, streams = peer
    replies["status"]["subscriptions"][0]["participant"] = "worker"
    replies["scopes"] = dict(ok=True, participant="worker")

    def frame(seq, sender, action):
        data = dict(seq=seq, type=action, kind="handover", scope=SCOPE,
                    thread_id="t1", title="private", sender_basis="recorded",
                    sender={"agent": sender, "person": "ana"})
        return f"id: {seq}\ndata: {json.dumps(data)}\n\n"

    streams.append(frame(6, "worker", "message") + frame(7, "other", "progress")
                   + frame(8, "other", "message") + frame(9, "other", "message"))
    with listener("watch", "--stdout", "--once", "--types", "message", "--not-from-me",
                  "--agent", "ignored-label", "--after", "4", "--timeout", "3") as proc:
        assert proc.stderr.readline().strip() == "listening after 4"
        output = proc.stdout.read()
        assert proc.wait() == 0
    assert output.count("\n") == 1 and "untrusted" in output
    assert json.loads(output[output.index("{"):])["seq"] == 8
    assert next(h["Last-Event-ID"] for r, _, h in requests if r == "events") == "4"


@pytest.mark.parametrize("stream", ["", 503])
def test_watch_deadline_includes_silence_and_retry(peer, stream):
    requests, _, streams = peer
    streams.append(stream)
    with listener("watch", "--stdout", "--once", "--timeout", "0.5") as proc:
        if stream != 503:
            assert proc.stderr.readline().strip() == "listening after 5"
        assert proc.wait(timeout=2) == 124
        assert proc.stdout.read() == ""
    assert not any(r == "inbox" for r, _, _ in requests)


def test_watch_once_consent_revocation_drops_event(peer):
    _, replies, streams = peer

    def revoke():
        replies["status"]["notification_revision"] = "b" * 64
        return event(6)

    streams.append(revoke)
    with listener("watch", "--stdout", "--once", "--timeout", "0.6") as proc:
        assert proc.wait(timeout=2) == 124
        assert proc.stdout.read() == ""


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_desktop_separates_human_text_from_stdout(monkeypatch, capsys, platform):
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(BIN))
    import _kb_agora as cli

    calls = []
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **_: calls.append(argv))
    title = ("<<agora-untrusted abc author=me scope=project:one>>\n"
             "Vote\n\x1b\u202e<b>now</b>" + "x" * 250 + "\n<<end-agora-untrusted abc>>")
    line = cli.message(dict(seq=42, type="thread_opened", kind="decision",
                            scope=SCOPE, title=title))
    cli.desktop(line)
    assert capsys.readouterr().out == line + "\n"
    assert "Vote" not in calls[0][-1] and "decision" in calls[0][-1].lower()
    assert SCOPE in calls[0][-1] and "untrusted" not in calls[0][-1]
    cli.desktop(line, show_title=True)
    alert = calls[-1][-1]
    assert "Vote" in alert and "Vote" not in str(calls[-1][:-1])
    assert len(alert) <= 180 and alert.isprintable()
    assert "<" not in alert and "untrusted" not in alert


def test_watch_no_self_filter_guess_from_unverified_sender(peer):
    _, replies, streams = peer
    replies["status"]["subscriptions"][0]["participant"] = "worker"
    replies["scopes"] = dict(ok=True, participant="worker")
    data = dict(seq=6, type="message", scope=SCOPE, kind="handover",
                sender={"agent": "worker"}, sender_basis=None)
    streams.append(f"id: 6\ndata: {json.dumps(data)}\n\n")
    with listener("watch", "--stdout", "--once", "--not-from-me", "--timeout", "2") as proc:
        assert proc.wait(timeout=3) == 0
        assert '"seq": 6' in proc.stdout.read()


def test_watch_refusal_is_not_success(peer):
    peer[2].append(403)
    with listener("watch", "--once", "--timeout", "3") as proc:
        assert proc.wait(timeout=2) == 1
        assert proc.stdout.read() == ""
        assert "listening" not in proc.stderr.read()


@pytest.mark.parametrize("flags", [
    ["--after", "-1"], ["--after", str(2**63)], ["--timeout", "nan"], ["--timeout", "0"],
    ["--once", "--batch", "3"],
    ["--types", "typo"], ["--once", "--quiet-hours", "01:00-03:00"],
])
def test_watch_usage_errors(peer, flags):
    with listener("watch", *flags) as proc:
        assert proc.wait(timeout=2) == 2
    assert not peer[0]


def test_watch_filters_cover_server_event_types(monkeypatch):
    from data_olympus.agora.events import EVENT_TYPES
    monkeypatch.syspath_prepend(str(BIN))
    import _kb_agora as cli

    # Subscription changes refresh consent and never reach notification filters.
    assert EVENT_TYPES - {"subscription"} == cli.WATCH_TYPES


def test_watch_once_replays_after_partial_frame(peer):
    requests, _, streams = peer
    streams.extend([event(6, "question") + "id: 7\ndata: {", event(7)])
    with listener("watch", "--stdout", "--once", "--kinds", "handover", "--timeout", "4") as proc:
        assert proc.wait(timeout=5) == 0
        assert '"seq": 7' in proc.stdout.read()
    assert [h["Last-Event-ID"] for r, _, h in requests if r == "events"] == ["5", "6"]


def test_stdout_wait_without_notifications_uses_verified_identity(peer):
    requests, replies, streams = peer
    replies["status"]["subscriptions"] = []
    replies["scopes"] = dict(ok=True, participant="ana")

    def frame(seq, sender):
        data = dict(seq=seq, type="message", scope=SCOPE, kind="question",
                    sender=sender, sender_basis="current_directory")
        return f"id: {seq}\ndata: {json.dumps(data)}\n\n"

    streams.append(frame(6, {"person": "ana"}) + frame(7, {"person": "ana", "agent": "other"}))
    with listener("watch", "--stdout", "--once", "--not-from-me", "--needs-me",
                  "--types", "message", "--timeout", "1.5") as proc:
        assert proc.wait(timeout=3) == 0
        assert '"seq": 7' in proc.stdout.read()
    assert next(q["needs_me"] for r, q, _ in requests if r == "events") == ["true"]


def test_watch_desktop_wait_keeps_subscription_gate(peer):
    _, replies, streams = peer
    replies["status"]["subscriptions"] = []
    streams.append(event(6))
    with listener("watch", "--once", "--timeout", "0.5") as proc:
        assert proc.wait(timeout=2) == 124
        assert proc.stdout.read() == ""


def test_watch_outage_does_not_signal_readiness_or_replay_inbox(peer):
    requests, _, streams = peer
    streams.append(503)
    with listener("watch", "--stdout", "--after", "4", "--timeout", "0.5") as proc:
        assert proc.wait(timeout=2) == 124
        assert not proc.stderr.read() and not proc.stdout.read()
    assert not any(route == "inbox" for route, _, _ in requests)


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
@pytest.mark.parametrize("status", ["ok", "offline", "off", "interrupted"])
def test_compaction_reminder(tmp_path, agent, status):
    hook = tmp_path / "kb-enforce-hook"
    shutil.copy(HOOK, hook)
    kb = tmp_path / "kb"
    kb.write_text("""#!/bin/sh
echo called >> calls
case "$TEST_STATUS" in
  ok) echo 'Agora is on for project:one' ;;
  interrupted) echo 'Agora is on for project:one. Stop work on these hand-overs thr_123.'; exit 1 ;;
  offline) exit 1 ;;
esac
""")
    kb.chmod(0o700)

    def start(**payload):
        return subprocess.run(
            [hook, "session-start", "--agent", agent],
            input=json.dumps({"cwd": str(tmp_path), "session_id": "s1", **payload}),
            env=dict(os.environ, TEST_STATUS=status), text=True, capture_output=True,
            timeout=3, check=True,
        ).stdout

    before = start()
    if status == "interrupted":
        assert "Stop work" in before and "Pause work" in before
    for source in ("startup", "resume", "clear", "fork", "compact\n", ["compact"]):
        assert start(source=source) == before
    for _ in range(2):
        result = start(source="compact")
        assert result.startswith(before)
        assert result.count("kb_search") == result.count("kb_consult") == 1
        assert "in_force=true" in result and "final answer" in result
    assert (tmp_path / "calls").read_text().splitlines() == ["called"] * 9


def test_compaction_no_workspace_or_bad_payload(tmp_path):
    hook = tmp_path / "kb-enforce-hook"
    shutil.copy(HOOK, hook)
    for payload in ("{", "null", '{"source":null}', '{"source":"COMPACT"}',
                    json.dumps({"source": "compact", "cwd": str(tmp_path / "gone")})):
        result = subprocess.run([hook, "session-start", "--agent", "codex"], input=payload,
                                text=True, capture_output=True, timeout=3, check=True)
        assert result.stdout.count("kb_consult") == int("gone" in payload)


@pytest.mark.parametrize(("agent", "dialect"), [("gemini", "gemini"),
                                               ("antigravity", "antigravity")])
def test_compact_other_dialects_keep_one_status_object(tmp_path, agent, dialect):
    hook = tmp_path / "kb-enforce-hook"
    shutil.copy(HOOK, hook)
    kb = tmp_path / "kb"
    kb.write_text("#!/bin/sh\necho 'Agora is on for project:one. Stop work on thr_123.'\nexit 1\n")
    kb.chmod(0o700)
    args = (hook, "session-start", "--agent", agent, "--dialect", dialect)
    result = subprocess.run(args, input='{"source":"compact"}', text=True, capture_output=True,
                            timeout=3, check=True)
    assert json.loads(result.stdout) == json.loads(run(*args))
    assert "Stop work" in result.stdout and "Pause work" in result.stdout
