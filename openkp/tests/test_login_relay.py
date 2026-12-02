"""Tests for the passcode relay: SessionStore's pending-login handling, the
cross-process lock, and the three login tools.

These tests use a scripted stand-in for `LoginFlow`. They cover OpenKP's own
bookkeeping around a login. They do NOT cover how `LoginFlow` reads Kaiser's
pages, on purpose: the code-entry screen has not been captured yet, and a
hand-written fixture of it would only prove the code agrees with a guess.
See ADR-008 and `docs/research/endpoints/auth.md`.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from openkp import mcp_server
from openkp.safety import redact_for_audit
from openkp.scrapers.auth import (
    STATE_LOGGED_IN,
    STATE_MANUAL,
    STATE_PASSCODE_CHOICE,
    STATE_PASSCODE_ENTRY,
    KaiserSession,
    LoginBusy,
    LoginPending,
    LoginStepError,
    clean_passcode,
    destination_channel,
    match_destination,
)
from openkp.scrapers.session import LOGIN_LOCK_STALE_SECONDS, SessionStore

# Made-up masked labels in the style Kaiser shows. Not anyone's real contact info.
EMAIL = "ab****@example.com"
PHONE = "*******00"
DESTINATIONS = [EMAIL, PHONE]
GOOD_CODE = "123456"


def _session() -> KaiserSession:
    return KaiserSession(
        cookies=[{"name": "k", "value": "v", "domain": ".kp.org", "path": "/"}],
        user_agent="test-ua",
    )


class FakeFlow:
    """Scripted LoginFlow. Starts on the passcode-choice screen by default."""

    def __init__(self, start_state: str = STATE_PASSCODE_CHOICE) -> None:
        self._start_state = start_state
        self.state = STATE_MANUAL
        self.destinations: list[str] = []
        self.expired = False
        self.closed = False
        self.seconds_left = 600.0
        self.sent_to: str | None = None
        self.sent_channel: str | None = None
        self.codes: list[str] = []
        self.close_calls = 0
        self.finished_by_hand = False

    async def start(self) -> str:
        self.state = self._start_state
        if self.state == STATE_PASSCODE_CHOICE:
            self.destinations = list(DESTINATIONS)
        return self.state

    async def refresh(self) -> str:
        if self.finished_by_hand:
            self.state = STATE_LOGGED_IN
        return self.state

    async def send_passcode(self, choice: str) -> str:
        if self.state != STATE_PASSCODE_CHOICE:
            raise LoginStepError("not on the choice screen")
        self.sent_to = match_destination(choice, self.destinations)
        self.sent_channel = destination_channel(self.sent_to)
        self.state = STATE_PASSCODE_ENTRY
        return self.state

    async def submit_passcode(self, code: str) -> str:
        if self.state != STATE_PASSCODE_ENTRY:
            raise LoginStepError("not on the entry screen")
        code = clean_passcode(code)
        self.codes.append(code)
        if code == GOOD_CODE:
            self.state = STATE_LOGGED_IN
        return self.state

    async def harvest(self) -> KaiserSession:
        return _session()

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True


class _Store(SessionStore):
    keepalive_interval_seconds = 3600  # don't pulse in these tests

    def __init__(self, data_dir: Path, *flows: FakeFlow) -> None:
        super().__init__(data_dir, "u", "p")
        self.flows = list(flows) or [FakeFlow()]
        self.started: list[FakeFlow] = []

    def _new_login_flow(self):  # type: ignore[override]
        flow = self.flows.pop(0)
        self.started.append(flow)
        return flow


async def _shutdown(store: SessionStore) -> None:
    """Cancel background tasks so the event loop closes clean."""
    for task in (store._keepalive_task, store._login_expiry_task):
        if task is not None and not task.done():
            task.cancel()
    await asyncio.sleep(0)


# --- pure helpers ----------------------------------------------------------


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        (EMAIL, EMAIL),
        (PHONE, PHONE),
        ("1", EMAIL),
        ("2", PHONE),
        ("email", EMAIL),
        ("Phone", PHONE),
        (" text ", PHONE),
        ("sms", PHONE),
    ],
)
def test_match_destination_accepts_label_position_or_channel(choice: str, expected: str):
    assert match_destination(choice, DESTINATIONS) == expected


@pytest.mark.parametrize("choice", ["", "3", "0", "fax", "someone@example.com"])
def test_match_destination_rejects_unknown_choice(choice: str):
    with pytest.raises(LoginStepError):
        match_destination(choice, DESTINATIONS)


def test_match_destination_rejects_ambiguous_channel():
    with pytest.raises(LoginStepError):
        match_destination("phone", ["*******00", "*******11"])


def test_match_destination_error_does_not_echo_the_labels():
    with pytest.raises(LoginStepError) as info:
        match_destination("fax", DESTINATIONS)
    assert EMAIL not in str(info.value)
    assert PHONE not in str(info.value)


def test_destination_channel_never_returns_the_label():
    assert destination_channel(EMAIL) == "email"
    assert destination_channel(PHONE) == "phone"


@pytest.mark.parametrize(("raw", "cleaned"), [("123456", "123456"), (" 123 456 ", "123456"), ("123-456", "123456")])
def test_clean_passcode_strips_spacing(raw: str, cleaned: str):
    assert clean_passcode(raw) == cleaned


@pytest.mark.parametrize("raw", ["", "77", "99999999999999", "99 88!7", "<script>"])
def test_clean_passcode_rejects_junk_without_echoing_it(raw: str):
    with pytest.raises(LoginStepError) as info:
        clean_passcode(raw)
    if raw.strip():
        assert raw not in str(info.value)


def test_login_pending_message_carries_no_destinations():
    exc = LoginPending(STATE_PASSCODE_CHOICE, DESTINATIONS)
    assert exc.destinations == DESTINATIONS
    assert EMAIL not in str(exc)
    assert PHONE not in str(exc)
    assert "login_send_passcode" in str(exc)


def test_audit_redaction_covers_passcodes():
    scrubbed = redact_for_audit({"passcode": GOOD_CODE, "code": GOOD_CODE, "otp": GOOD_CODE, "channel": "email"})
    assert GOOD_CODE not in json.dumps(scrubbed)
    assert scrubbed["channel"] == "email"


# --- SessionStore: pending logins -----------------------------------------


async def test_passcode_screen_raises_pending_and_keeps_browser_open(tmp_path: Path):
    store = _Store(tmp_path)
    with pytest.raises(LoginPending) as info:
        await store.get_session()

    flow = store.started[0]
    assert info.value.state == STATE_PASSCODE_CHOICE
    assert flow.close_calls == 0
    assert (tmp_path / "login.lock").exists()
    assert store.login_payload() == {
        "status": STATE_PASSCODE_CHOICE,
        "next": store.login_payload()["next"],
        "seconds_left": 600,
        "destinations": DESTINATIONS,
    }
    await _shutdown(store)


async def test_second_call_reuses_the_pending_flow(tmp_path: Path):
    store = _Store(tmp_path)
    for _ in range(3):
        with pytest.raises(LoginPending):
            await store.get_session()
    assert len(store.started) == 1
    await _shutdown(store)


async def test_full_relay_logs_in_and_cleans_up(tmp_path: Path):
    store = _Store(tmp_path)
    with pytest.raises(LoginPending):
        await store.get_session()
    flow = store.started[0]

    sent = await store.login_send_passcode("phone")
    assert sent["status"] == STATE_PASSCODE_ENTRY
    assert sent["sent_via"] == "phone"
    assert "destinations" not in sent
    assert flow.sent_to == PHONE

    done = await store.login_submit_passcode("123 456")
    assert done == {"status": STATE_LOGGED_IN}
    assert flow.close_calls == 1
    assert not (tmp_path / "login.lock").exists()
    assert KaiserSession.load_from(tmp_path / "session.json") == _session()

    # No new browser: the session is in memory now.
    assert await store.get_session() == _session()
    assert len(store.started) == 1
    await _shutdown(store)


async def test_rejected_passcode_stays_pending_and_can_retry(tmp_path: Path):
    store = _Store(tmp_path)
    with pytest.raises(LoginPending):
        await store.get_session()
    await store.login_send_passcode("email")

    again = await store.login_submit_passcode("000000")
    assert again["status"] == STATE_PASSCODE_ENTRY
    assert store.started[0].close_calls == 0

    assert (await store.login_submit_passcode(GOOD_CODE))["status"] == STATE_LOGGED_IN
    await _shutdown(store)


async def test_login_finished_by_hand_is_picked_up(tmp_path: Path):
    store = _Store(tmp_path)
    with pytest.raises(LoginPending):
        await store.get_session()
    store.started[0].finished_by_hand = True

    assert await store.get_session() == _session()
    assert store.started[0].close_calls == 1
    await _shutdown(store)


async def test_login_status_picks_up_manual_finish_but_never_starts_a_login(tmp_path: Path):
    store = _Store(tmp_path)
    assert (await store.login_status())["status"] == "idle"
    assert store.started == []

    with pytest.raises(LoginPending):
        await store.get_session()
    assert (await store.login_status())["status"] == STATE_PASSCODE_CHOICE
    store.started[0].finished_by_hand = True
    assert await store.login_status() == {"status": STATE_LOGGED_IN}
    await _shutdown(store)


async def test_unrecognized_screen_is_manual_required(tmp_path: Path):
    store = _Store(tmp_path, FakeFlow(start_state=STATE_MANUAL))
    with pytest.raises(LoginPending) as info:
        await store.get_session()
    assert info.value.state == STATE_MANUAL
    with pytest.raises(LoginStepError):
        await store.login_submit_passcode(GOOD_CODE)
    await _shutdown(store)


async def test_relay_steps_without_a_pending_login_are_refused(tmp_path: Path):
    store = _Store(tmp_path)
    with pytest.raises(LoginStepError):
        await store.login_send_passcode("email")
    with pytest.raises(LoginStepError):
        await store.login_submit_passcode(GOOD_CODE)
    assert store.started == []


async def test_expired_flow_is_closed_and_replaced(tmp_path: Path):
    store = _Store(tmp_path, FakeFlow(), FakeFlow())
    with pytest.raises(LoginPending):
        await store.get_session()
    first = store.started[0]
    first.expired = True

    with pytest.raises(LoginPending):
        await store.get_session()
    assert first.close_calls == 1
    assert len(store.started) == 2
    await _shutdown(store)


async def test_closed_window_starts_over(tmp_path: Path):
    store = _Store(tmp_path, FakeFlow(), FakeFlow(start_state=STATE_LOGGED_IN))
    with pytest.raises(LoginPending):
        await store.get_session()
    store.started[0].closed = True

    assert await store.get_session() == _session()
    assert len(store.started) == 2
    await _shutdown(store)


async def test_abandoned_login_times_out_and_releases_the_profile(tmp_path: Path):
    flow = FakeFlow()
    flow.seconds_left = 0.01
    store = _Store(tmp_path, flow)
    with pytest.raises(LoginPending):
        await store.get_session()

    await asyncio.sleep(0.05)
    assert flow.close_calls == 1
    assert store._login is None
    assert not (tmp_path / "login.lock").exists()


async def test_failed_start_closes_browser_and_releases_lock(tmp_path: Path):
    class Broken(FakeFlow):
        async def start(self) -> str:
            raise RuntimeError("chromium would not launch")

    flow = Broken()
    store = _Store(tmp_path, flow)
    with pytest.raises(RuntimeError):
        await store.get_session()
    assert flow.close_calls == 1
    assert not (tmp_path / "login.lock").exists()


# --- automatic destination -------------------------------------------------


async def test_configured_destination_sends_the_passcode_without_asking(tmp_path: Path):
    store = _Store(tmp_path)
    store.passcode_destination = "phone"
    with pytest.raises(LoginPending) as info:
        await store.get_session()

    assert info.value.state == STATE_PASSCODE_ENTRY
    assert store.started[0].sent_to == PHONE
    payload = store.login_payload()
    assert payload["status"] == STATE_PASSCODE_ENTRY
    assert payload["sent_via"] == "phone"
    events = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    assert events[-1]["automatic"] is True
    assert events[-1]["channel"] == "phone"
    assert PHONE not in (tmp_path / "audit.log").read_text()

    # The member still supplies the code.
    assert (await store.login_submit_passcode(GOOD_CODE))["status"] == STATE_LOGGED_IN
    await _shutdown(store)


async def test_automatic_send_happens_once_per_login(tmp_path: Path):
    store = _Store(tmp_path)
    store.passcode_destination = "email"
    sends = 0
    flow = store.flows[0]
    real_send = flow.send_passcode

    async def counting_send(choice: str) -> str:
        nonlocal sends
        sends += 1
        return await real_send(choice)

    flow.send_passcode = counting_send  # type: ignore[method-assign]
    for _ in range(3):
        with pytest.raises(LoginPending):
            await store.get_session()
    assert sends == 1
    await _shutdown(store)


async def test_automatic_send_falls_back_to_asking_when_it_cannot_match(tmp_path: Path):
    flow = FakeFlow()

    async def start_email_only() -> str:
        flow.state = STATE_PASSCODE_CHOICE
        flow.destinations = [EMAIL]
        return flow.state

    flow.start = start_email_only  # type: ignore[method-assign]
    store = _Store(tmp_path, flow)
    store.passcode_destination = "phone"
    with pytest.raises(LoginPending) as info:
        await store.get_session()
    assert info.value.state == STATE_PASSCODE_CHOICE
    assert flow.sent_to is None
    await _shutdown(store)


def test_passcode_destination_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from openkp.config import load_config

    monkeypatch.setenv("KP_USERNAME", "u")
    monkeypatch.setenv("KP_PASSWORD", "p")
    monkeypatch.setenv("OPENKP_DATA_DIR", str(tmp_path))
    for raw, expected in [("Phone", "phone"), ("email", "email"), ("", None), ("carrier-pigeon", None)]:
        monkeypatch.setenv("OPENKP_PASSCODE_DESTINATION", raw)
        assert load_config().passcode_destination == expected


# --- cross-process lock ----------------------------------------------------


def _write_lock(tmp_path: Path, *, pid: int, age: float) -> None:
    (tmp_path / "login.lock").write_text(json.dumps({"pid": pid, "at": time.time() - age}))


async def test_another_process_mid_login_means_busy(tmp_path: Path):
    _write_lock(tmp_path, pid=os.getppid(), age=5)  # a live process that isn't us
    store = _Store(tmp_path)
    with pytest.raises(LoginBusy):
        await store.get_session()
    assert store.started == []
    # Not ours, so we leave it alone.
    assert (tmp_path / "login.lock").exists()


@pytest.mark.skipif(os.name == "nt", reason="pid liveness is not probed on Windows")
async def test_fresh_lock_from_a_dead_process_is_taken_over(tmp_path: Path):
    import subprocess
    import sys

    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    _write_lock(tmp_path, pid=gone.pid, age=5)
    store = _Store(tmp_path, FakeFlow(start_state=STATE_LOGGED_IN))
    assert await store.get_session() == _session()
    await _shutdown(store)


async def test_old_lock_is_taken_over_even_if_its_owner_looks_alive(tmp_path: Path):
    _write_lock(tmp_path, pid=os.getppid(), age=LOGIN_LOCK_STALE_SECONDS + 10)
    store = _Store(tmp_path, FakeFlow(start_state=STATE_LOGGED_IN))
    assert await store.get_session() == _session()
    await _shutdown(store)


async def test_unreadable_lock_is_taken_over(tmp_path: Path):
    (tmp_path / "login.lock").write_text("not json")
    store = _Store(tmp_path, FakeFlow(start_state=STATE_LOGGED_IN))
    assert await store.get_session() == _session()
    await _shutdown(store)


# --- MCP tools -------------------------------------------------------------


@pytest.fixture
def tool_store(tmp_path: Path):
    store = _Store(tmp_path)
    cfg = SimpleNamespace(data_dir=tmp_path, username="u", password="p", log_level="INFO")
    with (
        patch.object(mcp_server, "_get_session_store", return_value=store),
        patch.object(mcp_server, "load_config", return_value=cfg),
    ):
        yield store


def _audit(tmp_path: Path) -> list[dict]:
    path = tmp_path / "audit.log"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


async def test_session_check_reports_passcode_choice_instead_of_hanging(tool_store: _Store):
    result = await mcp_server.session_check()
    assert result["status"] == STATE_PASSCODE_CHOICE
    assert result["destinations"] == DESTINATIONS
    await _shutdown(tool_store)


async def test_tools_walk_the_relay_and_audit_without_the_code(tool_store: _Store, tmp_path: Path):
    await mcp_server.session_check()
    assert (await mcp_server.login_send_passcode("email"))["status"] == STATE_PASSCODE_ENTRY
    assert await mcp_server.login_submit_passcode(GOOD_CODE) == {"status": STATE_LOGGED_IN}

    events = _audit(tmp_path)
    assert [(e["tool"], e["phase"]) for e in events] == [
        ("login_send_passcode", "intent"),
        ("login_send_passcode", "result"),
        ("login_submit_passcode", "intent"),
        ("login_submit_passcode", "result"),
    ]
    assert events[0]["channel"] == "email"
    raw = (tmp_path / "audit.log").read_text()
    assert GOOD_CODE not in raw
    assert EMAIL not in raw
    await _shutdown(tool_store)


async def test_send_passcode_with_bad_destination_sends_nothing(tool_store: _Store, tmp_path: Path):
    await mcp_server.session_check()
    result = await mcp_server.login_send_passcode("fax")
    assert result["status"] == "error"
    assert result["login"]["status"] == STATE_PASSCODE_CHOICE
    assert tool_store.started[0].sent_to is None
    assert _audit(tmp_path) == []
    await _shutdown(tool_store)


async def test_submit_passcode_with_nothing_pending_is_a_clean_error(tool_store: _Store):
    result = await mcp_server.login_submit_passcode(GOOD_CODE)
    assert result["status"] == "error"
    assert result["login"]["status"] == "idle"
    assert GOOD_CODE not in json.dumps(result)


async def test_unexpected_failure_reports_type_only(tool_store: _Store, tmp_path: Path):
    await mcp_server.session_check()
    await mcp_server.login_send_passcode("email")

    async def boom(code: str) -> str:
        raise RuntimeError(f"page exploded while typing {code}")

    tool_store.started[0].submit_passcode = boom  # type: ignore[method-assign]
    result = await mcp_server.login_submit_passcode(GOOD_CODE)
    assert result["status"] == "error"
    assert result["error"] == "RuntimeError"
    assert GOOD_CODE not in json.dumps(result)
    assert GOOD_CODE not in (tmp_path / "audit.log").read_text()
    await _shutdown(tool_store)
