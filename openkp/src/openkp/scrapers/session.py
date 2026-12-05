"""Session lifecycle for OpenKP.

Wraps `KaiserSession` with persistence, keepalive, and re-auth logic.

Responsibilities:
- Persist cookies to `data_dir/session.json` (chmod 0600) after an interactive
  login so we can reuse them silently on next startup.
- On startup: load the persisted cookies, probe /mychartcn/keepalive.asp via
  httpx. If the probe succeeds, we're alive without a browser. If it fails,
  start a `LoginFlow`.
- Hold a `LoginFlow` open when Kaiser asks for a one-time passcode, and
  expose the relay steps (`login_send_passcode`, `login_submit_passcode`)
  so the member can finish from wherever they are. See ADR-008.
- Pulse /mychartcn/keepalive.asp in the background so Kaiser doesn't kill the
  session between MCP tool calls.
- Detect expiry (401 / 302-to-Ping on any request) and clear state.
- Expose `get_session()` to the rest of the code as the single source of truth.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx

from openkp.safety import audit_log_event
from openkp.scrapers.auth import (
    LOGIN_FLOW_TTL_S,
    NEXT_STEP,
    STATE_LOGGED_IN,
    STATE_PASSCODE_CHOICE,
    KaiserSession,
    LoginBusy,
    LoginFlow,
    LoginPending,
    LoginStepError,
)

logger = logging.getLogger(__name__)

KP_BASE = "https://healthy.kaiserpermanente.org"
PING_REDIRECT_HOST = "identityauth.kaiserpermanente.org"
KEEPALIVE_PATH = "/mychartcn/keepalive.asp"
# MyChart's UI pulses every ~30s. Matching that avoids looking anomalous.
KEEPALIVE_INTERVAL_SECONDS = 30.0
LOGIN_LOCK_FILENAME = "login.lock"
# A lock older than this belongs to a process that died mid-login.
LOGIN_LOCK_STALE_SECONDS = LOGIN_FLOW_TTL_S + 120.0


def cookies_to_httpx(cookies: list[dict]) -> httpx.Cookies:
    """Convert Playwright's cookie shape into an httpx jar."""
    jar = httpx.Cookies()
    for c in cookies:
        jar.set(c["name"], c["value"], domain=c.get("domain", ""), path=c.get("path", "/"))
    return jar


def _pid_alive(pid: object) -> bool:
    """Best-effort "is that process still running". Unknown counts as alive.

    POSIX only. On Windows signal 0 is CTRL_C_EVENT, so `os.kill(pid, 0)`
    would interrupt the process instead of probing it. There the lock falls
    back to going stale by age.
    """
    if os.name == "nt" or not isinstance(pid, int) or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class SessionStore:
    """Singleton-ish session holder. One instance per MCP server process."""

    # Override in tests to avoid real 30s waits.
    keepalive_interval_seconds: float = KEEPALIVE_INTERVAL_SECONDS

    def __init__(
        self,
        data_dir: Path,
        username: str,
        password: str,
        passcode_destination: str | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.username = username
        self.password = password
        # "phone" / "email": send the passcode there without asking. See config.py.
        self.passcode_destination = passcode_destination
        self._session: KaiserSession | None = None
        self._lock = asyncio.Lock()
        self._keepalive_task: asyncio.Task[None] | None = None
        # A sign-in waiting on the member, with its browser still open.
        self._login: LoginFlow | None = None
        self._login_expiry_task: asyncio.Task[None] | None = None

    async def get_session(self) -> KaiserSession:
        """Return a live session, authenticating if needed.

        Raises `LoginPending` when Kaiser wants something only the member can
        give (a one-time passcode, or a screen we don't recognize). The
        browser stays open. Call again after the member has acted.
        """
        async with self._lock:
            if self._session is None:
                self._session = await self._authenticate()
                self._ensure_keepalive_running()
            return self._session

    async def invalidate(self) -> None:
        """Call when a request returns 401 or hits the Ping login redirect."""
        async with self._lock:
            self._session = None
            self._stop_keepalive()
            self._remove_persisted_session()

    def _remove_persisted_session(self) -> None:
        try:
            self._session_file().unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("Could not delete persisted session: %s", exc)

    async def _authenticate(self) -> KaiserSession:
        """Try the persisted session first, fall back to interactive login.

        Silent refresh used to open a headless Playwright probe, but Ping
        invalidates the session on a headed→headless fingerprint change
        (see auth.md section 9). Persisting cookies to disk and probing via
        httpx avoids that entirely: httpx has no PingOne-visible fingerprint,
        and cookies captured by a headed browser work fine when replayed.
        """
        if self._login is not None:
            flow = self._login
            if flow.expired or flow.closed:
                logger.info("Pending login expired or its window was closed, starting over")
                await self._drop_login(flow)
            else:
                return await self._conclude_login(flow, await flow.refresh())

        session = self._load_persisted_session()
        if session is not None and await self._probe_session_alive(session):
            logger.info("Persisted session is alive, reusing")
            return session

        if session is not None:
            logger.info("Persisted session is dead, launching login")
        else:
            logger.info("No persisted session, launching login")

        self._acquire_login_lock()
        flow = self._new_login_flow()
        try:
            state = await flow.start()
            state = await self._auto_send_passcode(flow, state)
        except BaseException:
            await self._drop_login(flow)
            raise
        return await self._conclude_login(flow, state)

    # --- login relay -------------------------------------------------------

    def _new_login_flow(self) -> LoginFlow:
        """Seam for tests. Returns an unstarted flow."""
        return LoginFlow(self.data_dir, self.username, self.password)

    async def _auto_send_passcode(self, flow: LoginFlow, state: str) -> str:
        """Send the passcode to the member's configured destination, if any.

        Runs once, right after a login starts. If it can't (no such
        destination on the page, or the click fails) the flow stays on the
        choice screen and the member picks by hand.
        """
        if state != STATE_PASSCODE_CHOICE or not self.passcode_destination:
            return state
        try:
            new_state = await flow.send_passcode(self.passcode_destination)
        except Exception as exc:
            logger.warning("Automatic passcode send failed (%s)", type(exc).__name__)
            return flow.state
        audit_log_event(
            self.data_dir,
            tool="login_send_passcode",
            phase="result",
            fields={"channel": self.passcode_destination, "automatic": True, "status": new_state},
        )
        return new_state

    async def _conclude_login(self, flow: LoginFlow, state: str) -> KaiserSession:
        """Finish a flow that reached MyChart, or park it and raise `LoginPending`."""
        if state == STATE_LOGGED_IN:
            try:
                session = await flow.harvest()
            finally:
                await self._drop_login(flow)
            try:
                session.save_to(self._session_file())
            except OSError as exc:
                logger.warning("Could not persist session to disk: %s", exc)
            return session

        self._login = flow
        if self._login_expiry_task is None or self._login_expiry_task.done():
            self._login_expiry_task = asyncio.create_task(
                self._expire_login(flow), name="openkp-login-expiry"
            )
        raise LoginPending(state, list(flow.destinations))

    async def _drop_login(self, flow: LoginFlow) -> None:
        """Close a flow's browser and release everything tied to it."""
        if self._login is flow:
            self._login = None
        task = self._login_expiry_task
        self._login_expiry_task = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
        try:
            await flow.close()
        finally:
            self._release_login_lock()

    async def _expire_login(self, flow: LoginFlow) -> None:
        """Close an abandoned login so its browser doesn't hold the profile forever."""
        await asyncio.sleep(flow.seconds_left)
        async with self._lock:
            if self._login is flow:
                logger.info("Pending login timed out, closing its browser")
                await self._drop_login(flow)

    def login_payload(self) -> dict[str, Any]:
        """Where sign-in stands, shaped for an MCP caller. No account details
        beyond the destinations Kaiser has already masked."""
        if self._session is not None:
            return {"status": STATE_LOGGED_IN}
        flow = self._login
        if flow is None:
            return {
                "status": "idle",
                "next": "No sign-in is in progress. Call session_check to start one.",
            }
        payload: dict[str, Any] = {
            "status": flow.state,
            "next": NEXT_STEP.get(flow.state, ""),
            "seconds_left": int(flow.seconds_left),
        }
        if flow.state == STATE_PASSCODE_CHOICE:
            payload["destinations"] = list(flow.destinations)
        sent_channel = getattr(flow, "sent_channel", None)
        if sent_channel:
            payload["sent_via"] = sent_channel
        return payload

    async def login_status(self) -> dict[str, Any]:
        """Re-read a pending login. Picks up one the member finished by hand."""
        async with self._lock:
            if self._session is None and self._login is not None:
                await self._advance_login()
            return self.login_payload()

    async def login_send_passcode(self, destination: str) -> dict[str, Any]:
        async with self._lock:
            flow = self._require_pending_login()
            state = await flow.send_passcode(destination)
            await self._advance_login(state)
            return self.login_payload()

    async def login_submit_passcode(self, code: str) -> dict[str, Any]:
        async with self._lock:
            flow = self._require_pending_login()
            state = await flow.submit_passcode(code)
            await self._advance_login(state)
            return self.login_payload()

    def _require_pending_login(self) -> LoginFlow:
        flow = self._login
        if flow is None or flow.expired or flow.closed:
            raise LoginStepError("No sign-in is waiting. Call session_check to start one.")
        return flow

    async def _advance_login(self, state: str | None = None) -> None:
        """Adopt the session if the pending flow has reached MyChart. Lock held."""
        flow = self._login
        if flow is None:
            return
        if flow.expired or flow.closed:
            await self._drop_login(flow)
            return
        if state is None:
            state = await flow.refresh()
        try:
            self._session = await self._conclude_login(flow, state)
        except LoginPending:
            return
        self._ensure_keepalive_running()

    def _login_lock_file(self) -> Path:
        return self.data_dir / LOGIN_LOCK_FILENAME

    def _acquire_login_lock(self) -> None:
        """Claim the browser profile across OpenKP processes.

        Several MCP clients can each run their own OpenKP against the same
        data directory, and Chromium allows one process per profile. The lock
        is a small file: whoever creates it owns the login. A lock is stale
        when it is too old, or when its owner is gone (the MCP client was
        restarted mid-login, which is routine).
        """
        path = self._login_lock_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                try:
                    held = json.loads(path.read_text())
                    age = time.time() - float(held["at"])
                    ours = held.get("pid") == os.getpid() or not _pid_alive(held.get("pid"))
                except (OSError, ValueError, KeyError, TypeError):
                    age, ours = LOGIN_LOCK_STALE_SECONDS + 1, False
                if not ours and age <= LOGIN_LOCK_STALE_SECONDS:
                    raise LoginBusy() from None
                path.unlink(missing_ok=True)
                continue
            with os.fdopen(fd, "w") as fh:
                json.dump({"pid": os.getpid(), "at": time.time()}, fh)
            return
        raise LoginBusy()

    def _release_login_lock(self) -> None:
        path = self._login_lock_file()
        try:
            if json.loads(path.read_text()).get("pid") == os.getpid():
                path.unlink(missing_ok=True)
        except (OSError, ValueError, AttributeError):
            pass

    def _session_file(self) -> Path:
        return self.data_dir / "session.json"

    def _load_persisted_session(self) -> KaiserSession | None:
        return KaiserSession.load_from(self._session_file())

    async def _probe_session_alive(self, session: KaiserSession) -> bool:
        """Pulse keepalive.asp with the given session's cookies."""
        try:
            return await self._pulse_keepalive(session, 0)
        except Exception as exc:
            logger.warning("Probe for persisted session raised %s, treating as dead", exc)
            return False

    # --- keepalive ---------------------------------------------------------

    def _ensure_keepalive_running(self) -> None:
        """Start the keepalive task if it isn't already running."""
        if self._keepalive_task is not None and not self._keepalive_task.done():
            return
        self._keepalive_task = asyncio.create_task(
            self._keepalive_loop(), name="openkp-keepalive"
        )
        logger.info(
            "Keepalive loop started (interval %.0fs)", self.keepalive_interval_seconds
        )

    def _stop_keepalive(self) -> None:
        """Cancel the keepalive task if running. Safe to call from anywhere except the task itself."""
        task = self._keepalive_task
        self._keepalive_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _keepalive_loop(self) -> None:
        """Pulse keepalive.asp until cancelled or the pulse fails."""
        counter = 0
        while True:
            try:
                await asyncio.sleep(self.keepalive_interval_seconds)
            except asyncio.CancelledError:
                logger.info("Keepalive loop cancelled")
                raise

            counter += 1
            session_snapshot = self._session
            if session_snapshot is None:
                # Session was cleared between iterations; nothing to pulse.
                logger.debug("Keepalive tick #%d: no session, exiting loop", counter)
                return

            try:
                alive = await self._pulse_keepalive(session_snapshot, counter)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pulse must never kill the loop silently
                logger.warning("Keepalive pulse #%d raised %s, treating as dead", counter, exc)
                alive = False

            if not alive:
                # Clear session under the lock so the next get_session() re-auths.
                # Don't call invalidate() — that would cancel this task mid-run.
                async with self._lock:
                    self._session = None
                    # Null out so _ensure_keepalive_running restarts fresh next time.
                    self._keepalive_task = None
                    self._remove_persisted_session()
                return

    async def _pulse_keepalive(self, session: KaiserSession, counter: int) -> bool:
        """Hit /mychartcn/keepalive.asp. Returns True on 200, False otherwise."""
        url = f"{KP_BASE}{KEEPALIVE_PATH}?cnt={counter}"
        headers = {
            "Accept": "*/*",
            "Referer": f"{KP_BASE}/mychartcn/Home?lang=en-US",
            "X-Requested-With": "XMLHttpRequest",
            "User-Agent": session.user_agent,
        }
        async with httpx.AsyncClient(
            cookies=cookies_to_httpx(session.cookies),
            headers=headers,
            follow_redirects=False,
            timeout=15.0,
        ) as client:
            response = await client.get(url)

        if response.status_code == 200:
            logger.debug("Keepalive #%d ok", counter)
            return True

        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location", "")
            if PING_REDIRECT_HOST in location:
                logger.info("Keepalive #%d bounced to Ping — session expired", counter)
                return False

        logger.info(
            "Keepalive #%d got unexpected status %d — treating as dead",
            counter,
            response.status_code,
        )
        return False
