"""Playwright-driven cookie capture for O'Reilly Learning.

Launches a real (headed) browser so the user can authenticate however they
like - direct username/password, or any SSO/SAML/2FA flow. Once the session
is established, ``context.cookies()`` is read to harvest *all* cookies for the
O'Reilly domains, including the ``HttpOnly`` session cookies
(``groot_sessionid``, ``sessionid``, ``csrftoken``) that ``document.cookie``
in the browser console can never see.

The captured cookies are written to ``cookie.json`` as a flat
``{ "name": "value" }`` object - the exact shape the safaribooks downloader
consumes from stdin.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
from pathlib import Path

# The reader app lives on this host; cookies(url) returns exactly the set the
# browser would send to it - parent .oreilly.com cookies plus learning.* ones,
# correctly scoped and without unrelated third-party analytics cookies.
LEARNING_URL = "https://learning.oreilly.com/"
LOGIN_URL = "https://www.oreilly.com/member/login/"

# Cookie that proves an authenticated session exists. orm-jwt is the bearer
# token issued on login; groot_sessionid is the learning.* session cookie the
# metadata API requires. We wait for both before declaring success.
REQUIRED_COOKIES = ("orm-jwt", "groot_sessionid")


def _flatten(cookies: list[dict]) -> dict[str, str]:
    """Collapse Playwright cookie records to a flat name->value mapping.

    On a name collision (same cookie on .oreilly.com and learning.oreilly.com),
    prefer the more specific learning.oreilly.com value, which is what the
    reader actually sends.
    """
    chosen: dict[str, dict] = {}
    for c in cookies:
        name = c["name"]
        prev = chosen.get(name)
        if prev is None:
            chosen[name] = c
            continue
        # Prefer the host-specific cookie over the parent-domain one.
        prev_host = "learning" in prev.get("domain", "")
        cur_host = "learning" in c.get("domain", "")
        if cur_host and not prev_host:
            chosen[name] = c
    return {name: c["value"] for name, c in chosen.items()}


def capture(
    output: Path,
    *,
    profile_dir: Path | None = None,
    timeout_s: int = 600,
    headless: bool = False,
    start_url: str = LOGIN_URL,
    quiet: bool = False,
) -> dict[str, str]:
    """Open a browser, wait for login, and write cookie.json.

    When ``quiet`` is set, the human-facing prompts and progress are suppressed
    (used by the silent headless refresh path).

    Returns the captured flat cookie mapping.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - environment guard
        raise SystemExit(
            "Playwright is not installed. Run:\n"
            "    pip install -e .\n"
            "    playwright install chromium"
        ) from exc

    if not quiet:
        print("[*] Launching browser. Log in to O'Reilly in the window that opens.")
        print("    Any method works: username/password, SSO, your company portal, 2FA.")
        print(f"[*] Waiting up to {timeout_s}s for an authenticated session...\n")

    with sync_playwright() as p:
        if profile_dir is not None:
            # Persistent context: remembers the login between runs.
            profile_dir.mkdir(parents=True, exist_ok=True)
            context = p.chromium.launch_persistent_context(
                str(profile_dir), headless=headless
            )
            browser = None
            page = context.pages[0] if context.pages else context.new_page()
        else:
            browser = p.chromium.launch(headless=headless)
            context = browser.new_context()
            page = context.new_page()

        try:
            page.goto(start_url, wait_until="domcontentloaded")
        except Exception:
            # The URL can redirect through several hosts; ignore nav races.
            pass

        deadline = time.monotonic() + timeout_s
        flat: dict[str, str] = {}
        while time.monotonic() < deadline:
            cookies = context.cookies(LEARNING_URL)
            flat = _flatten(cookies)
            have = [c for c in REQUIRED_COOKIES if c in flat]
            if len(have) == len(REQUIRED_COOKIES):
                # Small settle so any late session cookies land too.
                time.sleep(1.5)
                flat = _flatten(context.cookies(LEARNING_URL))
                break
            if not quiet:
                sys.stdout.write(
                    f"\r    detected: {', '.join(have) or '(none yet)'}    "
                )
                sys.stdout.flush()
            time.sleep(2)
        else:
            missing = [c for c in REQUIRED_COOKIES if c not in flat]
            if not quiet:
                print()
            raise SystemExit(
                f"[!] Timed out waiting for login. Missing cookies: {missing}"
            )

        if not quiet:
            print("\n[+] Authenticated session detected.")
        if context is not None:
            context.close()
        if browser is not None:
            browser.close()

    output.parent.mkdir(parents=True, exist_ok=True)
    # Atomic replace so a concurrent reader (the container) never sees a
    # half-written file.
    tmp = output.with_name(output.name + ".tmp")
    tmp.write_text(json.dumps(flat, indent=2))
    os.replace(tmp, output)

    if not quiet:
        present = [c for c in REQUIRED_COOKIES if c in flat]
        print(
            f"[+] Wrote {output} ({len(flat)} cookies; key auth: {', '.join(present)})"
        )
    return flat


def jwt_exp(token: str) -> int | None:
    """Return the ``exp`` (unix seconds) from a JWT, or None if unreadable."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        exp = data.get("exp")
        return int(exp) if exp is not None else None
    except Exception:
        return None


def cookie_is_fresh(cookie_path: Path, skew_s: int = 90) -> bool:
    """True if cookie.json holds an orm-jwt valid for at least ``skew_s`` more seconds."""
    if not cookie_path.is_file():
        return False
    try:
        data = json.loads(cookie_path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    token = data.get("orm-jwt")
    if not token:
        return False
    exp = jwt_exp(token)
    if exp is None:
        return False
    return exp - time.time() > skew_s


def ensure_fresh_cookies(
    cookie_path: Path,
    *,
    profile_dir: Path,
    skew_s: int = 120,
    interactive: bool = True,
) -> bool:
    """Guarantee cookie.json has a non-expired orm-jwt, refreshing if needed.

    Strategy:
      1. If the existing cookie is still fresh, do nothing.
      2. Otherwise try a silent, headless refresh using the persistent browser
         profile - the saved session re-mints a fresh orm-jwt with no UI.
      3. If that fails (the saved session itself expired) and ``interactive``
         is allowed, fall back to a headed manual login.

    Returns True if cookie.json ends up fresh.
    """
    if cookie_is_fresh(cookie_path, skew_s):
        return True

    # Step 2: silent refresh from the saved session.
    if profile_dir.exists():
        print("[*] Cookies stale; refreshing silently from saved session...")
        try:
            capture(
                cookie_path,
                profile_dir=profile_dir,
                timeout_s=45,
                headless=True,
                start_url=LEARNING_URL,
                quiet=True,
            )
        except SystemExit:
            pass
        if cookie_is_fresh(cookie_path, skew_s):
            print("[+] Cookies refreshed silently.")
            return True
        print("[!] Silent refresh failed (saved session likely expired).")

    # Step 3: interactive manual login.
    if interactive:
        print("[*] Falling back to interactive login...")
        capture(
            cookie_path,
            profile_dir=profile_dir,
            timeout_s=600,
            headless=False,
            start_url=LOGIN_URL,
        )
        return cookie_is_fresh(cookie_path, skew_s)

    return False
