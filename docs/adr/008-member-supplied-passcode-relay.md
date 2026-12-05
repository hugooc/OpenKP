# ADR-008: Relay a member-supplied passcode instead of requiring the member at the keyboard

**Date:** 2026-12-01
**Status:** Active. Amends ADR-005.
**Authors:** Hugo Campos

## Context

ADR-005 set two rules for login. A visible browser handles anything past the password, and OpenKP "never sees any MFA factor at all." Both assumed the member is sitting at the computer that runs OpenKP.

Two things changed.

1. **Kaiser now asks for a one-time passcode at sign-in.** After the password, Ping shows a "Get passcode" screen offering a masked email address and a masked phone number, then a screen to type the code. The code is valid for 15 minutes.
2. **Members reach OpenKP from somewhere else.** A Claude session running on the member's computer can be driven from their phone. The member is not looking at that computer's screen.

Put together, the ADR-005 design fails silently. The browser opens on a screen nobody is watching, the tool call hangs for five minutes, and it times out without saying why.

## Decision

Keep the browser open across tool calls, and let the member finish the passcode step through three tools.

- `session_check` (and any tool that needs a session) returns within about 45 seconds. If Kaiser wants a passcode, the caller is told so, along with the masked destinations Kaiser shows.
- `login_send_passcode(destination)` picks where the code goes and presses "Send passcode."
- `login_submit_passcode(code)` types a code the member supplies and finishes signing in.
- `login_status` reports where things stand and picks up a login the member finished by hand.

The visible browser window stays. A member at the computer can still do all of it by hand, and an unrecognized screen falls back to exactly that.

**The line we hold:** OpenKP enters a code the member gives it. OpenKP never obtains one. No reading the member's email, no reading their text messages, no TOTP seeds, no push approval. The member receives the code on their own device and decides to pass it along, every time.

## Alternatives considered

**Fetch the code automatically**, by OpenKP or by the Claude session through an email connector, so the member never sees it. Technically easy, and briefly built and live-tested on 2026-12-01. Rejected, and removed the same night, for two reasons. It puts the password and the passcode within reach of one automated context, so the second factor stops protecting against compromise of that machine or session. And Kaiser added this step on purpose: having software defeat it on the member's behalf is a different thing from a patient using their own login, and may run against Kaiser's terms of use. The member reading the code and choosing to pass it along keeps a person in the loop at the exact point Kaiser asked for one.

**Expose OpenKP over HTTP so the phone can reach a login page directly.** Rejected under ADR-003. It puts a public endpoint in front of a live Kaiser session.

**Fail fast and stop there.** Tell the remote member a passcode is needed and that they have to go home to enter it. Honest, and it is the fallback for screens we don't recognize. On its own it leaves OpenKP unusable away from the computer.

**Lean on device trust so the passcode is rarely asked for.** Worth having, and the persistent browser profile already helps. It is not a design we control. Kaiser decides when to challenge.

## Consequences

**We give up:**

- The claim that OpenKP never sees an MFA factor. It now sees a one-time code for the few seconds it takes to type it.
- A code-free transcript. The member types the code into their conversation, so it passes through the MCP client and the model. It is single-use and spent immediately. Members who don't accept that can finish at the computer instead.
- The under-a-hundred-lines login function. Login is now a small state machine with a browser that outlives a single call.

**We commit to:**

- Never logging, storing, or echoing the code. The audit log records that a passcode was requested (channel only: "email" or "phone") and that one was submitted (outcome only). Saved page captures are scrubbed of any code typed.
- Never putting the masked destinations in error messages. They are returned only where the member needs them to choose.
- Tool descriptions that tell the model the code must come from the member, and must not be guessed or fetched.
- One login at a time per data directory. Several MCP clients can each run their own OpenKP process, and Chromium allows one process per profile. A lock file (`login.lock`) arbitrates. It goes stale by age everywhere, and also as soon as its owner process is gone on macOS and Linux. Windows relies on age alone, since a pid-liveness probe is unsafe there.
- Closing an abandoned login after 20 minutes so it doesn't hold the profile.

**Verification:**

Both screens are now known from real page captures, and the relay was live-verified end to end on 2026-12-01 (send to phone and to email, submit, signed in). One surprise from the captures: Kaiser overlays the passcode input, so a normal click times out. OpenKP focuses the field, types, and dispatches the Continue button's click instead. Details in `docs/research/endpoints/auth.md` section 12.

Still unseen: the page Kaiser shows for a wrong or expired code. A login that lands on an unrecognized screen saves its HTML to `login-captures/` in the data directory (scrubbed, never in the repo) and falls back to `manual_required`. The unit tests deliberately do not mock Kaiser's markup. See the 2026-07-29 `send_message` postmortem for why.

## Status

Active. Revisit if:

- Kaiser moves to a factor that can't be relayed as text (push approval, WebAuthn). The relay then reports `manual_required` and the member has to be at the computer.
- An MCP client offers a way for a server to ask the member for input directly, outside the model's view. That would remove the transcript exposure and should replace the `code` parameter.
