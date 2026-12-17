#!/usr/bin/env python3
"""Generate a structured Minutes of Meeting from the latest Teams call.

No Microsoft Graph, no Azure AD app registration, no admin consent.

  Phase 1  msteams-transcripts (uvx) drives a signed-in Edge/Chrome profile.
  Phase 2  Microsoft 365 Copilot Chat is automated with Playwright + Edge.
  Phase 3  The answer is cleaned and saved as MoM_<date>_<title>.md.

Run ``python teams_mom.py --help`` for commands, or ``... check`` first.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

FROZEN = getattr(sys, "frozen", False)
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", "")) if FROZEN else Path(__file__).resolve().parent

START_MARK = "<<<MOM_START>>>"
END_MARK = "<<<MOM_END>>>"

DEFAULT_COPILOT_URL = "https://m365.cloud.microsoft/chat"
FALLBACK_COPILOT_URL = "https://copilot.cloud.microsoft"

CORE_PROMPT = (
    "Summarise this meeting transcript into structured minutes including decisions, "
    "action items (with owner), risks, and open questions. Keep it professional and "
    "email-ready."
)

COMPOSER_SELECTORS = [
    'textarea[placeholder*="Ask" i]',
    'textarea[placeholder*="Message" i]',
    'textarea[aria-label*="Message" i]',
    'textarea[aria-label*="Ask" i]',
    'div[contenteditable="true"][role="textbox"]',
    'div[contenteditable="true"]',
    "textarea",
]

SEND_SELECTORS = [
    'button[aria-label*="Send" i]',
    'button[title*="Send" i]',
    'button[data-testid*="send" i]',
    '[role="button"][aria-label*="Send" i]',
]

ANSWER_JS = """() => {
  const selectors = [
    '[data-testid*="message" i]',
    '[class*="message-content" i]',
    '[class*="bot-message" i]',
    '.cib-message',
    '[aria-label*="response" i]'
  ];
  for (const selector of selectors) {
    const nodes = Array.from(document.querySelectorAll(selector))
      .filter(e => e.offsetParent !== null && e.innerText && e.innerText.trim().length > 120);
    if (nodes.length) return nodes[nodes.length - 1].innerText.trim();
  }
  return '';
}"""


# --------------------------------------------------------------------------- #
# Errors                                                                       #
# --------------------------------------------------------------------------- #
class MomError(Exception):
    """Base error with an actionable hint and a stable process exit code."""

    exit_code = 1
    hint = ""

    def __str__(self) -> str:
        base = super().__str__()
        return f"{base}\n  -> {self.hint}" if self.hint else base


class PrerequisiteError(MomError):
    exit_code = 2
    hint = "Install uv (https://docs.astral.sh/uv/) and make sure Edge or Chrome is installed."


class BrowserSessionError(MomError):
    exit_code = 3
    hint = "Run 'uvx msteams-transcripts browser' and sign in to Teams in that window."


class TranscriptNotFound(MomError):
    exit_code = 4
    hint = "Widen --from/--to, or pass a recap URL with --url. Transcripts appear in Recap only after transcription finishes."


class CopilotSessionError(MomError):
    exit_code = 5
    hint = "Run 'uv run python teams_mom.py login' once, then retry."


class CopilotTimeout(MomError):
    exit_code = 6
    hint = "Increase --timeout. If Copilot is idle, check the app in a browser; use --headed --debug for diagnostics."


class MomExtractionError(MomError):
    exit_code = 7
    hint = "Use --debug to dump the page text and report the DOM shape; selectors can change after Copilot updates."


def log(msg: str) -> None:
    print(f"[teams-mom] {msg}", file=sys.stderr, flush=True)


def warn(msg: str) -> None:
    print(f"[teams-mom] WARNING: {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# Configuration                                                                #
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    outdir: Path = Path("mom")
    date_from: str = ""
    date_to: str = "today"
    title: str = ""
    exclude: str = ""
    url: str = ""
    transcript: Path | None = None
    source: str = "auto"
    account: str = "auto"
    backend: str = "copilot"
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"
    api_key: str = ""
    copilot_url: str = DEFAULT_COPILOT_URL
    profile: Path | None = None
    channel: str = "msedge"
    headless: bool = True
    timeout: int = 300
    language: str = ""
    overwrite: bool = False
    max_chars: int = 0
    cache_hours: int = 48
    debug: bool = False
    verbose: bool = False

    @property
    def transcript_dir(self) -> Path:
        return self.outdir / "_transcripts"

    @property
    def profile_dir(self) -> Path:
        if self.profile:
            return self.profile.expanduser()
        if os.name == "nt":  # Windows
            base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        elif sys.platform == "darwin":
            base = Path.home() / "Library" / "Application Support"
        else:
            base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        return base / "teams-mom-bot" / "edge-profile"


@dataclass
class TranscriptData:
    text: str
    subject: str
    meeting_date: str
    meta: dict[str, Any]
    source: str


# --------------------------------------------------------------------------- #
# Small utilities                                                              #
# --------------------------------------------------------------------------- #
def parse_date_arg(value: str) -> str:
    """Accept today / yesterday / an ISO date, always return ISO."""
    value = value.strip().lower()
    today = date.today()
    if value == "today":
        return today.isoformat()
    if value == "yesterday":
        return (today - timedelta(days=1)).isoformat()
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise PrerequisiteError(f"Invalid date '{value}'. Use YYYY-MM-DD, today or yesterday.") from exc


def sanitize_filename(value: str, limit: int = 70) -> str:
    """Windows-safe file name fragment (also fine on macOS/Linux)."""
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", value or "Meeting")
    value = re.sub(r"\s+", " ", value).strip(" .")
    value = value.replace("\n", " ").replace("\r", " ")
    return (value[:limit] or "Meeting").rstrip(" .")


def parse_iso(value: str) -> datetime:
    """Parse an ISO timestamp from msteams-transcripts, tolerating a trailing Z."""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return datetime.min.replace(tzinfo=timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def cdp_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def tt_base() -> list[str]:
    """Preferred invocation of msteams-transcripts, in the documented order."""
    if shutil.which("uv"):
        if not shutil.which("uvx"):
            raise PrerequisiteError("uv was found but uvx was not. Reinstall uv from https://docs.astral.sh/uv/.")
        return ["uvx", "msteams-transcripts"]
    for command in ("msteams-transcripts", "teams-transcripts"):
        if shutil.which(command):
            return [command]
    raise PrerequisiteError(
        "Neither uv nor msteams-transcripts is on PATH. Install uv, or run 'uv tool install msteams-transcripts'."
    )


def run_tt(args: list[str], timeout: int = 900, allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    cmd = tt_base() + args
    log("running: " + " ".join(cmd))
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TranscriptNotFound(f"msteams-transcripts timed out after {timeout}s while running {' '.join(args)}.") from exc
    except OSError as exc:
        raise PrerequisiteError(f"Could not start {' '.join(cmd)}: {exc}") from exc
    if result.returncode not in allowed:
        detail = (result.stderr or result.stdout or "").strip()[-1200:]
        raise TranscriptNotFound(
            f"msteams-transcripts exited with status {result.returncode} on {' '.join(args)}.\n{detail}"
        )
    if result.returncode != 0:
        warn(f"msteams-transcripts reported partial results (status {result.returncode}); using what it returned.")
    if VERBOSE:
        log(f"stdout: {(result.stdout or '')[:600]!r}")
        log(f"stderr: {(result.stderr or '')[:600]!r}")
    return result


# --------------------------------------------------------------------------- #
# Phase 1a: msteams-transcripts                                                #
# --------------------------------------------------------------------------- #
def ensure_teams_browser() -> None:
    port = int(os.environ.get("TT_CDP_PORT", "9222"))
    if cdp_alive(port):
        log(f"Teams browser already listening on CDP port {port}.")
        return
    log("Starting the dedicated Teams browser (first run may need a manual sign-in)...")
    try:
        run_tt(["browser"], timeout=240)
    except TranscriptNotFound as exc:
        raise BrowserSessionError(f"Could not start the Teams browser.\n{exc}") from exc
    for _ in range(60):
        if cdp_alive(port):
            log("Teams browser is ready. You can minimise its window.")
            return
        time.sleep(1)
    raise BrowserSessionError(f"The browser never exposed CDP port {port}.")


def list_transcripts(cfg: Config) -> list[dict[str, Any]]:
    args = [
        "list",
        "--from", parse_date_arg(cfg.date_from),
        "--to", parse_date_arg(cfg.date_to),
        "--json",
    ]
    if cfg.title:
        args += ["--title", cfg.title]
    if cfg.exclude:
        args += ["--exclude", cfg.exclude]
    result = run_tt(args, allowed=(0, 3))
    try:
        rows = json.loads(result.stdout.strip())
    except json.JSONDecodeError as exc:
        raise TranscriptNotFound(
            "Could not parse 'list --json' output. Is msteams-transcripts up to date?\n"
            + result.stdout[:500]
        ) from exc
    if not isinstance(rows, list):
        raise TranscriptNotFound("Unexpected JSON from 'list --json' (expected an array).")
    log(f"{len(rows)} transcript(s) found in the requested range.")
    return sorted(rows, key=lambda r: parse_iso(str(r.get("start", ""))), reverse=True)


def find_downloaded_txt(directory: Path, stderr: str) -> Path:
    """The downloader logs 'saved <name>.txt' to stderr; fall back to newest file."""
    match = re.search(r"saved\s+(.+?\.txt)\b", stderr or "")
    if match:
        candidate = Path(match.group(1).strip())
        if not candidate.is_absolute():
            candidate = directory / candidate
        if candidate.is_file():
            return candidate
    files = sorted(directory.glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        raise TranscriptNotFound(f"msteams-transcripts reported success but no .txt appeared in {directory}.")
    return files[0]


def download_transcript(cfg: Config, row: dict[str, Any]) -> TranscriptData:
    cfg.transcript_dir.mkdir(parents=True, exist_ok=True)
    # Row numbers change between runs; recapUrl is a stable reference.
    ref = row.get("recapUrl") or row.get("threadId") or str(row.get("n", ""))
    if not ref:
        raise TranscriptNotFound("The selected transcript row has no recapUrl, threadId or row number.")
    result = run_tt(
        ["get", str(ref), "--details", "-f", "txt", "-o", str(cfg.transcript_dir)],
        allowed=(0, 3),
    )
    txt = find_downloaded_txt(cfg.transcript_dir, result.stderr)
    meta: dict[str, Any] = {}
    meta_path = txt.with_name(txt.stem + ".meta.json")
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            warn(f"Could not read metadata sidecar {meta_path.name}; continuing without it.")
    body = txt.read_text(encoding="utf-8", errors="replace")
    header = parse_header(body)
    merged = {**header, **meta}
    subject = str(merged.get("subject") or row.get("subject") or "Teams meeting")
    meeting_date = str(merged.get("date") or parse_iso(str(row.get("start", ""))).date().isoformat())
    log(f"Downloaded transcript: {txt.name}")
    return TranscriptData(text=body, subject=subject, meeting_date=meeting_date[:10], meta=merged, source="msteams")


def parse_header(text: str) -> dict[str, Any]:
    """Best-effort parse of the '#'-prefixed header written by --details."""
    data: dict[str, Any] = {}
    lines = text.splitlines()
    if lines and lines[0].startswith("# "):
        data["subject"] = lines[0][2:].strip()
    for line in lines[:120]:
        if line.startswith("# Date:"):
            data["date"] = line.split(":", 1)[1].strip()[:10]
        elif line.startswith("# Organizer:"):
            data["organizer"] = line.split(":", 1)[1].strip()
        elif line.startswith("# Location:"):
            data["location"] = line.split(":", 1)[1].strip()
    return data


# --------------------------------------------------------------------------- #
# Phase 1b: offline Teams desktop cache fallback ("teamscache")                #
# --------------------------------------------------------------------------- #
def cache_roots() -> list[Path]:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Microsoft" / "Teams"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "Microsoft" / "Teams"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "Microsoft" / "Teams"
    return [p for p in (base / "Cache", base / "IndexedDB", base / "Local Storage", base / "Session Storage") if p.is_dir()]


SEGMENT_RE = re.compile(
    r"\[?(\d{1,2}:\d{2}:\d{2})\]?\s*([^\n:\[\]{]{2,60}):\s*[\r\n]?[ \t]*([^\n\[\]{]{6,700})"
)


def extract_segments(blob: str) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for ts, speaker, text in SEGMENT_RE.findall(blob):
        speaker = speaker.strip()
        text = re.sub(r"\s+", " ", text).strip()
        if text and speaker and not speaker.lower().startswith(("http", "file", "c:")):
            found.append((ts, speaker, text))
    return found


def read_offline_cache(cfg: Config) -> TranscriptData:
    """Best-effort, fully offline scan of recent Teams desktop cache files.

    There is no maintained PyPI package named 'teamscache'. This native reader
    looks for timestamped speaker segments in IndexedDB/LevelDB files that the
    desktop client has already synchronised. It sees only recent cached calls.
    """
    roots = cache_roots()
    if not roots:
        raise TranscriptNotFound("No Teams desktop cache directory found; the offline fallback is unavailable.")
    cutoff = time.time() - cfg.cache_hours * 3600
    best: list[tuple[str, str, str]] = []
    scanned = 0
    for root in roots:
        for path in root.rglob("*"):
            try:
                if not path.is_file() or path.stat().st_mtime < cutoff or path.stat().st_size > 60_000_000:
                    continue
                scanned += 1
                data = path.read_bytes()
            except OSError:
                continue
            for encoding in ("utf-8", "utf-16-le"):
                segments = extract_segments(data.decode(encoding, errors="ignore"))
                if len(segments) > len(best) and len({s[1] for s in segments}) >= 2:
                    best = segments
    if len(best) < 3:
        raise TranscriptNotFound(
            f"Offline cache fallback found no recent transcript segments in {scanned} cached files "
            f"(last {cfg.cache_hours}h). The signed-in browser route is required."
        )
    warn(
        "Using the OFFLINE cache fallback: only recently synchronised segments are available, "
        "and the transcript may be incomplete."
    )
    lines = ["# Teams meeting (offline cache)", f"# Date: {date.today().isoformat()}", ""]
    for ts, speaker, text in best:
        lines += [f"[{ts}] {speaker}:", f"    {text}", ""]
    return TranscriptData(
        text="\n".join(lines),
        subject="Teams meeting (offline cache)",
        meeting_date=date.today().isoformat(),
        meta={"source": "teamscache-offline", "segments": len(best)},
        source="teamscache",
    )


def download_from_url(cfg: Config, details: bool = True) -> TranscriptData:
    """Download one recap URL. Personal accounts must use details=False: the
    upstream tool hardcodes teams.cloud.microsoft tokens for calendar details,
    while transcript bytes need only SharePoint session cookies."""
    ensure_teams_browser()
    cfg.transcript_dir.mkdir(parents=True, exist_ok=True)
    args = ["get", cfg.url, "-f", "txt", "-o", str(cfg.transcript_dir)]
    if details:
        args.insert(2, "--details")
    result = run_tt(args, allowed=(0, 3))
    txt = find_downloaded_txt(cfg.transcript_dir, result.stderr)
    body = txt.read_text(encoding="utf-8", errors="replace")
    header = parse_header(body)
    meta: dict[str, Any] = {}
    meta_path = txt.with_name(txt.stem + ".meta.json")
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            warn(f"Could not read metadata sidecar {meta_path.name}; continuing without it.")
    merged = {**header, **meta}
    return TranscriptData(
        text=body,
        subject=str(merged.get("subject", "Teams meeting")),
        meeting_date=str(merged.get("date", date.today().isoformat()))[:10],
        meta=merged,
        source="msteams",
    )


def get_transcript(cfg: Config) -> TranscriptData:
    if cfg.transcript:
        path = cfg.transcript.expanduser().resolve()
        if not path.is_file():
            raise TranscriptNotFound(f"Transcript file not found: {path}")
        if path.suffix.lower() in (".docx", ".doc"):
            try:
                from transcript_formats import load_transcript

                normalised = load_transcript(path)
                body, subject, meeting_date = normalised.text, normalised.subject, normalised.meeting_date
            except ImportError:
                raise PrerequisiteError("python-docx is required to read .docx transcripts.")
        else:
            body = path.read_text(encoding="utf-8", errors="replace")
            header = parse_header(body)
            subject, meeting_date = header.get("subject", path.stem), header.get("date", date.today().isoformat())
        return TranscriptData(
            text=body,
            subject=subject,
            meeting_date=meeting_date[:10],
            meta={"source": "file", "subject": subject},
            source="file",
        )

    if cfg.account == "personal" and not (cfg.url or cfg.transcript):
        raise TranscriptNotFound(
            "Account personale: incolla il link Recap della riunione nel campo 'Recap URL' "
            "(il calendario teams.live.com non espone i token usati dal tool)."
        )
    if cfg.url:
        return download_from_url(cfg, details=(cfg.account != "personal"))

    if cfg.source == "teamscache":
        return read_offline_cache(cfg)

    try:
        ensure_teams_browser()
        rows = list_transcripts(cfg)
        if not rows:
            raise TranscriptNotFound(
                f"No transcript found between {parse_date_arg(cfg.date_from)} and {parse_date_arg(cfg.date_to)}."
            )
        return download_transcript(cfg, rows[0])
    except (TranscriptNotFound, BrowserSessionError) as exc:
        if cfg.source == "msteams":
            raise
        warn(f"msteams-transcripts route failed ({exc}); trying the offline cache fallback.")
        try:
            return read_offline_cache(cfg)
        except TranscriptNotFound as fallback_exc:
            raise TranscriptNotFound(f"{exc}\nOffline fallback: {fallback_exc}") from fallback_exc


# --------------------------------------------------------------------------- #
# Phase 2: Copilot Chat via Playwright                                         #
# --------------------------------------------------------------------------- #
def build_prompt(data: TranscriptData, language: str) -> str:
    lang = f"Write the minutes in {language}." if language else "Write the minutes in the language of the transcript."
    context = []
    if data.subject:
        context.append(f"Meeting title (from metadata): {data.subject}")
    if data.meeting_date:
        context.append(f"Meeting date (from metadata): {data.meeting_date}")
    if data.meta.get("organizer"):
        context.append(f"Organizer (from metadata): {data.meta['organizer']}")
    transcript = data.text
    return "\n".join(
        [
            "You are an executive assistant drafting formal meeting minutes.",
            CORE_PROMPT,
            lang,
            "Use only facts present in the transcript; if something is unknown, write 'Not stated in transcript'.",
            "",
            "Output protocol (important):",
            f"1. Start your reply with the literal line {START_MARK}",
            f"2. End your reply with the literal line {END_MARK}",
            "3. Between those markers output GitHub-flavoured Markdown only, with these sections:",
            "   # <meeting title>",
            "   **Date:** ... | **Participants:** ...",
            "   ## Executive summary",
            "   ## Decisions",
            "   ## Action items  (table with Action | Owner | Due date)",
            "   ## Risks and mitigations",
            "   ## Open questions",
            "   ## Key transcript references  (timestamp and speaker for each decision)",
            "4. Do not repeat the markers anywhere else and do not wrap the answer in a code fence.",
            "",
            "Metadata (verify against the transcript before using it):",
            *context,
            "",
            "TRANSCRIPT BEGIN",
            transcript,
            "TRANSCRIPT END",
        ]
    )


def extract_sentinel(text: str) -> str | None:
    """Return the text after the LAST opening marker (the answer, not the echoed prompt)."""
    positions = [m.end() for m in re.finditer(re.escape(START_MARK), text)]
    for pos in reversed(positions):
        end = text.find(END_MARK, pos)
        if end != -1:
            answer = text[pos:end].strip()
            if len(answer) >= 80:
                return answer
    return None


def clean_answer(answer: str) -> str:
    answer = re.sub(r"^```(?:markdown|md)?\s*\n", "", answer.strip())
    answer = re.sub(r"\n```\s*$", "", answer).strip()
    answer = answer.replace(START_MARK, "").replace(END_MARK, "").strip()
    answer = re.sub(r"\n{3,}", "\n\n", answer)
    return answer + "\n"


class CopilotClient:
    """Small wrapper around a persistent Edge/Chrome profile for Copilot Chat."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.pw: Any = None
        self.ctx: Any = None
        self.page: Any = None

    def __enter__(self) -> CopilotClient:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise PrerequisiteError("Playwright is missing. Run 'uv sync' in this repository.") from exc
        self.cfg.profile_dir.mkdir(parents=True, exist_ok=True)
        self.pw = sync_playwright().start()
        channels = [self.cfg.channel] if self.cfg.channel != "msedge" else ["msedge", "chrome"]
        errors: list[str] = []
        for channel in channels:
            try:
                self.ctx = self.pw.chromium.launch_persistent_context(
                    user_data_dir=str(self.cfg.profile_dir),
                    channel=channel,
                    headless=self.cfg.headless,
                    args=["--disable-blink-features=AutomationControlled"],
                    viewport={"width": 1440, "height": 1000},
                )
                log(f"Copilot browser started (channel={channel}, headless={self.cfg.headless}).")
                break
            except Exception as exc:  # Playwright raises several error types here
                errors.append(f"{channel}: {exc}")
        if self.ctx is None:
            detail = " | ".join(errors)
            if re.search(r"(is not found|executable doesn't exist|no such file)", detail, re.I):
                exc = PrerequisiteError(
                    "Edge or Chrome is not installed on this machine. Install Microsoft Edge or Google Chrome, then retry. "
                    + detail
                )
                exc.hint = "Install Microsoft Edge or Google Chrome, then retry."
                raise exc
            raise CopilotSessionError("Could not launch Edge/Chrome with Playwright. " + detail)
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.page.set_default_timeout(15_000)
        return self

    def __exit__(self, *_: Any) -> None:
        try:
            if self.ctx is not None:
                self.ctx.close()
        finally:
            if self.pw is not None:
                self.pw.stop()

    def _is_login_page(self) -> bool:
        url = (self.page.url or "").lower()
        if "login.microsoftonline.com" in url or "login.live.com" in url:
            return True
        try:
            preview = self.page.evaluate("document.body ? document.body.innerText.slice(0, 3000) : ''")
        except Exception:
            return False
        return bool(re.search(r"\b(sign in to your account|accedi al tuo account|enter your password)\b", preview, re.I))

    def _composer(self) -> Any:
        for selector in COMPOSER_SELECTORS:
            try:
                locator = self.page.locator(selector).last
                if locator.count() and locator.is_visible():
                    return locator
            except Exception:
                continue
        return None

    def open_chat(self, wait_seconds: int = 300, *, interactive: bool = False) -> Any:
        """Open Copilot Chat and wait for the composer.

        In interactive mode (the 'login' command) a sign-in page is expected:
        we wait for the human to finish signing in instead of failing.
        """
        url = self.cfg.copilot_url
        if url == DEFAULT_COPILOT_URL:
            try:
                self.page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            except Exception as exc:
                warn(f"{url} failed ({exc}); trying {FALLBACK_COPILOT_URL}.")
                url = FALLBACK_COPILOT_URL
                self.page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        else:
            self.page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        log(f"Opened Copilot Chat at {url}. Waiting for the composer...")
        deadline = time.monotonic() + wait_seconds
        signin_hint_shown = False
        while time.monotonic() < deadline:
            if self._is_login_page():
                if not interactive:
                    raise CopilotSessionError(
                        "Copilot Chat is showing a sign-in page; the saved session is missing or expired."
                    )
                if not signin_hint_shown:
                    print(
                        "\n[teams-mom] Sign-in page detected. Complete the Microsoft 365 sign-in in the "
                        "Edge window that just opened; this script will continue automatically "
                        f"(max wait {wait_seconds}s).\n",
                        file=sys.stderr,
                        flush=True,
                    )
                    signin_hint_shown = True
                self.page.wait_for_timeout(2000)
                continue
            composer = self._composer()
            if composer is not None:
                log("Copilot Chat is signed in and ready.")
                return composer
            try:
                body = self.page.evaluate("document.body ? document.body.innerText.slice(0, 3000) : ''")
            except Exception:
                body = ""
            if re.search(r"(copilot.*(not available|isn't available)|no access|licen[cs]e required)", body, re.I):
                exc = CopilotSessionError(
                    "Copilot Chat reports that it is unavailable for this account (check the M365 Copilot licence)."
                )
                if interactive:
                    exc.hint = "Check the M365 Copilot licence and Conditional Access, then retry 'login'."
                raise exc
            self.page.wait_for_timeout(1500)
        if interactive:
            exc = CopilotSessionError(f"Sign-in was not completed within {wait_seconds}s.")
            exc.hint = "Complete the sign-in in the Edge window; if it is blocked, check Conditional Access/device compliance with IT."
            raise exc
        raise CopilotSessionError("Timed out waiting for the Copilot Chat composer. Run the 'login' command once.")

    def login(self) -> None:
        """Headed, one-time interactive sign-in; cookies persist in the profile."""
        self.open_chat(wait_seconds=420, interactive=True)
        log("Signed in. Closing the window so the session is flushed to disk.")
        time.sleep(2)

    def ask(self, prompt: str) -> str:
        composer = self.open_chat()
        try:
            composer.fill(prompt, timeout=30_000)
        except Exception as exc:
            raise CopilotSessionError(f"Could not type the prompt into Copilot Chat: {exc}") from exc
        composer.press("Enter")
        self.page.wait_for_timeout(3000)
        still_typed = False
        try:
            value = composer.input_value()
            still_typed = END_MARK in value
        except Exception:
            try:
                still_typed = END_MARK in (composer.inner_text() or "")
            except Exception:
                pass
        if still_typed:
            sent = False
            for selector in SEND_SELECTORS:
                try:
                    button = self.page.locator(selector).last
                    if button.is_visible():
                        button.click()
                        sent = True
                        break
                except Exception:
                    continue
            if not sent:
                raise CopilotSessionError("The prompt was typed but Enter did not send it and no Send button was found.")
        return self._wait_for_answer(prompt)

    def _wait_for_answer(self, prompt: str) -> str:
        deadline = time.monotonic() + self.cfg.timeout
        stable_text = ""
        stable_count = 0
        last_body = ""
        while time.monotonic() < deadline:
            if self._is_login_page():
                raise CopilotSessionError("The Copilot session expired while waiting for the answer.")
            try:
                body = self.page.evaluate("document.body ? document.body.innerText : ''")
            except Exception:
                body = ""
            sentinel = extract_sentinel(body)
            if sentinel:
                log("Answer received (sentinel protocol).")
                return clean_answer(sentinel)
            candidate = ""
            try:
                candidate = self.page.evaluate(ANSWER_JS)
            except Exception:
                pass
            if candidate and prompt[:60] not in candidate and len(candidate) > 200:
                if candidate == stable_text:
                    stable_count += 1
                else:
                    stable_text, stable_count = candidate, 0
                if stable_count >= 3:
                    warn("Output markers were missing; used the last assistant message from the DOM instead.")
                    return clean_answer(candidate)
            if self.cfg.debug and body != last_body:
                Path(self.cfg.outdir).mkdir(parents=True, exist_ok=True)
                Path(self.cfg.outdir / "copilot-debug.txt").write_text(body, encoding="utf-8")
                last_body = body
            self.page.wait_for_timeout(2000)
        extra = ""
        if self.cfg.debug:
            Path(self.cfg.outdir).mkdir(parents=True, exist_ok=True)
            Path(self.cfg.outdir / "copilot-debug.txt").write_text(last_body, encoding="utf-8")
            extra = f" Page text dumped to {self.cfg.outdir / 'copilot-debug.txt'}."
        raise CopilotTimeout(f"No complete Copilot answer within {self.cfg.timeout}s.{extra}")


def generate_mom(cfg: Config, data: TranscriptData) -> str:
    if cfg.backend == "openai":
        from ai_openai import OpenAICompatClient

        key = cfg.api_key or os.environ.get("OPENAI_API_KEY", "")
        client = OpenAICompatClient(base_url=cfg.base_url, api_key=key, model=cfg.model, timeout=cfg.timeout)
        return client.generate_mom(data.text, data.subject, data.meeting_date, cfg.language)
    prompt = build_prompt(data, cfg.language)
    if cfg.max_chars and len(prompt) > cfg.max_chars:
        warn(f"Prompt is {len(prompt)} characters; consider --max-chars or a shorter range.")
    with CopilotClient(cfg) as client:
        return client.ask(prompt)


# --------------------------------------------------------------------------- #
# Phase 3: save                                                               #
# --------------------------------------------------------------------------- #
def save_mom(cfg: Config, data: TranscriptData, answer: str) -> Path:
    if not answer.strip():
        raise MomExtractionError("Copilot returned an empty answer.")
    if len(answer.strip()) < 80:
        raise MomExtractionError("Copilot answer looks too short to be minutes.")
    cfg.outdir.mkdir(parents=True, exist_ok=True)
    day = data.meeting_date or date.today().isoformat()
    stem = f"MoM_{day}_{sanitize_filename(data.subject)}"
    target = cfg.outdir / f"{stem}.md"
    if target.exists() and not cfg.overwrite:
        suffix = datetime.now().strftime("%H%M%S")
        target = cfg.outdir / f"{stem}_{suffix}.md"
        warn(f"{stem}.md already exists; writing {target.name} instead (use --overwrite to replace).")
    target.write_text(answer, encoding="utf-8")
    return target


# --------------------------------------------------------------------------- #
# Watch mode                                                                  #
# --------------------------------------------------------------------------- #
def row_key(row: dict[str, Any]) -> str:
    """Stable identity for a transcript across polling cycles."""
    recap = row.get("recapUrl")
    if recap:
        return str(recap)
    return f"{row.get('threadId', '')}|{row.get('start', '')}"


def watch_state_path(cfg: Config) -> Path:
    return cfg.outdir / ".watch_state.json"


def load_watch_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, json.JSONDecodeError):
        warn(f"Could not read {path.name}; starting with an empty watch state.")
        return {}


def save_watch_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def cmd_watch(cfg: Config, interval: int, max_cycles: int, download_only: bool) -> int:
    """Poll for newly available transcripts and process each one once."""
    if interval <= 0:
        exc = PrerequisiteError("--interval must be a positive number of seconds.")
        exc.hint = "Use --interval 300 (5 minutes) or another positive value."
        raise exc
    if cfg.url:
        warn("watch ignores --url; it follows the transcript list instead.")
    state_path = watch_state_path(cfg)
    state = load_watch_state(state_path)
    mode = "download only" if download_only else "download + MoM"
    log(f"watch started: every {interval}s | source=browser | mode={mode} | state={state_path}")
    log("Press Ctrl+C to stop. Use --from to backfill older meetings.")

    cycle = 0
    while max_cycles == 0 or cycle < max_cycles:
        cycle += 1
        try:
            ensure_teams_browser()
            rows = list_transcripts(cfg)
            # Oldest first: a backfill must be processed in chronological order.
            fresh = [row for row in reversed(rows) if row_key(row) not in state]
            if fresh:
                log(f"cycle {cycle}: {len(fresh)} new transcript(s) to process")
            else:
                log(f"cycle {cycle}: no new transcripts")
            for row in fresh:
                key = row_key(row)
                try:
                    data = download_transcript(cfg, row)
                    if download_only:
                        result = "<downloaded only>"
                    else:
                        answer = generate_mom(cfg, data)
                        result = str(save_mom(cfg, data, answer).resolve())
                    state[key] = {
                        "subject": data.subject,
                        "start": str(row.get("start", "")),
                        "processed_at": datetime.now(timezone.utc).isoformat(),
                        "result": result,
                    }
                    save_watch_state(state_path, state)
                    log(f"processed: {data.subject} -> {result}")
                except MomError as exc:
                    warn(f"could not process '{row.get('subject', '?')}': {exc} (will retry next cycle)")
        except MomError as exc:
            warn(f"cycle {cycle} failed: {exc} (retrying in {interval}s)")
        if max_cycles and cycle >= max_cycles:
            break
        time.sleep(interval)
    log("watch stopped.")
    return 0


# --------------------------------------------------------------------------- #
# Commands                                                                    #
# --------------------------------------------------------------------------- #
def cmd_check(cfg: Config) -> int:
    ok = True

    def report(label: str, passed: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and passed
        print(f"  [{'OK  ' if passed else 'MISS'}] {label}{(' - ' + detail) if detail else ''}")

    print("Prerequisites:")
    report("Python >= 3.10", sys.version_info >= (3, 10), sys.version.split()[0])
    report("uv / uvx", bool(shutil.which("uv") and shutil.which("uvx")))
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401

        report("playwright", True)
    except ImportError:
        report("playwright", False, "run 'uv sync'")
    browsers = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    found = [p for p in browsers if Path(p).exists()] + [shutil.which(n) for n in ("microsoft-edge", "google-chrome")]
    report("Edge or Chrome", any(found))
    port = int(os.environ.get("TT_CDP_PORT", "9222"))
    report(f"Teams browser on CDP {port}", cdp_alive(port), "run 'uvx msteams-transcripts browser'")
    report("Copilot profile signed in", cfg.profile_dir.exists(), str(cfg.profile_dir))
    print("\nCore tools (first run downloads dependencies and takes ~1 minute):")
    try:
        result = run_tt(["--version"], timeout=300)
        report("msteams-transcripts", result.returncode == 0, (result.stdout or "").strip())
    except MomError as exc:
        report("msteams-transcripts", False, str(exc).splitlines()[0])
    return 0 if ok else 2


def cmd_login(cfg: Config) -> int:
    # Interactive sign-in must be headed; set it before the context is created.
    cfg.headless = False
    with CopilotClient(cfg) as client:
        client.login()
    print("Copilot session saved in the dedicated profile. Future runs are headless.")
    return 0


def cmd_extract(cfg: Config) -> int:
    if cfg.transcript:
        target = cfg.transcript.expanduser().resolve()
        if not target.is_file():
            raise TranscriptNotFound(f"Transcript file not found: {target}")
    else:
        get_transcript(cfg)
        target = resolve_transcript_path(cfg)
    print(str(target))
    return 0


def resolve_transcript_path(cfg: Config) -> Path:
    files = sorted(
        cfg.transcript_dir.glob("*.txt") if cfg.transcript_dir.is_dir() else [],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not files:
        raise TranscriptNotFound(f"No downloaded transcript found in {cfg.transcript_dir}.")
    return files[0]


def cmd_mom(cfg: Config) -> int:
    if not cfg.transcript and not cfg.url:
        files = sorted(cfg.transcript_dir.glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True) if cfg.transcript_dir.is_dir() else []
        if not files:
            raise TranscriptNotFound("No downloaded transcript found. Run 'extract' or pass --transcript FILE.")
        cfg.transcript = files[0]
    data = get_transcript(cfg)
    answer = generate_mom(cfg, data)
    target = save_mom(cfg, data, answer)
    print(str(target.resolve()))
    return 0


def cmd_run(cfg: Config) -> int:
    data = get_transcript(cfg)
    log(f"Transcript ready: {data.subject} ({data.meeting_date}), source={data.source}.")
    answer = generate_mom(cfg, data)
    target = save_mom(cfg, data, answer)
    print(str(target.resolve()))
    return 0


def cmd_self_test() -> int:
    checks: list[tuple[str, bool]] = []

    def check(name: str, condition: bool) -> None:
        checks.append((name, bool(condition)))

    check("ISO date with Z", parse_iso("2026-12-17T10:30:00Z").hour == 10)
    check("today/yesterday", re.fullmatch(r"\d{4}-\d{2}-\d{2}", parse_date_arg("yesterday")) is not None)
    check("Windows-safe filename", sanitize_filename('A/B: C? "D"') == "AB C D")
    answer = "# Minutes\n\n" + ("The team agreed to ship the release on Friday. " * 4)
    fake = f"echo {START_MARK}\n{answer}\n{END_MARK}"
    check("sentinel after echoed prompt", (extract_sentinel(fake + fake) or "").startswith("# Minutes"))
    check("no sentinel -> None", extract_sentinel("nothing here") is None)
    header = parse_header("# Status sync\n# Date: 2026-12-17 09:02\n# Organizer: Jane <j@x.it>\n\n[00:00:01] A:\n    hello\n")
    check("header parse", header.get("subject") == "Status sync" and header.get("date") == "2026-12-17")
    segments = extract_segments("[00:00:03] Jane:\n    we ship on Friday\n[00:00:20] John:\n    agreed, I own it\n[00:01:02] Jane:\n    noted\n")
    check("offline segment parse", len(segments) == 3 and {s[1] for s in segments} == {"Jane", "John"})
    prompt = build_prompt(TranscriptData("[00:00:01] A: hi", "Demo", "2026-12-17", {}, "file"), "")
    check("prompt has core instruction", CORE_PROMPT in prompt and "[00:00:01] A: hi" in prompt)
    check("prompt has markers", START_MARK in prompt and END_MARK in prompt)
    check("clean strips fences", clean_answer("```markdown\n# Title\n\nBody here.\n```") == "# Title\n\nBody here.\n")
    check("watch row key uses recapUrl", row_key({"recapUrl": "https://x", "threadId": "t", "start": "s"}) == "https://x")
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "state.json"
        save_watch_state(state_file, {"a": 1})
        check("watch state roundtrip", load_watch_state(state_file) == {"a": 1})
    try:
        from transcript_formats import normalise

        sample = normalise(
            "Teams meeting-20261217_113830UTC-Meeting Recording\n17 dicembre 2026, 11:38AM\n"
            "trascrizione avviata\nRICCIO, ANTONIO   0:06\nprova di trascrizione\n"
        )
        check("personal export date", sample.meeting_date == "2026-12-17")
        check("personal export speaker", "[00:00:06] RICCIO, ANTONIO:" in sample.text)
    except ImportError:
        check("personal format parser", False)
    failed = [name for name, passed in checks if not passed]
    for name, passed in checks:
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
    return 1 if failed else 0


# --------------------------------------------------------------------------- #
# CLI                                                                         #
# --------------------------------------------------------------------------- #
def common_args(parser: argparse.ArgumentParser) -> None:
    default_outdir = Path.home() / "teams-mom" if FROZEN else Path("mom")
    parser.add_argument("--outdir", type=Path, default=default_outdir, help=f"output directory (default: {default_outdir})")
    parser.add_argument("--from", dest="date_from", default="yesterday", help="YYYY-MM-DD, today or yesterday (default: yesterday)")
    parser.add_argument("--to", dest="date_to", default="today", help="YYYY-MM-DD or today (default: today)")
    parser.add_argument("--title", default="", help="case-insensitive regex to filter meeting subjects")
    parser.add_argument("--exclude", default="", help="case-insensitive regex to exclude meeting subjects")
    parser.add_argument("--url", default="", help="Recap URL; skips listing and downloads that call directly")
    parser.add_argument("--transcript", type=Path, help="use a local .txt transcript instead of Teams")
    parser.add_argument("--source", choices=("auto", "msteams", "teamscache"), default="auto", help="transcript source (default: auto)")
    parser.add_argument("--account", choices=("auto", "business", "personal"), default="auto", help="Teams account type; personal uses recap URL + SharePoint cookies")
    parser.add_argument("--backend", choices=("copilot", "openai"), default="copilot", help="MoM generation backend (default: copilot)")
    parser.add_argument("--base-url", default="https://api.openai.com/v1", help="OpenAI-compatible base URL")
    parser.add_argument("--model", default="gpt-4o-mini", help="model name for the OpenAI-compatible backend")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY", help="environment variable holding the API key")
    parser.add_argument("--copilot-url", default=DEFAULT_COPILOT_URL, help="Copilot Chat web app URL")
    parser.add_argument("--profile", type=Path, help="persistent Edge profile for Copilot")
    parser.add_argument("--channel", choices=("msedge", "chrome", "chromium"), default="msedge", help="Playwright browser channel (default: msedge)")
    parser.add_argument("--headed", action="store_true", help="show the Copilot window (default: headless/background)")
    parser.add_argument("--timeout", type=int, default=300, help="seconds to wait for Copilot (default: 300)")
    parser.add_argument("--language", default="", help="output language, e.g. 'Italian' (default: transcript language)")
    parser.add_argument("--max-chars", type=int, default=0, help="warn if the prompt exceeds this length (0 = no limit)")
    parser.add_argument("--cache-hours", type=int, default=48, help="how far back the offline cache fallback scans (default: 48)")
    parser.add_argument("--overwrite", action="store_true", help="replace an existing MoM file instead of adding a timestamp")
    parser.add_argument("--debug", action="store_true", help="dump Copilot page text to <outdir>/copilot-debug.txt")
    parser.add_argument("--verbose", action="store_true", help="log every subprocess command")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="teams_mom",
        description="Generate a structured MoM from a recent Teams call without Microsoft Graph.",
    )
    subs = parser.add_subparsers(dest="command", required=True)
    subparsers: dict[str, argparse.ArgumentParser] = {}
    for name, help_text in [
        ("check", "verify prerequisites"),
        ("login", "one-time interactive sign-in to Copilot Chat"),
        ("extract", "download the latest transcript and print its path"),
        ("mom", "generate minutes from an existing transcript"),
        ("run", "full pipeline: extract -> Copilot -> save"),
        ("watch", "listen for new transcripts and process each one once"),
        ("self-test", "run offline internal checks"),
    ]:
        sub = subs.add_parser(name, help=help_text)
        subparsers[name] = sub
        if name != "self-test":
            common_args(sub)
    watch_parser = subparsers["watch"]
    watch_parser.add_argument("--interval", type=int, default=300, help="seconds between checks (default: 300)")
    watch_parser.add_argument("--max-cycles", type=int, default=0, help="stop after N checks; 0 = run forever (default)")
    watch_parser.add_argument("--download-only", action="store_true", help="save transcripts but skip Copilot")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "self-test":
        return cmd_self_test()
    cfg = Config(
        outdir=args.outdir,
        date_from=args.date_from,
        date_to=args.date_to,
        title=args.title,
        exclude=args.exclude,
        url=args.url,
        transcript=args.transcript,
        source=args.source,
        account=getattr(args, "account", "auto"),
        backend=getattr(args, "backend", "copilot"),
        base_url=getattr(args, "base_url", "https://api.openai.com/v1"),
        model=getattr(args, "model", "gpt-4o-mini"),
        api_key=os.environ.get(getattr(args, "api_key_env", "OPENAI_API_KEY"), ""),
        copilot_url=args.copilot_url,
        profile=args.profile,
        channel=args.channel,
        headless=not args.headed,
        timeout=args.timeout,
        language=args.language,
        overwrite=args.overwrite,
        max_chars=args.max_chars,
        cache_hours=args.cache_hours,
        debug=args.debug,
        verbose=args.verbose,
    )
    # Keep a module-level reference for helpers that only need verbose/logging.
    global VERBOSE
    VERBOSE = cfg.verbose
    if FROZEN:
        tools = BUNDLE_DIR / "tools"
        if tools.is_dir():
            os.environ["PATH"] = str(tools) + os.pathsep + os.environ.get("PATH", "")
    handlers = {
        "check": cmd_check,
        "login": cmd_login,
        "extract": cmd_extract,
        "mom": cmd_mom,
        "run": cmd_run,
    }
    try:
        if args.command == "watch":
            return cmd_watch(cfg, args.interval, args.max_cycles, args.download_only)
        return handlers[args.command](cfg)
    except MomError as exc:
        print(f"[teams-mom] ERROR: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("\n[teams-mom] Interrupted.", file=sys.stderr)
        return 130


VERBOSE = False

if __name__ == "__main__":
    sys.exit(main())
