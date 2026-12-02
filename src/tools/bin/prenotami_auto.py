#!/usr/bin/env python3
"""prenotami-auto - log in to Prenot@Mi and fill a booking form.

It logs in with your credentials, opens a booking service page (by default the
"Prenotazione appuntamenti passaporto" service, https://prenotami.esteri.it/Services/Booking/5770),
fills the form fields you configured, attaches any required files, then stops so you
can review (and solve a CAPTCHA/OTP) before the final, irreversible submit.

Because the real booking form only appears after you log in, its field ``id``/``name``
attributes are not known ahead of time. Run once with ``--inspect`` to dump every
control on the page; use that output to build the ``[fields]`` mapping in the config
file, then run again to fill it.

Config file (default ``~/.config/prenotami-auto/config.toml``; override with ``-c``):

    email = "you@example.com"
    password = "secret"                       # chmod 600 the file if you store this
    booking-url = "https://prenotami.esteri.it/Services/Booking/5770"
    headless = false
    # browser profile dir to keep the session between runs (skips re-login / CAPTCHA)
    user-data-dir = "~/.config/prenotami-auto/browser"
    # files attached to the page's file inputs, in order
    uploads = ["~/Documents/Nicola/Carta_identita_Canepa_Nicola-20230124.pdf"]

    # Playwright selector -> value. A <select> is matched by option value or label,
    # a checkbox/radio takes a boolean, everything else is typed in.
    [fields]
    "#Nome" = "Nicola"
    "#Cognome" = "Canepa"
    "#ddlTipoDocumento" = "Passaporto"
    "#privacy" = true

CLI options override the config file, which overrides the built-in defaults.
Dependencies (extra ``prenotami``): playwright, python-dotenv. After installing,
run ``playwright install chromium`` once to download the browser.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tomllib
from pathlib import Path
from typing import Any, Optional

import typer

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:  # optional dependency
    load_dotenv = None  # type: ignore[assignment]

try:
    from playwright.sync_api import sync_playwright
    from playwright.sync_api import Error as PwError
    from playwright.sync_api import TimeoutError as PwTimeout
except ModuleNotFoundError:  # optional dependency
    sync_playwright = None  # type: ignore[assignment]
    PwError = Exception  # type: ignore[assignment,misc]
    PwTimeout = Exception  # type: ignore[assignment,misc]

APP_NAME = "prenotami-auto"
DEFAULT_BOOKING_URL = "https://prenotami.esteri.it/Services/Booking/5770"
HOME_URL = "https://prenotami.esteri.it/"
DEFAULT_CONFIG = Path("~/.config") / APP_NAME / "config.toml"

# Candidate selectors, tried in order, for the parts of the login form (it has changed
# over time and differs between the direct form and the IAM redirect).
EMAIL_SELECTORS = (
    "input#login-email",
    "input[name='Email']",
    "input[name='Username']",
    "input[name='callback_1']",
    "input[type='email']",
)
PASSWORD_SELECTORS = (
    "input#login-password",
    "input[name='Password']",
    "input[name='callback_2']",
    "input[type='password']",
)
SUBMIT_LOGIN_SELECTORS = (
    "button[type='submit']",
    "input[type='submit']",
    "button:has-text('Accedi')",
    "button:has-text('Login')",
    "button:has-text('Avanti')",
)
SUBMIT_FORM_SELECTORS = (
    "#btnSubmit",
    "button[type='submit']",
    "input[type='submit']",
    "button:has-text('Invia')",
    "button:has-text('Conferma')",
    "button:has-text('Prenota')",
)

# JavaScript run in the page to list every form control for --inspect.
_DUMP_JS = """
() => Array.from(document.querySelectorAll('form input, form select, form textarea')).map(e => {
    const id = e.id || '';
    let label = '';
    if (id) { const l = document.querySelector('label[for="' + id + '"]'); if (l) label = l.innerText.trim(); }
    if (!label) label = (e.getAttribute('placeholder') || '').trim();
    const tag = e.tagName.toLowerCase();
    const opts = tag === 'select'
        ? Array.from(e.options).map(o => ({value: o.value, text: o.text.trim()}))
        : null;
    return {tag, type: (e.type || '').toLowerCase(), id, name: e.name || '',
            required: !!e.required, label, options: opts};
});
"""

log = logging.getLogger(APP_NAME)
app = typer.Typer(add_completion=False, help=__doc__)

_TRUE_WORDS = {"1", "true", "yes", "y", "on", "si", "sì"}


def load_config(path: Path) -> dict[str, Any]:
    """Read the TOML config file, returning {} when it does not exist."""
    path = path.expanduser()
    if not path.is_file():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _as_bool(value: Any) -> bool:
    """Interpret a config value as a checkbox state."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUE_WORDS


def _first_visible(page: Any, selectors: tuple[str, ...]) -> Optional[Any]:
    """Return a locator for the first of `selectors` that exists and is visible."""
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if locator.count() and locator.is_visible():
                return locator
        except PwError:
            continue
    return None


def _needs_login(page: Any) -> bool:
    """True when the current page is a login page rather than the booking form."""
    url = page.url.lower()
    if "login" in url or "/account/" in url or "iam.esteri.it" in url:
        return True
    return _first_visible(page, PASSWORD_SELECTORS) is not None


def login(page: Any, email: str, password: str) -> None:
    """Fill and submit whichever login form is on the current page."""
    email_field = _first_visible(page, EMAIL_SELECTORS)
    password_field = _first_visible(page, PASSWORD_SELECTORS)
    if not email_field or not password_field:
        raise RuntimeError("could not find the login form (email/password fields)")
    email_field.fill(email)
    password_field.fill(password)
    submit = _first_visible(page, SUBMIT_LOGIN_SELECTORS)
    if not submit:
        raise RuntimeError("could not find the login submit button")
    submit.click()
    try:
        page.wait_for_load_state("networkidle")
    except PwTimeout:
        pass


def dump_form(page: Any) -> list[dict[str, Any]]:
    """Return a description of every control in the page's form(s)."""
    controls: list[dict[str, Any]] = page.evaluate(_DUMP_JS)
    return controls


def _suggest_selector(control: dict[str, Any]) -> str:
    if control.get("id"):
        return f"#{control['id']}"
    if control.get("name"):
        return f"[name=\"{control['name']}\"]"
    return f"{control['tag']}[type=\"{control['type']}\"]"


def print_form_report(controls: list[dict[str, Any]]) -> None:
    """Print the form controls as JSON plus a ready-to-edit [fields] block."""
    print(json.dumps(controls, indent=2, ensure_ascii=False))
    print("\n# Starter [fields] block for the config file (edit the values, delete what you do not need):\n")
    print("[fields]")
    for control in controls:
        if control["type"] in {"hidden", "submit", "button"}:
            continue
        selector = _suggest_selector(control)
        hint = control.get("label") or control.get("name") or control["type"]
        if control["type"] in {"checkbox", "radio"}:
            print(f'"{selector}" = false    # {hint}')
        elif control["tag"] == "select":
            opts = ", ".join(o["value"] for o in (control.get("options") or []) if o["value"])
            print(f'"{selector}" = ""    # {hint}: {opts}')
        elif control["type"] == "file":
            print(f'# "{selector}" is a file input - use the `uploads` list instead  ({hint})')
        else:
            print(f'"{selector}" = ""    # {hint}')


def set_field(page: Any, selector: str, value: Any, timeout_ms: int) -> None:
    """Set one control, choosing fill / select / check by the element type."""
    locator = page.locator(selector).first
    locator.wait_for(state="attached", timeout=timeout_ms)
    info = locator.evaluate("e => ({tag: e.tagName.toLowerCase(), type: (e.type || '').toLowerCase()})")
    tag, elem_type = info["tag"], info["type"]
    if tag == "select":
        try:
            locator.select_option(str(value))
        except PwError:
            locator.select_option(label=str(value))
    elif elem_type in {"checkbox", "radio"}:
        locator.set_checked(_as_bool(value))
    elif elem_type == "file":
        locator.set_input_files(str(Path(str(value)).expanduser()))
    else:
        locator.fill(str(value))
    log.info("set %s", selector)


def fill_form(page: Any, fields: dict[str, Any], uploads: list[Path], timeout_ms: int) -> None:
    """Fill every configured field and attach every upload file."""
    for selector, value in fields.items():
        set_field(page, selector, value, timeout_ms)
    if uploads:
        file_inputs = page.locator("input[type='file']")
        count = file_inputs.count()
        if count == 0:
            raise RuntimeError("uploads configured but the form has no file input")
        if len(uploads) > count:
            raise RuntimeError(f"{len(uploads)} uploads configured but only {count} file input(s) on the form")
        paths = [str(p.expanduser()) for p in uploads]
        if count == 1 and len(paths) > 1:
            file_inputs.first.set_input_files(paths)
        else:
            for index, path in enumerate(paths):
                file_inputs.nth(index).set_input_files(path)
        log.info("attached %d file(s)", len(paths))


def _resolve(cli_value: Any, cfg: dict[str, Any], *keys: str, default: Any = None) -> Any:
    """CLI value if given, else the first present config key, else the default."""
    if cli_value is not None:
        return cli_value
    for key in keys:
        if key in cfg and cfg[key] is not None:
            return cfg[key]
    return default


@app.command()
def run(
    config: Path = typer.Option(DEFAULT_CONFIG, "-c", "--config", dir_okay=False, help="TOML config file."),
    email: Optional[str] = typer.Option(None, envvar="PRENOTAMI_EMAIL", help="Login email."),
    password: Optional[str] = typer.Option(None, envvar="PRENOTAMI_PASSWORD", help="Login password."),
    booking_url: Optional[str] = typer.Option(None, "--booking-url", help="Service URL to book."),
    upload: Optional[list[Path]] = typer.Option(None, "--upload", help="File to attach (repeatable)."),
    user_data_dir: Optional[Path] = typer.Option(None, "--user-data-dir", help="Persistent browser profile dir."),
    headless: Optional[bool] = typer.Option(None, "--headless/--headful", help="Run without a visible window."),
    inspect: bool = typer.Option(False, "--inspect", help="Dump the form controls and exit (no filling)."),
    submit: bool = typer.Option(False, "--submit", help="Click submit automatically (default: stop for review)."),
    timeout: int = typer.Option(300, "--timeout", help="Per-action timeout in seconds."),
) -> None:
    """Log in, open the booking page, and fill (or inspect) the form."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if sync_playwright is None:
        raise typer.BadParameter(
            "playwright is not installed; install the 'prenotami' extra and run 'playwright install chromium'"
        )
    if load_dotenv is not None:
        load_dotenv()

    cfg = load_config(config)
    email = _resolve(email, cfg, "email") or os.getenv("PRENOTAMI_EMAIL")
    password = _resolve(password, cfg, "password") or os.getenv("PRENOTAMI_PASSWORD")
    booking_url = _resolve(booking_url, cfg, "booking-url", "booking_url", default=DEFAULT_BOOKING_URL)
    headless = bool(_resolve(headless, cfg, "headless", default=False))
    udd = _resolve(user_data_dir, cfg, "user-data-dir", "user_data_dir")
    uploads = list(upload) if upload else [Path(p) for p in cfg.get("uploads", [])]
    fields: dict[str, Any] = dict(cfg.get("fields", {}))

    if not email or not password:
        raise typer.BadParameter("email and password are required (via --email/--password, env, or the config file)")

    timeout_ms = timeout * 1000
    _automate(
        email=email,
        password=password,
        booking_url=str(booking_url),
        uploads=uploads,
        fields=fields,
        headless=headless,
        user_data_dir=Path(udd).expanduser() if udd else None,
        inspect=inspect,
        submit=submit,
        timeout_ms=timeout_ms,
    )


def _automate(
    *,
    email: str,
    password: str,
    booking_url: str,
    uploads: list[Path],
    fields: dict[str, Any],
    headless: bool,
    user_data_dir: Optional[Path],
    inspect: bool,
    submit: bool,
    timeout_ms: int,
) -> None:
    with sync_playwright() as pw:
        browser = None
        if user_data_dir:
            user_data_dir.mkdir(parents=True, exist_ok=True)
            context = pw.chromium.launch_persistent_context(
                str(user_data_dir), headless=headless, accept_downloads=True
            )
            page = context.pages[0] if context.pages else context.new_page()
        else:
            browser = pw.chromium.launch(headless=headless)
            context = browser.new_context(accept_downloads=True)
            page = context.new_page()
        page.set_default_timeout(timeout_ms)
        page.set_default_navigation_timeout(timeout_ms)

        try:
            log.info("[1/4] Opening %s", booking_url)
            page.goto(booking_url)
            if _needs_login(page):
                log.info("[2/4] Logging in as %s", email)
                page.goto(HOME_URL)
                if _needs_login(page):
                    login(page, email, password)
                page.goto(booking_url)
                if _needs_login(page):
                    raise RuntimeError("still on a login page after signing in (wrong credentials or a CAPTCHA?)")
            else:
                log.info("[2/4] Already logged in")

            page.wait_for_selector("form")

            if inspect:
                log.info("[3/4] Dumping the form controls")
                print_form_report(dump_form(page))
                if sys.stdin.isatty():
                    input("\nInspection done. Press ENTER to close the browser...")
                return

            log.info("[3/4] Filling %d field(s) and %d upload(s)", len(fields), len(uploads))
            fill_form(page, fields, uploads, timeout_ms)

            log.info("[4/4] Form filled")
            if submit:
                button = _first_visible(page, SUBMIT_FORM_SELECTORS)
                if not button:
                    raise RuntimeError("could not find a submit button")
                if sys.stdin.isatty():
                    input("About to SUBMIT the booking. Press ENTER to confirm, Ctrl-C to abort...")
                button.click()
                page.wait_for_load_state("networkidle")
                log.info("[✓] Submitted")
            elif sys.stdin.isatty():
                input(
                    "Review the data on screen (solve any CAPTCHA/OTP). Press ENTER to close "
                    "without submitting. Re-run with --submit to send it."
                )
            else:
                log.info("Not submitting (no TTY and --submit not given).")
        finally:
            context.close()
            if browser is not None:
                browser.close()


main = app


if __name__ == "__main__":
    app()
