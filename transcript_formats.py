"""Normalise Teams transcript exports into the canonical .txt used by teams_mom.

Generic shape of a personal-account export (no real meeting data is stored here):

    <Recording title>-<YYYYMMDD>_<HHMMSS>UTC-Meeting Recording
    <localised date and time>
    trascrizione avviata
    SPEAKER SURNAME, NAME   0:06
    <utterance text>
    SPEAKER SURNAME, NAME trascrizione arrestata

The canonical output follows the static contract in ``ai_prompts.INPUT_CONTRACT``:

    # Subject
    # Date: YYYY-MM-DD

    [00:00:06] SPEAKER SURNAME, NAME:
        <utterance text>
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

SPEAKER_RE = re.compile(r"^([A-ZÀ-Ü][A-ZÀ-Ü ,.'\-]{2,60}?)\s+(\d{1,2}:\d{2}(?::\d{2})?)\s*$")
START_MARKERS = ("trascrizione avviata", "transcription started")
STOP_MARKERS = ("trascrizione arrestata", "transcription stopped")
MONTHS = {
    "gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4, "maggio": 5, "giugno": 6,
    "luglio": 7, "agosto": 8, "settembre": 9, "ottobre": 10, "novembre": 11, "dicembre": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}


@dataclass
class NormalisedTranscript:
    text: str
    subject: str
    meeting_date: str


def _docx_text(path: Path) -> str:
    try:
        from docx import Document
    except ImportError as exc:
        raise RuntimeError(
            "Per importare un .docx serve python-docx: 'uv pip install python-docx' (già incluso nel bundle)."
        ) from exc
    doc = Document(str(path))
    return "\n".join(p.text for p in doc.paragraphs)


def _to_seconds(value: str) -> int:
    parts = [int(p) for p in value.split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def _timestamp(seconds: int) -> str:
    return f"[{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}]"


def _looks_canonical(text: str) -> bool:
    head = "\n".join(text.splitlines()[:20])
    return "# Date:" in head or bool(re.search(r"\[\d{1,2}:\d{2}:\d{2}\]", head))


def normalise(text: str, fallback_name: str = "Teams meeting") -> NormalisedTranscript:
    """Convert either canonical text or a raw Teams export into canonical text."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if _looks_canonical(text):
        lines = text.splitlines()
        subject = lines[0][2:].strip() if lines and lines[0].startswith("# ") else fallback_name
        meeting_date = ""
        for line in lines[:20]:
            if line.startswith("# Date:"):
                meeting_date = line.split(":", 1)[1].strip()[:10]
        return NormalisedTranscript(text=text, subject=subject, meeting_date=meeting_date)

    raw_lines = [ln.rstrip() for ln in text.splitlines()]
    start = next((i for i, ln in enumerate(raw_lines) if any(m in ln.lower() for m in START_MARKERS)), -1)
    header = [ln.strip() for ln in raw_lines[: start if start > 0 else 2] if ln.strip()]
    subject = header[0] if header else fallback_name
    subject = re.sub(r"-\d{8}_\d{6}UTC-.*$", "", subject).strip() or fallback_name
    meeting_date = ""
    for ln in header[:3]:
        match = re.search(r"(\d{1,2})\s+([A-Za-zÀ-ù]+)\s+(\d{4}),\s*(\d{1,2}):(\d{2})", ln, re.I)
        if match:
            day, month_name, year, hour, minute = match.groups()
            month = MONTHS.get(month_name.lower())
            try:
                parsed = datetime(int(year), month, int(day), int(hour), int(minute)) if month else datetime.strptime(
                    f"{day} {year} {hour}:{minute}", "%d %Y %H:%M"
                )
                meeting_date = parsed.date().isoformat()
                break
            except (ValueError, TypeError):
                continue
    if not meeting_date:
        digits = re.search(r"_(\d{4})(\d{2})(\d{2})_", text[:300])
        meeting_date = f"{digits.group(1)}-{digits.group(2)}-{digits.group(3)}" if digits else datetime.now().date().isoformat()

    body = raw_lines[start + 1 :] if start >= 0 else raw_lines
    segments: list[tuple[int, str, list[str]]] = []
    for line in body:
        stripped = line.strip()
        if any(m in stripped.lower() for m in STOP_MARKERS):
            break
        match = SPEAKER_RE.match(stripped)
        if match:
            segments.append((_to_seconds(match.group(2)), match.group(1).strip(), []))
        elif segments and stripped:
            segments[-1][2].append(stripped)
        elif stripped and not segments:
            segments.append((0, "Sconosciuto", [stripped]))

    out = [f"# {subject}", f"# Date: {meeting_date}", ""]
    for seconds, speaker, lines in segments:
        if not lines:
            continue
        out += [f"{_timestamp(seconds)} {speaker}:"]
        out += [f"    {ln}" for ln in lines]
        out.append("")
    return NormalisedTranscript(text="\n".join(out), subject=subject, meeting_date=meeting_date)


def load_transcript(path: Path) -> NormalisedTranscript:
    """Load .txt or .docx and return the canonical form."""
    path = path.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    raw = _docx_text(path) if path.suffix.lower() in (".docx", ".doc") else path.read_text(encoding="utf-8", errors="replace")
    result = normalise(raw, fallback_name=path.stem)
    return result
