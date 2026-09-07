import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from playwright.sync_api import BrowserContext, Page, sync_playwright

FIREFOX_PROFILES_DIR = Path.home() / ".mozilla" / "firefox"


class CookieExtractionError(Exception):
    pass


def resolve_firefox_profile() -> Path:
    """Locate the Firefox profile to read Personio cookies from.

    Honors PERSONIO_FIREFOX_PROFILE; otherwise auto-detects a single
    `<id>.default` / `<id>.default-release` directory under ~/.mozilla/firefox.
    """
    override = os.environ.get("PERSONIO_FIREFOX_PROFILE")
    if override:
        return Path(override)
    candidates = sorted(
        set(FIREFOX_PROFILES_DIR.glob("*.default"))
        | set(FIREFOX_PROFILES_DIR.glob("*.default-release"))
    )
    if len(candidates) != 1:
        names = ", ".join(p.name for p in candidates) or "none found"
        raise CookieExtractionError(
            f"Expected exactly one Firefox profile in {FIREFOX_PROFILES_DIR}, "
            f"found: {names}. Set PERSONIO_FIREFOX_PROFILE to choose one."
        )
    return candidates[0]


def _copy_cookies_db(profile_path: Path) -> Path:
    cookies_src = profile_path / "cookies.sqlite"
    if not cookies_src.exists():
        raise CookieExtractionError("cookies.sqlite not found in Firefox profile")

    temp_db = Path(tempfile.mktemp(suffix=".sqlite"))
    shutil.copy2(cookies_src, temp_db)
    return temp_db


def _samesite_to_playwright(samesite: int) -> str:
    if samesite == 1:
        return "Strict"
    elif samesite == 2:
        return "Lax"
    return "None"


def _convert_firefox_cookie_to_chrome(row: tuple) -> dict[str, Any]:
    name, value, host, path, expiry, is_secure, is_http_only, samesite = row

    domain = host
    if domain.startswith("."):
        domain = domain[1:]

    return {
        "name": name,
        "value": value,
        "domain": domain,
        "path": path,
        "expires": expiry / 1000 if expiry else -1,
        "httpOnly": bool(is_http_only),
        "secure": bool(is_secure),
        "sameSite": _samesite_to_playwright(samesite),
    }


def export_firefox_cookies(
    profile_path: Path, domains: list[str]
) -> list[dict[str, Any]]:
    temp_db = _copy_cookies_db(profile_path)

    try:
        conn = sqlite3.connect(temp_db)
        cursor = conn.cursor()

        placeholders = " OR ".join(["host LIKE ?" for _ in domains])
        query = f"SELECT name, value, host, path, expiry, isSecure, isHttpOnly, sameSite FROM moz_cookies WHERE {placeholders}"

        args = [f"%{d}" for d in domains]
        cursor.execute(query, args)

        cookies = [_convert_firefox_cookie_to_chrome(row) for row in cursor.fetchall()]

        conn.close()
        return cookies

    finally:
        if temp_db.exists():
            temp_db.unlink()


def get_personio_tenant(profile_path: Path) -> str:
    """Extract Personio tenant subdomain from Firefox cookies."""
    temp_db = _copy_cookies_db(profile_path)

    try:
        conn = sqlite3.connect(temp_db)
        cursor = conn.cursor()

        cursor.execute(
            "SELECT host FROM moz_cookies WHERE host LIKE '%app.personio.com' LIMIT 1"
        )
        row = cursor.fetchone()
        conn.close()

        if not row:
            raise CookieExtractionError(
                "No Personio session cookie found. Please log in to Personio in Firefox first."
            )

        host = row[0]
        if host.startswith("."):
            host = host[1:]

        if ".app.personio.com" in host:
            tenant = host.replace(".app.personio.com", "")
            return tenant

        raise CookieExtractionError(f"Could not parse tenant from cookie host: {host}")

    finally:
        if temp_db.exists():
            temp_db.unlink()


class BrowserManager:
    def __init__(self, headless: bool = True):
        self.headless = headless
        self._playwright = None
        self._context: BrowserContext | None = None

    def __enter__(self) -> "BrowserManager":
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(headless=self.headless)

        self._context = self._browser.new_context()

        domains = [".app.personio.com", "personio.com", "login.personio.com"]
        try:
            cookies = export_firefox_cookies(resolve_firefox_profile(), domains)
            if not cookies:
                raise CookieExtractionError(
                    "No Personio cookies found. Please log in to Personio in Firefox first."
                )
            self._context.add_cookies(cookies)
        except Exception:
            self._browser.close()
            self._playwright.stop()
            raise

        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._context:
            self._context.close()
        if self._browser:
            self._browser.close()
        if self._playwright:
            self._playwright.stop()

    def new_page(self) -> Page:
        if not self._context:
            raise RuntimeError("Browser context not initialized")
        return self._context.new_page()

    def close(self) -> None:
        if self._context:
            self._context.close()
            self._context = None
        if self._browser:
            self._browser.close()
            self._browser = None
        if self._playwright:
            self._playwright.stop()
            self._playwright = None
