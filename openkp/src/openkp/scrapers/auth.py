"""Kaiser Permanente login via Playwright.

kp.org sits behind PingFederate OAuth2 / OIDC. See
`docs/research/endpoints/auth.md` for the full redirect map derived from the
kp-login-2.har capture. Key moves:

    1. GET https://healthy.kaiserpermanente.org/sign-on
    2. Redirects through /secure/inner-door to
       https://identityauth.kaiserpermanente.org/as/authorization.oauth2
       with client_id=KPORGOauthClientPAWebSessionV1
    3. User (or us) submits pf.username + pf.pass to the Ping form
    4. Optional MFA challenge (SMS, email, push, WebAuthn). User completes
       by hand in the visible browser window.
    5. Ping issues an auth code, redirects back to /pa/oidc/cb.
    6. Epic MyChart session handoff lands on /mychartcn/Home?lang=en-US.

Because the flow includes device fingerprinting, adaptive risk scoring, and
optional WebAuthn, we drive a real Chromium via Playwright rather than raw
HTTP.

Strategy (see ADR-005, amended by ADR-008):
- Launch Chromium headed with a persistent user data dir. OpenKP autofills
  username + password from keyring.
- If Kaiser lets the login through, harvest cookies and close the browser.
- If Kaiser asks for a one-time passcode, the browser stays open and the
  caller gets a `LoginPending`. The member finishes either in the visible
  window or through the passcode relay tools, which type a code the member
  supplies. See `LoginFlow`.

OpenKP never obtains an MFA factor on its own. No TOTP seeds, no SMS scraping,
no email scraping, no push automation. The relay only enters a code the
member received on their own device and passed in. It is never logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

logger = logging.getLogger(__name__)

KP_SIGN_ON_URL = "https://healthy.kaiserpermanente.org/sign-on"

PING_HOST = "identityauth.kaiserpermanente.org"
KP_HOST = "healthy.kaiserpermanente.org"

# How long `LoginFlow.start()` waits for the page to become something we
# recognize (logged in, or a passcode screen) before handing back to the
# caller as "manual_required". Short on purpose: a remote caller must get an
# answer, not a hang.
LOGIN_SETTLE_TIMEOUT_S = 45.0
# How long a pending login keeps its browser open. Kaiser's passcode is valid
# for 15 minutes, so this leaves room to request one and type it.
LOGIN_FLOW_TTL_S = 20 * 60.0
# After a passcode is submitted, how long to wait for MyChart to load.
PASSCODE_CONFIRM_TIMEOUT_S = 60.0
_POLL_INTERVAL_S = 0.5
# Always False in real use (see `LoginFlow.start`). A seam for local smoke runs.
_HEADLESS = False

# Login states. These strings are returned to MCP callers, keep them stable.
STATE_LOGGED_IN = "logged_in"
STATE_PASSCODE_CHOICE = "passcode_choice"  # "Get passcode": pick email or phone
STATE_PASSCODE_ENTRY = "passcode_entry"  # type the code
STATE_MANUAL = "manual_required"  # a screen we don't recognize
_KIND_CREDENTIALS = "credentials"
_KIND_UNKNOWN = "unknown"

NEXT_STEP = {
    STATE_PASSCODE_CHOICE: (
        "Kaiser wants a one-time passcode before it will sign in. Ask the member "
        "where to send it, then call login_send_passcode. They can also finish "
        "in the browser window on the computer running OpenKP."
    ),
    STATE_PASSCODE_ENTRY: (
        "Kaiser sent a one-time passcode. Ask the member for it, then call "
        "login_submit_passcode. They can also type it in the browser window on "
        "the computer running OpenKP."
    ),
    STATE_MANUAL: (
        "Kaiser is showing a sign-in screen OpenKP does not recognize. It has to "
        "be finished in the browser window on the computer running OpenKP. A copy "
        "of the page was saved under login-captures in the OpenKP data directory."
    ),
}

# "Send passcode" but not "Resend passcode".
_SEND_PASSCODE_RE = re.compile(r"^\s*send\s+passcode", re.IGNORECASE)
# Code-entry screen, from a real capture (2026-12-01): one `input#passcode`
# (name="otp", maxlength 6) and a "Continue" button that calls the page's
# `checkOtp()`. The button exists twice, once per breakpoint, so only the
# visible one counts. Return in the input submits too. The broader patterns
# stay as a net for markup changes.
_CONFIRM_RE = re.compile(r"^\s*(verify|submit|continue|confirm|sign\s*in|next)\b", re.IGNORECASE)
_CODE_INPUT_SELECTOR = (
    'input[autocomplete="one-time-code"], input[type="tel"], input[type="text"], '
    'input[type="number"], input[type="password"], input:not([type])'
)
_OTC_INPUT_SELECTOR = 'input[autocomplete="one-time-code"]'
_PASSCODE_RE = re.compile(r"[A-Za-z0-9]{4,12}")
_CAPTURE_DIRNAME = "login-captures"
_CAPTURE_KEEP = 12

_READ_DESTINATIONS_JS = """
() => Array.from(document.querySelectorAll('input[type="radio"], [role="radio"]')).map((el) => {
  const label = el.labels && el.labels[0] ? el.labels[0].innerText
    : (el.getAttribute('aria-label') || (el.parentElement ? el.parentElement.innerText : ''));
  return (label || '').trim();
}).filter(Boolean)
"""


class LoginPending(Exception):
    """Sign-in is waiting on the member. The browser is still open.

    The message is safe to show to an MCP caller: it carries instructions and
    no account details. Passcode destinations (already masked by Kaiser) ride
    on the `destinations` attribute, not in the message.
    """

    def __init__(self, state: str, destinations: list[str] | None = None) -> None:
        self.state = state
        self.destinations = destinations or []
        super().__init__(f"Sign-in needs the member ({state}). {NEXT_STEP.get(state, '')}".strip())


class LoginBusy(Exception):
    """Another OpenKP process on this machine is in the middle of a sign-in."""

    def __init__(self) -> None:
        super().__init__(
            "Another OpenKP process on this computer is mid sign-in and holds the "
            "browser profile. Finish it there, or wait for it to time out "
            "(about 20 minutes) and try again."
        )


class LoginStepError(Exception):
    """A relay step was called at the wrong time or with a bad argument."""


@dataclass
class KaiserSession:
    """A successfully authenticated session. Pass to the HTTP client."""

    cookies: list[dict]  # Playwright cookie shape: name, value, domain, path, ...
    user_agent: str

    def save_to(self, path: Path) -> None:
        """Write cookies + user_agent to `path` as JSON, chmod 0600.

        File contents are equivalent in sensitivity to the cookies in the
        Playwright profile at `~/.openkp/chromium-profile/`, which are also
        stored unencrypted on disk — so this does not widen the blast radius.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write atomically: temp file + rename.
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(asdict(self)))
        os.chmod(tmp, 0o600)
        tmp.replace(path)

    @classmethod
    def load_from(cls, path: Path) -> KaiserSession | None:
        """Return the persisted session, or None if missing / corrupt."""
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text())
            return cls(cookies=data["cookies"], user_agent=data["user_agent"])
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            logger.warning("Persisted session at %s is unreadable (%s), ignoring", path, exc)
            return None


def match_destination(choice: str, destinations: list[str]) -> str:
    """Resolve what the caller asked for to one of Kaiser's masked labels.

    Accepts the label itself, a 1-based position, or a channel word
    ("email", "phone", "text", "sms"). Raises `LoginStepError` when the
    choice is missing or ambiguous.
    """
    wanted = (choice or "").strip()
    if not destinations:
        raise LoginStepError("Kaiser did not list any place to send a passcode.")
    if wanted in destinations:
        return wanted
    if wanted.isdigit() and 1 <= int(wanted) <= len(destinations):
        return destinations[int(wanted) - 1]
    word = wanted.lower()
    if word in {"email", "e-mail", "mail"}:
        matches = [d for d in destinations if "@" in d]
    elif word in {"phone", "text", "sms", "mobile", "cell"}:
        matches = [d for d in destinations if "@" not in d]
    else:
        matches = []
    if len(matches) == 1:
        return matches[0]
    raise LoginStepError(
        "Pick one of the listed destinations by its label, its position "
        '(1, 2, ...), or "email" / "phone".'
    )


def destination_channel(label: str) -> str:
    """"email" or "phone", for the audit log. Never the label itself."""
    return "email" if "@" in label else "phone"


def clean_passcode(code: str) -> str:
    """Strip spaces and dashes, then check the code looks like a passcode."""
    cleaned = re.sub(r"[\s-]", "", code or "")
    if not _PASSCODE_RE.fullmatch(cleaned):
        raise LoginStepError("That does not look like a passcode. Expected 4 to 12 letters or digits.")
    return cleaned


class LoginFlow:
    """One sign-in attempt, with the browser held open between steps.

    `start()` drives the page as far as it can without the member and returns
    a state. If that state is not `logged_in`, the caller keeps this object
    and comes back with `send_passcode()` / `submit_passcode()`, or with
    `refresh()` after the member finished by hand in the visible window.

    Always `close()` it. It owns a Chromium process and the profile lock.
    """

    def __init__(self, data_dir: Path, username: str, password: str) -> None:
        self.data_dir = data_dir
        self.username = username
        self.password = password
        self.state: str = STATE_MANUAL
        self.destinations: list[str] = []
        self._pw: Any = None
        self._context: Any = None
        self._page: Any = None
        self._started = time.monotonic()
        self._credentials_submitted = False
        self._passcode_sent = False
        self.sent_channel: str | None = None  # "email" / "phone" once a code is sent
        self._captured: set[str] = set()
        self._scrub: list[str] = []

    # --- lifecycle ---------------------------------------------------------

    @property
    def seconds_left(self) -> float:
        return max(0.0, LOGIN_FLOW_TTL_S - (time.monotonic() - self._started))

    @property
    def expired(self) -> bool:
        return self.seconds_left <= 0

    @property
    def closed(self) -> bool:
        """True when the member (or anything else) closed the browser window."""
        return self._page is None or self._page.is_closed()

    async def start(self) -> str:
        profile_dir = _profile_dir(self.data_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)

        self._pw = await async_playwright().start()
        # Headed on purpose. Ping kills the session on a headed→headless
        # fingerprint change (auth.md section 9), and the member may want to
        # finish by hand.
        self._context = await self._pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=_HEADLESS,
            viewport={"width": 1280, "height": 900},
        )
        pages = self._context.pages
        self._page = pages[0] if pages else await self._context.new_page()

        logger.info("Navigating to %s", KP_SIGN_ON_URL)
        await self._page.goto(KP_SIGN_ON_URL, wait_until="load")
        return await self._settle(LOGIN_SETTLE_TIMEOUT_S)

    async def refresh(self) -> str:
        """Re-read the page once. Picks up a login the member finished by hand."""
        return await self._settle(0)

    async def harvest(self) -> KaiserSession:
        # Playwright returns list[Cookie] (TypedDict); convert to plain
        # list[dict] so the rest of OpenKP doesn't take a Playwright type
        # dependency.
        cookies: list[dict] = [dict(c) for c in await self._context.cookies()]
        user_agent = await self._page.evaluate("() => navigator.userAgent")
        _log_cookie_names(cookies)
        return KaiserSession(cookies=cookies, user_agent=user_agent)

    async def close(self) -> None:
        context, pw = self._context, self._pw
        self._context = self._pw = self._page = None
        for closer in (getattr(context, "close", None), getattr(pw, "stop", None)):
            if closer is None:
                continue
            try:
                await closer()
            except Exception as exc:  # already gone is fine
                logger.debug("Login browser cleanup: %s", type(exc).__name__)

    # --- relay steps -------------------------------------------------------

    async def send_passcode(self, choice: str) -> str:
        """Pick a destination on the "Get passcode" screen and send the code."""
        if self.state != STATE_PASSCODE_CHOICE:
            raise LoginStepError("Kaiser is not asking where to send a passcode right now.")
        label = match_destination(choice, self.destinations)
        index = self.destinations.index(label)
        page = self._page
        try:
            await page.get_by_text(label, exact=True).first.click(timeout=5_000)
        except PlaywrightError:
            # Styled radios sometimes hide the label text from hit-testing.
            radios = page.locator('input[type="radio"], [role="radio"]')
            await radios.nth(index).check(force=True, timeout=5_000)
        await self._send_button().click(timeout=10_000)
        self._passcode_sent = True
        self.sent_channel = destination_channel(label)
        logger.info("Passcode requested via %s", destination_channel(label))
        try:
            await self._send_button().wait_for(state="hidden", timeout=20_000)
        except PlaywrightError:
            pass
        return await self._settle(15.0)

    async def submit_passcode(self, code: str) -> str:
        """Type a member-supplied passcode and wait for MyChart."""
        if self.state != STATE_PASSCODE_ENTRY:
            raise LoginStepError("Kaiser is not asking for a passcode right now.")
        code = clean_passcode(code)
        self._scrub.append(code)
        page = self._page
        field = self._code_input()
        try:
            # focus() and dispatch_event(), never click(). Kaiser's page lays
            # another element over the input, and a hit-tested click on it
            # timed out in the first live run (2026-12-01).
            await field.focus(timeout=5_000)
            await field.evaluate("el => { el.value = ''; }")
            # Typed, not filled: the page validates on keystrokes, and split
            # one-box-per-digit inputs advance on them.
            await page.keyboard.type(code, delay=40)
            confirm = page.get_by_role("button", name=_CONFIRM_RE).locator("visible=true").first
            if await _visible(confirm):
                await confirm.dispatch_event("click")
            else:
                await page.keyboard.press("Enter")
        except PlaywrightError as exc:
            self._captured.discard(STATE_PASSCODE_ENTRY)
            await self._capture(STATE_PASSCODE_ENTRY)
            raise LoginStepError(
                f"OpenKP could not type into Kaiser's passcode screen ({type(exc).__name__}). "
                "The passcode can still be typed in the browser window on the computer "
                "running OpenKP. A copy of the page was saved under login-captures."
            ) from None
        try:
            await page.wait_for_url(_is_logged_in_url, timeout=PASSCODE_CONFIRM_TIMEOUT_S * 1000)
        except PlaywrightError:
            logger.info("Passcode submitted but MyChart did not load")
            self._captured.discard(STATE_PASSCODE_ENTRY)  # save what it looks like now
        return await self._settle(0)

    # --- page reading ------------------------------------------------------

    def _send_button(self) -> Any:
        page = self._page
        return (
            page.get_by_role("button", name=_SEND_PASSCODE_RE)
            .or_(page.get_by_role("link", name=_SEND_PASSCODE_RE))
            .first
        )

    def _code_input(self) -> Any:
        return self._page.locator(_CODE_INPUT_SELECTOR).locator("visible=true").first

    async def _classify(self) -> str:
        page = self._page
        if page is None or page.is_closed():
            return _KIND_UNKNOWN
        if _is_logged_in_url(page.url):
            return STATE_LOGGED_IN
        if await _visible(page.locator('input[name="pf.username"]').first):
            return _KIND_CREDENTIALS
        if await _visible(self._send_button()):
            return STATE_PASSCODE_CHOICE
        if self._passcode_sent and await _visible(self._code_input()):
            return STATE_PASSCODE_ENTRY
        if await _visible(page.locator(_OTC_INPUT_SELECTOR).first):
            return STATE_PASSCODE_ENTRY
        return _KIND_UNKNOWN

    async def _settle(self, timeout_s: float) -> str:
        """Poll until the page is something we recognize, or time runs out."""
        deadline = time.monotonic() + timeout_s
        while True:
            kind = await self._classify()
            if kind == _KIND_CREDENTIALS and not self._credentials_submitted:
                await self._submit_credentials()
            elif kind in (STATE_LOGGED_IN, STATE_PASSCODE_CHOICE, STATE_PASSCODE_ENTRY):
                break
            if time.monotonic() >= deadline:
                kind = STATE_MANUAL
                break
            await asyncio.sleep(_POLL_INTERVAL_S)

        self.state = kind
        if kind == STATE_PASSCODE_CHOICE:
            self.destinations = await self._read_destinations()
        if kind != STATE_LOGGED_IN:
            await self._capture(kind)
        else:
            logger.info("Login complete")
        return kind

    async def _submit_credentials(self) -> None:
        page = self._page
        logger.info("On Ping login form, autofilling credentials")
        self._credentials_submitted = True
        await page.fill('input[name="pf.username"]', self.username)
        await page.fill('input[name="pf.pass"]', self.password)
        # Submit by pressing Enter in the password field. This fires
        # whatever onsubmit handlers Ping attached, which matters
        # because those feed the risk-scoring fingerprint.
        await page.press('input[name="pf.pass"]', "Enter")

    async def _read_destinations(self) -> list[str]:
        try:
            raw = await self._page.evaluate(_READ_DESTINATIONS_JS)
        except PlaywrightError:
            return []
        seen: list[str] = []
        for item in raw or []:
            text = " ".join(str(item).split())
            if text and text not in seen:
                seen.append(text)
        return seen

    async def _capture(self, state: str) -> None:
        """Save the page's HTML once per state, for building against real markup.

        These are pre-login pages. They hold the masked destinations Kaiser
        shows and no chart data. Any passcode typed in this flow is scrubbed.
        Files stay in the data directory, mode 0600, newest dozen kept.
        """
        if state in self._captured or self._page is None or self._page.is_closed():
            return
        self._captured.add(state)
        try:
            html = await self._page.content()
            for secret in (*self._scrub, self.password):
                if secret:
                    html = html.replace(secret, "[scrubbed]")
            folder = self.data_dir / _CAPTURE_DIRNAME
            folder.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            path = folder / f"{stamp}-{state}.html"
            path.write_text(html, encoding="utf-8")
            os.chmod(path, 0o600)
            for old in sorted(folder.glob("*.html"))[:-_CAPTURE_KEEP]:
                old.unlink(missing_ok=True)
            logger.info("Saved login screen capture (%s)", state)
        except Exception as exc:  # a capture must never break a login
            logger.debug("Login capture failed: %s", type(exc).__name__)


async def _visible(locator: Any) -> bool:
    """`is_visible()` that treats mid-navigation errors as "not visible"."""
    try:
        return bool(await locator.is_visible())
    except PlaywrightError:
        return False


def _profile_dir(data_dir: Path) -> Path:
    return data_dir / "chromium-profile"


def _is_logged_in_url(url: str) -> bool:
    """True when the URL is the logged-in MyChart home page.

    Excludes the intermediate `/mychartcn/Authentication/Login` hop in the
    Epic session-handoff chain (step 7 in auth.md).
    """
    return (
        KP_HOST in url
        and "/mychartcn/Home" in url
        and "/Authentication/Login" not in url
    )


def _log_cookie_names(cookies: list[dict]) -> None:
    """Log the names (never values) of the cookies Playwright captured.

    auth.md section 10 flags cookie-name enumeration as an open question the
    first real login should close. Names only, never values.
    """
    names = sorted({c["name"] for c in cookies})
    logger.info("Session cookies captured (%d): %s", len(names), ", ".join(names))
