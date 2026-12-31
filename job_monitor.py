#!/usr/bin/env python3
"""
Job Page Monitor (v2 — with browser support)
=============================================
Monitors company career pages for new job postings and sends email alerts.
Supports both static HTML pages and JavaScript-rendered pages (like Microsoft).

Usage:
    1. First run creates config.json — edit it with your targets
    2. Run: python job_monitor.py
    3. Schedule with cron for periodic checks

Requirements:
    pip install requests beautifulsoup4 lxml playwright
    playwright install chromium
"""

import copy
import json
import hashlib
import random
import re
import unicodedata
import os
import sys
import argparse
import smtplib
import stat
import ssl
import logging
import tempfile
import threading
import time
import html as html_lib
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin
from urllib.parse import urlparse, urlunparse, parse_qs, quote, unquote

try:
    import fcntl  # POSIX only; on Windows saves to state.json are not locked
except ImportError:
    fcntl = None

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    print("Missing dependencies. Run:")
    print("  pip install requests beautifulsoup4 lxml playwright")
    print("  playwright install chromium")
    sys.exit(1)

# Job-board readers live in the boards/ package, one module per job site.
import sources
from boards import ashby, gem, greenhouse, icims, jibe, oracle, rippling, workable, workday
from boards.common import HEADERS, MONITOR_USER_AGENT, hours_since as _hours_since, posted_at as _posted_at

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "config.json"
CONFIG_ALL_PATH = BASE_DIR / "config_all.json"
STATE_PATH = BASE_DIR / "state.json"
LOG_PATH = BASE_DIR / "monitor.log"

# Seen jobs remembered per target. Large enough that a job is never forgotten
# while it is still listed, so it can't be re-alerted after dropping off and
# coming back; small enough that state.json doesn't grow without bound.
STATE_RETENTION_PER_TARGET = 1000
# A posting a company job board no longer lists (it closed) is remembered this long, then forgotten
# (on boards whose whole list is read: Greenhouse, Ashby, Lever, Workable), so state.json holds each
# company's open roles and those closed lately rather than every role it ever had. Remembering it a
# while keeps one that comes back, or that a list links a few days later, from being emailed again.
FORGET_GONE_DAYS = 60
FORGET_GONE_PLATFORMS = ("greenhouse", "ashby", "lever", "workable", "rippling", "gem")
GONE_KEY = "gone"  # on such a posting: the day it was first missing from its board

SMTP_TIMEOUT_SECONDS = 30
# An email's HTML is kept under this; a bigger one goes in parts (Gmail cuts off an email past about 102 KB,
# hiding the rest behind "[Message clipped]").
EMAIL_MAX_HTML_BYTES = 80_000
TOP_PICKS_HEADING = "Top picks"
# An email's top picks section (pick_top): "top_picks" in the config replaces these (false: no section).
TOP_PICKS = {
    "titles": ["new grad", "new grads", "new graduate", "new graduates", "new college grad", "new college graduate",
               "recent graduate", "recent grad", "university grad", "university graduate", "university hire",
               "university program", "college grad", "college graduate", "grad", "grads", "undergrad", "undergraduate",
               "campus", "early career", "early in career", "entry level", "graduate program", "graduate engineer",
               "graduate software", "graduate developer", "graduate hire", "class of 2026", "class of 2027",
               "2026 start", "2027 start"],
    "level_one_titles": ["software engineer i", "software engineer 1", "engineer i", "engineer 1", "developer i",
                         "developer 1", "swe i", "swe 1", "sde i", "sde 1", "sde1", "swe1", "level 1", "l1",
                         "junior", "jr", "associate software engineer", "associate engineer", "associate developer"],
    "limit": 15,
    "when_at_least": 10,
}
ALARMS_HEADING = "Sources that may have stopped working"
ALARMS_HELP = ("Their postings may not be reaching you. The run logs on the Actions tab say more; "
               "see \"When a whole source stops\" in the README.")

# Reserved state.json keys (target keys are URLs, so they never start with "_").
PENDING_LEFT_OUT_KEY = "_left_out_pending"  # left-out postings not yet listed in an email
LAST_EMAIL_KEY = "_last_email_at"           # when an email last went out (ISO time)
ALERT_POOL_KEY = "_alerts_pending"          # matching postings not yet emailed
LEFT_OUT_LOG_KEY = "_left_out_log"          # left-out postings of the last few days (for left_out.md)
BOARDS_KEY = "_boards"                      # company job boards found through the feeds: when checked, ETags, boards not found
HEALTH_KEY = "_health"                      # your entries that couldn't be read or found nothing, and since when
SOURCES_KEY = "_sources"                    # per config: whether whole sources still work, and the daily check email (sources.py)

LEFT_OUT_LOG_DAYS = 7         # how far back left_out.md goes
LEFT_OUT_EMAIL_LIMIT = 25     # left-out postings listed in an email (the rest are counted)
EMAIL_DUE_TOLERANCE_MINUTES = 10  # a batch due at 2h may go out at 1h50 (runs come every 30 min)
REPORTED_MARK = "reported"  # on postings a company entry found new for you: how they were shown
# On a board's records of postings it emailed for the company it was matched to before (a Workable
# account matched to another company since): kept so they aren't emailed again through another
# entry, and not used to follow the company (boards/workable.py).
EARLIER_COMPANY_MARK = "earlier_company"
SHOWN_AS_MATCH, SHOWN_AS_LEFT_OUT = "match", "left out"  # (queued for the email / for its left-out list)
HEALTH_FAILED_HOURS = 6   # an entry that can't be read for this long is reported in the emails
HEALTH_EMPTY_HOURS = 48   # ...and one that finds no postings at all for this long
GREENHOUSE_JOB_KEY = "gh_job"  # on Greenhouse postings: the job's id, shared by its postings on every board

# A state.json temp file older than this was left by a monitor killed mid-save.
STALE_TEMP_FILE_SECONDS = 600

_IS_WINDOWS = os.name == "nt"

# Read once at startup: os.umask() can only be read by briefly changing it.
_UMASK = os.umask(0)
os.umask(_UMASK)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("job_monitor")

# ---------------------------------------------------------------------------
# Default config (written on first run)
# ---------------------------------------------------------------------------
DEFAULT_CONFIG = {
    "_instructions": (
        "Edit this file with your target career pages and email settings. "
        "Set mode to 'browser' for JavaScript-heavy pages (like Microsoft, Google, Meta). "
        "Set mode to 'html' for simple static pages. "
        "Set mode to 'api' and provide api_url for sites with known JSON APIs."
    ),
    "email": {
        "enabled": False,
        "smtp_server": "smtp.gmail.com",
        "smtp_port": 587,
        "sender_email": "you@gmail.com",
        "sender_password": "your-app-password",
        "recipient_email": "you@gmail.com",
    },
    "keyword_filters": [],
    "targets": [
        {
            "name": "Microsoft — US Remote Entry Level",
            "url": "https://apply.careers.microsoft.com/careers?start=0&location=United+States&sort_by=timestamp&filter_include_remote=1&filter_seniority=Entry%20Level",
            "mode": "browser",
            "wait_for": "a[href*='/careers/job/']",
            "link_selector": "a[href*='/careers/job/']",
        },
        {
            "name": "Example Static Site",
            "url": "https://example.com/careers",
            "mode": "html",
            "link_selector": "",
        },
    ],
}


# ===================================================================
# Core helpers
# ===================================================================
def load_json(path: Path, default=None):
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def _file_mode(path: Path) -> int:
    """Permissions to give a rewritten file: its current ones, or the umask default for a new file."""
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        return 0o666 & ~_UMASK


def _replace_file(src: str, dst: Path):
    for attempt in range(5):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            # On Windows the rename fails while another process (a second
            # monitor, antivirus) briefly has the file open, so retry.
            if not _IS_WINDOWS or attempt == 4:
                raise
            time.sleep(0.2 * (attempt + 1))


def save_json(path: Path, data, compact: bool = False):
    # Write a temp file and rename it into place, so a crash or a full disk
    # mid-write can never leave a truncated file behind. Resolve symlinks so
    # the link's target is updated rather than the link being replaced.
    # compact: no indentation or spaces (state.json: about a fifth smaller; nobody reads it by eye).
    path = Path(os.path.realpath(path))
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if compact:
                json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
            else:
                json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, _file_mode(path))  # mkstemp creates it as 0600
        _replace_file(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def save_text(path: Path, text: str):
    """Write a text file atomically (same approach as save_json)."""
    path = Path(os.path.realpath(path))
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, _file_mode(path))
        _replace_file(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# A fingerprint of the config file this run uses (set by ensure_config): postings waiting for
# its email are marked with it, so another config sharing state.json never takes them by name
# (see run()). A hash, so state.json holds plain ASCII and no local folder names.
_active_config_file = ""


def ensure_config(config_override: str | None = None):
    override = config_override or os.environ.get("JOB_MONITOR_CONFIG", "").strip()
    if override:
        active_config_path = Path(override)
        if not active_config_path.is_absolute():
            active_config_path = BASE_DIR / active_config_path
        if not active_config_path.exists():
            if os.path.realpath(active_config_path) == os.path.realpath(CONFIG_PATH):
                # Asked for config.json and there isn't one yet: write the starter.
                save_json(CONFIG_PATH, DEFAULT_CONFIG)
                log.info(f"Created default config at {CONFIG_PATH}")
                log.info("Edit it with your targets and re-run.")
                sys.exit(0)
            # Any other missing path is an error. (A typo used to overwrite config.json.)
            log.error(f"Config file not found: {active_config_path}")
            sys.exit(2)
    else:
        active_config_path = CONFIG_ALL_PATH if CONFIG_ALL_PATH.exists() else CONFIG_PATH
        if not active_config_path.exists():
            save_json(CONFIG_PATH, DEFAULT_CONFIG)
            log.info(f"Created default config at {CONFIG_PATH}")
            log.info("Edit it with your targets and re-run.")
            sys.exit(0)
        if active_config_path == CONFIG_ALL_PATH and CONFIG_PATH.exists():
            log.warning(
                f"Using {CONFIG_ALL_PATH.name}; {CONFIG_PATH.name} is ignored. "
                f"To use it, run with --config {CONFIG_PATH.name}."
            )
    global _active_config_file
    _active_config_file = hashlib.sha256(os.fsencode(os.path.realpath(active_config_path))).hexdigest()[:16]
    log.info(f"Using config file: {active_config_path.name}")
    return load_config(active_config_path)


def load_config(path: Path) -> dict:
    """A config file, with the entries of the files listed under its "target_files" (paths
    relative to it, e.g. targets/big_tech.json) added after its own "targets". Each such
    file holds a list of entries, or an object with them under "targets"."""
    config = load_json(path)
    files = config.get("target_files") if isinstance(config, dict) else None
    if not files:
        return config
    targets = list(config.get("targets") or [])
    for name in files:
        file_path = Path(name) if Path(name).is_absolute() else Path(path).parent / name
        entries = load_json(file_path)
        if isinstance(entries, dict):
            entries = entries.get("targets")
        if not isinstance(entries, list):
            log.error(f"{file_path} (listed under target_files in {Path(path).name}) is missing "
                      f"or has no list of targets; stopping rather than checking only part of them.")
            sys.exit(2)
        targets.extend(entries)
    return {**config, "targets": targets}


def _read_state() -> dict | None:
    """state.json's contents: {} if it doesn't exist, None if it can't be parsed."""
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return state if isinstance(state, dict) else None


def load_state() -> dict:
    if not STATE_PATH.exists():
        log.warning(
            f"No {STATE_PATH.name} yet, so every target records a baseline this run. If you see "
            f"this on every run, {STATE_PATH.name} isn't being kept and nothing will ever be alerted."
        )
    state = _read_state()
    if state is None:
        # Only save_state() moves the bad file aside, while holding the lock,
        # so a reader can never move a good file another monitor just wrote.
        log.error(
            f"{STATE_PATH.name} is unreadable; treating it as empty, so every target records "
            f"a fresh baseline this run and postings since the last good run won't be alerted. "
            f"It will be set aside on the next save."
        )
        return {}
    return state


@contextmanager
def _state_lock():
    """Exclusive lock so monitors running at the same time don't interleave saves."""
    if fcntl is None:
        yield
        return
    lock_path = STATE_PATH.with_name(STATE_PATH.name + ".lock")
    lock_file = None
    try:
        lock_file = open(lock_path, "a")
        fcntl.flock(lock_file, fcntl.LOCK_EX)
    except OSError as exc:
        # E.g. Lustre without flock, NFS without lockd, or a lock file we can't open.
        log.warning(f"Could not lock {lock_path.name} ({exc}); saving without a lock.")
        if lock_file is not None:
            lock_file.close()
            lock_file = None
    try:
        yield
    finally:
        if lock_file is not None:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
            lock_file.close()


def _remove_stale_temp_files():
    """Delete temp files left by a monitor that was killed mid-save."""
    real_path = Path(os.path.realpath(STATE_PATH))
    for leftover in real_path.parent.glob(f"{real_path.name}.*.tmp"):
        try:
            if time.time() - leftover.stat().st_mtime > STALE_TEMP_FILE_SECONDS:
                leftover.unlink()
        except OSError:
            pass


def _update_pool(state: dict, key: str, add: list[dict] | None, shown: set[str] | None):
    """Drop the pooled postings an email just listed, add new ones (once each)."""
    if not (add or shown):
        return
    pool = [p for p in state.get(key) or [] if compute_job_id(p) not in (shown or set())]
    in_pool = {compute_job_id(p) for p in pool}
    for item in add or []:
        if compute_job_id(item) not in in_pool:
            pool.append(item)
            in_pool.add(compute_job_id(item))
    if pool:
        state[key] = pool
    else:
        state.pop(key, None)


def _update_left_out_log(state: dict, add: list[dict] | None) -> bool:
    """Add left-out postings to the rolling log behind left_out.md and drop entries older
    than LEFT_OUT_LOG_DAYS. Returns whether the log changed."""
    old = list(state.get(LEFT_OUT_LOG_KEY) or [])
    cutoff = (datetime.now() - timedelta(days=LEFT_OUT_LOG_DAYS)).isoformat(timespec="minutes")
    log_entries = [e for e in old if isinstance(e, dict) and str(e.get("seen", "")) >= cutoff]
    known = {compute_job_id(e) for e in log_entries}
    stamp = datetime.now().isoformat(timespec="minutes")
    for item in add or []:
        if item.get("url") and compute_job_id(item) not in known:
            known.add(compute_job_id(item))
            entry = {k: item[k] for k in ("title", "url", "company", "group", "location", "reason") if item.get(k)}
            log_entries.append({**entry, "seen": stamp})
    if log_entries == old:
        return False
    if log_entries:
        state[LEFT_OUT_LOG_KEY] = log_entries
    else:
        state.pop(LEFT_OUT_LOG_KEY, None)
    return True


def left_out_page_path() -> Path:
    return STATE_PATH.with_name("left_out.md")


def _md_escape(text: str) -> str:
    return re.sub(r"([\\`*_\[\]<>|])", r"\\\1", " ".join(str(text or "").split()))


def format_left_out_page(entries: list[dict]) -> str:
    """left_out.md: every posting the filters left out in the last few days, newest first."""
    lines = [
        "# Left out by your filters",
        "",
        f"Postings from the last {LEFT_OUT_LOG_DAYS} days that your role filter left out, newest first, "
        "so a role with an unusual title isn't missed. Written by the job monitor; to change what is "
        "left out, edit `role_filter` in config_all.json.",
    ]
    day = None
    for e in sorted(entries, key=lambda e: str(e.get("seen", "")), reverse=True):
        if str(e.get("seen", ""))[:10] != day:
            day = str(e.get("seen", ""))[:10]
            lines += ["", f"## {day}", ""]
        company = e.get("group") or e.get("company") or ""
        details = " · ".join(_md_escape(x) for x in (company, e.get("location")) if x)
        lines.append(f"- [{_md_escape(e.get('title'))}]({str(e.get('url', '')).replace(' ', '%20').replace('(', '%28').replace(')', '%29')})"
                     f"{' · ' + details if details else ''} · *{_md_escape(e.get('reason'))}*")
    if not entries:
        lines += ["", "Nothing left out recently."]
    return "\n".join(lines) + "\n"


def save_state(
    updates: dict,
    baselines: dict | None = None,
    pending_add: list[dict] | None = None,
    pending_shown: set[str] | None = None,
    last_email: str | None = None,
    alerts_add: list[dict] | None = None,
    alerts_shown: set[str] | None = None,
    left_out_log_add: list[dict] | None = None,
    boards: dict | None = None,
    health: dict | None = None,
    sources: tuple[str, dict] | None = None,
):
    """Write these targets' entries to state.json, keeping all other targets as they are on disk.

    Baselines are only written for targets still missing from the file: if another monitor
    recorded the target first, its earlier listing is kept, so nothing posted in between
    is silently absorbed.

    The pools of postings waiting to be emailed (matches and left-out ones) are updated item
    by item (add new ones, drop the ones an email just listed), so monitors sharing the file
    don't lose each other's entries. left_out.md is rewritten when its log changes."""
    with _state_lock():
        _remove_stale_temp_files()
        state = _read_state()
        if state is None:
            # Don't let one bad file break every future run: keep it for inspection and start over.
            backup = STATE_PATH.with_name(f"{STATE_PATH.name}.corrupt-{datetime.now():%Y%m%d-%H%M%S-%f}")
            try:
                STATE_PATH.replace(backup)
                log.error(f"Moved unreadable {STATE_PATH.name} to {backup.name}.")
            except OSError as exc:
                log.error(f"Could not move unreadable {STATE_PATH.name} aside ({exc}); overwriting it.")
            state = {}
        state.update(updates)
        for url, jobs in (baselines or {}).items():
            state.setdefault(url, jobs)
        _update_pool(state, PENDING_LEFT_OUT_KEY, pending_add, pending_shown)
        _update_pool(state, ALERT_POOL_KEY, alerts_add, alerts_shown)
        log_changed = _update_left_out_log(state, left_out_log_add)
        if last_email:
            state[LAST_EMAIL_KEY] = last_email
        if boards is not None:
            state[BOARDS_KEY] = boards
        if health:
            # {url: problem, or None once it works again}, entry by entry (other monitors' entries stay).
            records = state.get(HEALTH_KEY) if isinstance(state.get(HEALTH_KEY), dict) else {}
            for url, record in health.items():
                if record is None:
                    records.pop(url, None)
                else:
                    records[url] = record
            state[HEALTH_KEY] = records
        if sources:
            # (config id, its record: sources.py), config by config
            records = state.get(SOURCES_KEY) if isinstance(state.get(SOURCES_KEY), dict) else {}
            records[sources[0]] = sources[1]
            state[SOURCES_KEY] = records
        save_json(STATE_PATH, state, compact=True)
        log.info(f"Saved {STATE_PATH.name}: {STATE_PATH.stat().st_size / 1e6:.1f} MB")
        page = left_out_page_path()
        if log_changed or (state.get(LEFT_OUT_LOG_KEY) and not page.exists()):
            save_text(page, format_left_out_page(state.get(LEFT_OUT_LOG_KEY) or []))


# ===================================================================
# Fetching — static HTML
# ===================================================================
def fetch_html(url: str, timeout: int = 30) -> str | None:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        return resp.text
    except requests.RequestException as exc:
        log.error(f"  [html] Failed to fetch {url}: {exc}")
        return None


def fetch_microsoft_jobs_via_api(careers_url: str, timeout: int = 30) -> list[dict] | None:
    """
    Fetch Microsoft jobs directly from their PCSX search API.
    Returns None on request/parsing failure, or a list (possibly empty) on success.
    """
    parsed = urlparse(careers_url)
    if "apply.careers.microsoft.com" not in parsed.netloc.lower() or parsed.path != "/careers":
        return None

    raw_qs = parse_qs(parsed.query)
    params: dict[str, str] = {
        "domain": "microsoft.com",
        "query": raw_qs.get("query", [""])[0],
        "start": raw_qs.get("start", ["0"])[0],
        "sort_by": raw_qs.get("sort_by", ["timestamp"])[0],
    }

    if raw_qs.get("location"):
        params["location"] = raw_qs["location"][0]

    # Carry all filter_* values through from the careers URL.
    for key, values in raw_qs.items():
        if key.startswith("filter_") and values:
            params[key] = values[0]

    # Current Microsoft API expects "Entry" rather than "Entry Level".
    if params.get("filter_seniority", "").strip().lower() == "entry level":
        params["filter_seniority"] = "Entry"

    api_url = "https://apply.careers.microsoft.com/api/pcsx/search"
    try:
        resp = requests.get(api_url, params=params, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        log.warning(f"  [ms-api] Failed to query Microsoft API: {exc}")
        return None

    data = payload.get("data", {}) if isinstance(payload, dict) else None
    positions = data.get("positions", []) if isinstance(data, dict) else None
    if not isinstance(positions, list):
        log.warning("  [ms-api] Unexpected reply from the Microsoft API")
        return None

    jobs: list[dict] = []
    seen: set[str] = set()
    for pos in positions:
        if not isinstance(pos, dict):
            continue
        title = _to_text(pos.get("name"))
        purl = _to_text(pos.get("positionUrl"))
        jid = _to_text(pos.get("displayJobId") or pos.get("id") or pos.get("atsJobId"))
        full_url = _normalize_job_url(careers_url, purl, jid)
        if not title or not full_url or full_url in seen:
            continue
        seen.add(full_url)
        jobs.append({"title": title[:200], "url": full_url})

    return jobs


def _default_eightfold_domain_from_host(host: str) -> str:
    host_lc = (host or "").lower()
    if host_lc == "apply.careers.microsoft.com":
        return "microsoft.com"
    if host_lc.endswith(".eightfold.ai"):
        return host_lc.split(".", 1)[0] + ".com"
    return ""


def fetch_eightfold_jobs_via_api(careers_url: str, timeout: int = 30) -> list[dict] | None:
    """
    Fetch jobs from Eightfold-hosted career sites via /api/pcsx/search.
    Supports microsoft apply portal and *.eightfold.ai tenants.
    """
    parsed = urlparse(careers_url)
    host = parsed.netloc.lower()
    if host != "apply.careers.microsoft.com" and not host.endswith(".eightfold.ai"):
        return None

    raw_qs = parse_qs(parsed.query)
    params: dict[str, str] = {
        "domain": raw_qs.get("domain", [_default_eightfold_domain_from_host(host)])[0],
        "query": raw_qs.get("query", [""])[0],
        "start": raw_qs.get("start", ["0"])[0],
        "sort_by": raw_qs.get("sort_by", ["timestamp"])[0],
    }

    for key, values in raw_qs.items():
        if not values:
            continue
        if key.startswith("filter_") or key in {
            "location",
            "location_country",
            "location_city",
            "distance",
            "hl",
            "lang",
            "sort_by",
            "query",
            "start",
            "domain",
        }:
            params[key] = values[0]

    if params.get("filter_seniority", "").strip().lower() == "entry level":
        params["filter_seniority"] = "Entry"

    api_url = f"{parsed.scheme or 'https'}://{host}/api/pcsx/search"
    try:
        resp = requests.get(api_url, params=params, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        log.warning(f"  [eightfold-api] Failed to query Eightfold API: {exc}")
        return None

    data = payload.get("data", {}) if isinstance(payload, dict) else None
    positions = data.get("positions", []) if isinstance(data, dict) else None
    if not isinstance(positions, list):
        log.warning("  [eightfold-api] Unexpected reply from the Eightfold API")
        return None
    first_page_len = len(positions)
    positions = [p for p in positions if isinstance(p, dict)]
    if params["sort_by"] == "timestamp" and _posted_dates_only(positions):
        positions = _eightfold_newest_days(api_url, params, positions, first_page_len, data.get("count"), timeout)

    jobs: list[dict] = []
    seen: set[str] = set()
    for pos in positions:
        title = _to_text(pos.get("name"))
        purl = _to_text(pos.get("positionUrl"))
        jid = _to_text(pos.get("displayJobId") or pos.get("id") or pos.get("atsJobId"))
        full_url = _normalize_job_url(careers_url, purl, jid)
        if not title or not full_url or full_url in seen:
            continue
        seen.add(full_url)
        jobs.append({"title": title[:200], "url": full_url})

    return jobs


EIGHTFOLD_MAX_POSITIONS = 100


def _posted_dates_only(positions: list[dict]) -> bool:
    """True when postedTs holds only a date (midnight UTC), as on Morgan Stanley's and PayPal's sites."""
    stamps = [p.get("postedTs") for p in positions]
    return bool(stamps) and all(isinstance(t, int) and t > 0 and t % 86400 == 0 for t in stamps)


def _eightfold_newest_days(api_url: str, params: dict, positions: list[dict], first_page_len: int,
                           total, timeout: int) -> list[dict]:
    """Sorted by "Latest", postings of one day tie when the site stores only the date, and
    Eightfold returns tied postings in an order that changes from minute to minute, at most
    10 per page, so the first page is a different slice each time. Read on until the two
    newest posting days are complete (a third day has begun, or the list ended), and return
    everything read, newest day first, then by id. (The third day is only partly read, and
    which part varies; that does no harm, as jobs seen before are remembered.)"""
    def days():
        return sorted({p.get("postedTs") or 0 for p in positions}, reverse=True)

    total = int(total) if str(total).isdigit() else 0
    start = str(params.get("start") or 0)
    offset = (int(start) if start.isdigit() else 0) + first_page_len
    while len(days()) < 3 and len(positions) < EIGHTFOLD_MAX_POSITIONS and offset < total:
        try:
            resp = requests.get(api_url, params={**params, "start": str(offset)}, headers=HEADERS, timeout=timeout)
            resp.raise_for_status()
            page = resp.json()["data"]["positions"]
        except Exception as exc:
            log.warning(f"  [eightfold-api] Failed to read more of the newest postings: {exc}")
            break
        if not isinstance(page, list) or not page:
            break
        offset += len(page)
        positions = positions + [p for p in page if isinstance(p, dict)]
    return sorted(positions, key=lambda p: (p.get("postedTs") or 0, _to_text(p.get("id")).zfill(20)), reverse=True)


def fetch_phenom_jobs_from_page(careers_url: str, timeout: int = 30) -> list[dict] | None:
    """
    Extract jobs from Phenom-hosted pages that embed eagerLoadRefineSearch
    in the `phApp.ddo` JSON object.
    """
    try:
        resp = requests.get(careers_url, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        html = resp.text
    except Exception:
        return None

    match = re.search(
        r"var\s+phApp\s*=\s*phApp\s*\|\|\s*(\{.*?\});\s*phApp\.ddo\s*=\s*(\{.*?\});",
        html,
        re.S,
    )
    if not match:
        return None

    try:
        ddo = json.loads(match.group(2))
    except Exception:
        return None

    raw_jobs = ddo.get("eagerLoadRefineSearch", {}).get("data", {}).get("jobs", [])
    if not isinstance(raw_jobs, list):
        return None

    jobs: list[dict] = []
    seen: set[str] = set()
    for item in raw_jobs:
        if not isinstance(item, dict):
            continue
        title = _to_text(item.get("title") or item.get("jobTitle") or item.get("name"))
        url = _to_text(item.get("jobUrl") or item.get("applyUrl") or item.get("url"))
        if not title or not url:
            continue
        # Prefer job detail link over direct apply endpoint when possible.
        if url.endswith("/apply"):
            url = url[:-6]
        full_url = _normalize_job_url(careers_url, url, "")
        if not full_url or full_url in seen:
            continue
        seen.add(full_url)
        jobs.append({"title": title[:200], "url": full_url})

    return jobs


GOOGLE_JOB_PATH_RE = re.compile(
    r"^/about/careers/applications/jobs/results/\d{6,}-[a-z0-9-]+$",
    re.IGNORECASE,
)


def _looks_like_google_job_url(full_url: str) -> bool:
    parsed = urlparse(full_url)
    if "google.com" not in parsed.netloc.lower():
        return False
    return bool(GOOGLE_JOB_PATH_RE.match(parsed.path))


def _normalize_google_job_href(careers_url: str, href: str) -> str:
    raw = (href or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        return raw

    cleaned = raw.lstrip("./")
    if cleaned.startswith("jobs/results/"):
        return urljoin(careers_url, f"/about/careers/applications/{cleaned}")
    return urljoin(careers_url, raw)


def fetch_google_jobs_from_page(careers_url: str, timeout: int = 30) -> list[dict] | None:
    """
    Extract Google job links from the careers search results page HTML.
    Returns None when URL is not a supported Google careers results page.
    """
    parsed = urlparse(careers_url)
    host = parsed.netloc.lower()
    if "google.com" not in host or "/about/careers/applications/jobs/results" not in parsed.path:
        return None

    html = fetch_html(careers_url, timeout=timeout)
    if not html:
        return None

    soup = BeautifulSoup(html, "lxml")
    jobs: list[dict] = []
    seen: set[str] = set()

    for a_tag in soup.find_all("a", href=True):
        href = (a_tag.get("href") or "").strip()
        if not href:
            continue

        full_url = _normalize_google_job_href(careers_url, href)
        if not _looks_like_google_job_url(full_url):
            continue
        if full_url in seen:
            continue

        aria = _to_text(a_tag.get("aria-label"))
        title = ""
        if aria.lower().startswith("learn more about "):
            title = aria[len("learn more about ") :].strip()
        elif aria:
            title = aria

        if not title:
            text = a_tag.get_text(" ", strip=True)
            if text and text.lower() != "learn more":
                title = text

        if not title:
            slug_match = re.search(r"/results/\d{6,}-([a-z0-9-]+)$", urlparse(full_url).path, re.IGNORECASE)
            if slug_match:
                title = slug_match.group(1).replace("-", " ").strip().title()

        if not title:
            continue

        seen.add(full_url)
        jobs.append({"title": title[:200], "url": full_url})

    return jobs


# ===================================================================
# Fetching — job-board APIs (Greenhouse, Ashby, Lever, Oracle HCM)
# ===================================================================
# A target whose URL is one of these public job-board APIs is read with a
# dedicated reader: clean titles, location data for the US filter, and no
# browser. Readers return None when the request fails; the target is then
# skipped for this run (no fallback that could return differently-shaped
# URLs and re-alert old jobs).
def _get_json(url: str, params=None, timeout: int = 60):
    try:
        resp = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        log.warning(f"  [api] Failed to fetch {url}: {exc}")
        return None


def _query_values(query: dict, *names: str) -> list[str]:
    return [v for name in names for v in query.get(name, []) if v]


def _posted_since(job: dict, since: datetime) -> bool:
    """Whether this posting is known to have gone up at or after since (an aware time)."""
    try:
        return datetime.fromisoformat(str(job.get("posted"))) >= since
    except (TypeError, ValueError):
        return False


def fetch_greenhouse_api_jobs(url: str, get_json=None) -> list[dict] | None:
    """https://boards-api.greenhouse.io/v1/boards/<board>/jobs[?departments[]=<id or name>&offices[]=...]"""
    get_json = get_json or _get_json
    parsed = urlparse(url)
    match = re.match(r"^/v1/boards/([^/]+)/jobs/?$", parsed.path)
    if not match:
        log.warning(f"  [greenhouse] Unrecognised board URL: {url}")
        return None
    query = parse_qs(parsed.query)
    want_departments = {v.lower() for v in _query_values(query, "departments[]", "departments", "department")}
    want_offices = {v.lower() for v in _query_values(query, "offices[]", "offices", "office")}
    params = {"content": "true"} if (want_departments or want_offices) else None
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{match.group(1)}/jobs", params)
    postings = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(postings, list):
        return None

    def matches(post, key, wanted):
        if not wanted:
            return True
        return any(str(d.get("id")).lower() in wanted or str(d.get("name", "")).lower() in wanted
                   for d in post.get(key) or [] if isinstance(d, dict))

    jobs = []
    for post in postings:
        if not isinstance(post, dict) or not post.get("title") or not post.get("absolute_url"):
            continue
        if not matches(post, "departments", want_departments) or not matches(post, "offices", want_offices):
            continue
        job = {
            "title": _to_text(post["title"])[:200],
            "url": _to_text(post["absolute_url"]),
            "location": _to_text((post.get("location") or {}).get("name")),
        }
        if _posted_at(post.get("first_published")):
            job["posted"] = _posted_at(post.get("first_published"))
        internal = post.get("internal_job_id")
        if isinstance(internal, (int, str)) and not isinstance(internal, bool) and str(internal).isdigit():
            # The same for every posting of one job, on any of the company's boards.
            job[GREENHOUSE_JOB_KEY] = str(internal)
        jobs.append(job)
    return _dedupe_jobs(jobs)


def fetch_ashby_api_jobs(url: str, get_json=None, post=None) -> list[dict] | None:
    """https://api.ashbyhq.com/posting-api/job-board/<board>[?department=<name>&team=<name>]; a board
    whose posting API is off ("not found") is read from its page (boards/ashby.py; not with those filters).
    post: boards/ashby.py's, for tests."""
    # (your entry's: one that tells this reader each answer's status, logs a failure, and waits 60 s as _get_json does)
    get_json = get_json or _board_get_json(None, {}, timeout=60, log_failures=True)
    parsed = urlparse(url)
    match = re.match(r"^/posting-api/job-board/([^/]+)/?$", parsed.path)
    if not match:
        log.warning(f"  [ashby] Unrecognised board URL: {url}")
        return None
    query = parse_qs(parsed.query)
    want_departments = {v.lower() for v in _query_values(query, "department")}
    want_teams = {v.lower() for v in _query_values(query, "team")}
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{match.group(1)}")
    postings = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(postings, list):
        # ("not found": the company may have turned the posting API off; its page may still list its jobs)
        if getattr(get_json, "last_status", None) == 404 and not want_departments and not want_teams:
            jobs = ashby.read_page(unquote(match.group(1)), post)
            return _dedupe_jobs(jobs) if jobs is not None else None
        return None
    jobs = []
    for post in postings:
        if not isinstance(post, dict) or not post.get("title") or not post.get("jobUrl"):
            continue
        if post.get("isListed") is False:
            continue
        if want_departments and str(post.get("department", "")).lower() not in want_departments:
            continue
        if want_teams and str(post.get("team", "")).lower() not in want_teams:
            continue
        places = [post.get("location")] + [
            loc.get("location") for loc in post.get("secondaryLocations") or [] if isinstance(loc, dict)
        ]
        countries = [
            _to_text(((loc.get("address") or {}).get("postalAddress") or {}).get("addressCountry"))
            for loc in [post] + [l for l in post.get("secondaryLocations") or [] if isinstance(l, dict)]
        ]
        job = {
            "title": _to_text(post["title"])[:200],
            "url": _to_text(post["jobUrl"]),
            "location": "; ".join(_to_text(p) for p in places if _to_text(p)),
            # Only trust countries when every location has one; otherwise the text decides.
            "countries": countries if all(countries) else [],
        }
        if _posted_at(post.get("publishedAt")):
            job["posted"] = _posted_at(post.get("publishedAt"))
        jobs.append(job)
    return _dedupe_jobs(jobs)


def fetch_lever_api_jobs(url: str, get_json=None) -> list[dict] | None:
    """https://api.lever.co/v0/postings/<company>[?location=...&department=...&team=...&commitment=...]
    (or api.eu.lever.co for Lever's European boards)"""
    get_json = get_json or _get_json
    parsed = urlparse(url)
    match = re.match(r"^/v0/postings/([^/]+)/?$", parsed.path)
    if not match:
        log.warning(f"  [lever] Unrecognised postings URL: {url}")
        return None
    params = [(k, v) for k, vs in parse_qs(parsed.query).items() if k != "mode" for v in vs]
    params.append(("mode", "json"))
    host = "api.eu.lever.co" if parsed.netloc.lower() == "api.eu.lever.co" else "api.lever.co"
    data = get_json(f"https://{host}/v0/postings/{match.group(1)}", params)
    if not isinstance(data, list):
        return None
    jobs = []
    for post in data:
        if not isinstance(post, dict) or not post.get("text") or not post.get("hostedUrl"):
            continue
        categories = post.get("categories") or {}
        places = categories.get("allLocations") or [categories.get("location")]
        job = {
            "title": _to_text(post["text"])[:200],
            "url": _to_text(post["hostedUrl"]),
            "location": "; ".join(_to_text(p) for p in places if _to_text(p)),
            "countries": [_to_text(post.get("country"))] if _to_text(post.get("country")) else [],
        }
        if _posted_at(post.get("createdAt")):
            job["posted"] = _posted_at(post.get("createdAt"))
        jobs.append(job)
    return _dedupe_jobs(jobs)


def fetch_smartrecruiters_jobs(url: str, get_json=None) -> list[dict] | None:
    """https://api.smartrecruiters.com/v1/companies/<company id>/postings: the company's newest US
    postings (100 per request, newest first). Further pages only while a whole page went up in the
    last SMARTRECRUITERS_RECENT_DAYS days, at most SMARTRECRUITERS_MAX_PAGES."""
    get_json = get_json or (lambda u, params=None: _get_json(u, params))
    match = re.match(r"^/v1/companies/([^/]+)/postings/?$", urlparse(url).path)
    if not match:
        log.warning(f"  [smartrecruiters] Unrecognised postings URL: {url}")
        return None
    recent = datetime.now(timezone.utc) - timedelta(days=SMARTRECRUITERS_RECENT_DAYS)
    jobs: list[dict] = []
    for page in range(SMARTRECRUITERS_MAX_PAGES):
        data = get_json(f"https://api.smartrecruiters.com/v1/companies/{match.group(1)}/postings",
                        {"country": "us", "limit": 100, "offset": 100 * page})
        postings = data.get("content") if isinstance(data, dict) else None
        if not isinstance(postings, list):
            return None if page == 0 else _dedupe_jobs(jobs)
        batch = []
        for post in postings:
            if not isinstance(post, dict) or not _to_text(post.get("name")) or not _to_text(post.get("id")):
                continue
            company = _to_text((post.get("company") or {}).get("identifier")) or match.group(1)
            place = post.get("location") or {}
            job = {"title": _to_text(post["name"])[:200],
                   "url": f"https://jobs.smartrecruiters.com/{company}/{_to_text(post['id'])}",
                   "location": _to_text(place.get("fullLocation"))
                               or ", ".join(_to_text(place.get(k)) for k in ("city", "region") if _to_text(place.get(k))),
                   "countries": [_to_text(place.get("country")).upper()] if _to_text(place.get("country")) else []}
            if _posted_at(post.get("releasedDate")):
                job["posted"] = _posted_at(post.get("releasedDate"))
            batch.append(job)
        jobs += batch
        if len(postings) < 100 or not batch or not all(_posted_since(j, recent) for j in batch):
            break
    return _dedupe_jobs(jobs)


def fetch_oracle_hcm_jobs(url: str, get_json=None) -> list[dict] | None:
    """https://<host>.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions?...finder=findReqs;siteNumber=<site>,...
    (your entries on Oracle, and the companies' Oracle sites: boards/oracle.py). A posting's countries are those of
    its main place and its other places, so one in India and the US isn't left out as outside the US."""
    get_json = get_json or (lambda u, params=None: _get_json(u, params))
    parsed = urlparse(url)
    site = re.search(r"siteNumber=([^,;&]+)", parsed.query)
    if not site:
        log.warning(f"  [oracle] No siteNumber in the finder of {url}")
        return None
    data = get_json(url)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    jobs = []
    for item in items:
        for req in (item.get("requisitionList") or []) if isinstance(item, dict) else []:
            if not isinstance(req, dict) or not req.get("Title") or not req.get("Id"):
                continue
            others = [o for o in req.get("secondaryLocations") or [] if isinstance(o, dict)]
            countries = [_to_text(c) for c in [req.get("PrimaryLocationCountry")] + [o.get("CountryCode") for o in others]
                         if _to_text(c)]
            job = {
                "title": _to_text(req["Title"])[:200],
                "url": f"https://{parsed.netloc}/hcmUI/CandidateExperience/en/sites/{site.group(1)}/job/{_to_text(req['Id'])}",
                "location": "; ".join(dict.fromkeys(p for p in [_to_text(req.get("PrimaryLocation"))]
                                                    + [_to_text(o.get("Name")) for o in others] if p)),
                "countries": list(dict.fromkeys(countries)),
            }
            if _posted_at(req.get("PostedDate")):
                job["posted"] = _posted_at(req.get("PostedDate"))
            jobs.append(job)
    return _dedupe_jobs(jobs)


def fetch_jibe_jobs(url: str, get_json=None) -> list[dict] | None:
    """https://<host>/api/jobs?...sortBy=posted_date... : an iCIMS Jibe site's newest postings (boards/jibe.py:
    the next pages too for a busy site, or after an outage; a site that can't list newest first in its own order)."""
    # (your entry's: one that tells read_site each answer's status, logs a failure, and waits 60 s as _get_json does)
    get_json = get_json or _board_get_json(None, {}, timeout=60, log_failures=True)
    jobs = jibe.read_site(urlparse(url).netloc.lower(), get_json)
    return None if jobs is None else _dedupe_jobs(jobs)


def fetch_icims_jobs(url: str, get_json=None) -> list[dict] | None:
    """https://<name>.icims.com/jobs/search?ss=1&in_iframe=1 : an iCIMS classic portal, read page by page
    (boards/icims.py), with a new posting's place and date from its own page where its card lacks them."""
    get_json = get_json or _board_get_json(None, {}, timeout=60, log_failures=True)
    jobs = icims.read_portal(urlparse(url).netloc.lower(), lambda u: get_json(u, text=True))
    return None if jobs is None else _dedupe_jobs(jobs)


# Rippling boards being caught up this run (their first check): url -> which jobs need a date (set by run()),
# the seconds spent asking for dates this run (all boards together, at most RIPPLING_DATING_SECONDS), whether
# Rippling stopped answering this run (no more dates asked), and the boards whose dates couldn't all be had
# (not caught up: dated again next run)
_RIPPLING_DATING: dict = {}
_RIPPLING_DATING_SPENT = [0.0]
_RIPPLING_DATING_OFF = [False]
_RIPPLING_DATING_LOCK = threading.Lock()
_RIPPLING_UNDATED: set = set()
_RIPPLING_DATING_FAILED: set = set()  # boards whose job pages answered with an error (two: Rippling's problem)
RIPPLING_DATING_TRIES = 3  # runs a board is dated at its first check before it's caught up anyway
RIPPLING_DATING_SECONDS = 120
RIPPLING_DETAIL_TIMEOUT = 10


def fetch_rippling_jobs(url: str, get_json=None) -> list[dict] | None:
    """https://ats.rippling.com/api/v2/board/<board>/jobs?... : a Rippling board, whole, read at
    api.rippling.com (boards/rippling.py: read_url).
    The list gives no dates: at a board's first check (_RIPPLING_DATING), each posting the email would
    keep gets its own date from its page, so the catch-up can email the recent ones. A page that isn't
    found (the job closed since) leaves that job undated. If a page answers with an error or without a
    date, or the run's time for dates (RIPPLING_DATING_SECONDS, of date requests) is up, the board isn't
    caught up yet (_RIPPLING_UNDATED) and is dated again next run (RIPPLING_DATING_TRIES runs at most);
    if Rippling doesn't answer, throttles, or errs on two boards, no more dates are asked this run."""
    get_json = get_json or (lambda u, params=None, timeout=60: _get_json(u, params, timeout))
    board = rippling.board_of(url)
    data = get_json(rippling.read_url(board)) if board else None
    if not isinstance(data, dict):
        return None
    jobs, pages = rippling.jobs_from(data)
    if pages > rippling.MAX_PAGES:
        log.warning(f"  [rippling] {board}: {pages} pages of jobs, more than the {rippling.MAX_PAGES} read; not read")
        return None  # (not the whole board: a job missing from a part read would be forgotten, then emailed again)
    for page in range(1, pages):
        more = get_json(rippling.read_url(board, page))
        if not isinstance(more, dict):
            return None  # (not the whole board: a job missing from a part read would be forgotten, then emailed again)
        jobs += rippling.jobs_from(more)[0]
    wanted = _RIPPLING_DATING.get(url)
    to_date = [j for j in jobs if wanted and wanted(j)][:rippling.MAX_DATED]
    for n, job in enumerate(to_date):
        if _RIPPLING_DATING_OFF[0] or _RIPPLING_DATING_SPENT[0] >= RIPPLING_DATING_SECONDS:
            _RIPPLING_UNDATED.add(url)
            log.info(f"  [rippling] {board}: dates for {n} of {len(to_date)} roles; the rest next run")
            break
        start = time.monotonic()
        data = get_json(rippling.detail_url(board, job["url"]), timeout=RIPPLING_DETAIL_TIMEOUT)
        with _RIPPLING_DATING_LOCK:
            _RIPPLING_DATING_SPENT[0] += time.monotonic() - start
        status = getattr(get_json, "last_status", None)
        posted = rippling.created_on(data)
        if posted:
            job["posted"] = posted
        elif status != 404:  # (404: the job closed since the list was read; it stays undated)
            with _RIPPLING_DATING_LOCK:
                _RIPPLING_DATING_FAILED.add(url)
                if status is None or status == 429 or len(_RIPPLING_DATING_FAILED) >= 2:
                    _RIPPLING_DATING_OFF[0] = True  # (Rippling isn't answering: no more dates this run, for any board)
            _RIPPLING_UNDATED.add(url)
            log.info(f"  [rippling] {board}: dates for {n} of {len(to_date)} roles (answer: {status or 'none'}); the rest next run")
            break
    return _dedupe_jobs(jobs)


def fetch_gem_jobs(url: str, get_json=None) -> list[dict] | None:
    """https://api.gem.com/job_board/v0/<board>/job_posts/ : a Gem board, whole (boards/gem.py)."""
    get_json = get_json or (lambda u, params=None: _get_json(u, params))
    data = get_json(url)
    if not isinstance(data, list):
        return None
    return _dedupe_jobs(gem.jobs_from(data))


_TESLA_STATE_PATH = "/cua-api/apps/careers/state"
_TESLA_HOSTS = ("www.tesla.com", "tesla.com", "www.tesla.cn")


def is_tesla_careers_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.netloc.lower() in _TESLA_HOSTS and (
        parsed.path.rstrip("/") in ("/careers/search", _TESLA_STATE_PATH)
    )


def fetch_tesla_jobs(url: str) -> list[dict] | None:
    """Every Tesla listing comes from one JSON document behind the careers search page
    (https://www.tesla.com/careers/search/?country=US). The page's country (or site) and
    type parameters are applied here. Tesla's bot protection blocks some networks; that is
    logged and the caller falls back to the page itself."""
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    want_site = (_query_values(query, "site", "country") or [""])[0].upper()  # none: every country
    want_types = {t.lower() for t in _query_values(query, "type")}
    ignored = sorted(set(query) - {"site", "country", "type", "region", "sort"})
    if ignored:
        log.info(f"  [tesla] Only country and type are applied; ignoring {', '.join(ignored)}")
    try:
        resp = requests.get(
            f"https://{parsed.netloc}{_TESLA_STATE_PATH}",
            headers={**HEADERS, "Accept": "application/json", "Referer": f"https://{parsed.netloc}/careers/search/"},
            timeout=60,
        )
        if resp.status_code != 200 or "json" not in resp.headers.get("content-type", ""):
            log.warning(
                f"  [tesla] Tesla's jobs data refused the request (HTTP {resp.status_code}); its bot "
                f"protection blocks some networks."
            )
            return None
        state = resp.json()
    except Exception as exc:
        log.warning(f"  [tesla] Failed to fetch {url}: {exc}")
        return None
    if not isinstance(state, dict) or not isinstance(state.get("listings"), list) or not state["listings"]:
        log.warning("  [tesla] Tesla's jobs data has no listings")  # it always has thousands
        return None
    try:
        return _tesla_jobs_from_state(state, parsed.netloc, want_site, want_types)
    except Exception as exc:
        log.warning(f"  [tesla] Unexpected layout in Tesla's jobs data: {exc!r}")
        return None


def _tesla_jobs_from_state(state: dict, host: str, want_site: str, want_types: set[str]) -> list[dict]:
    def leaf_ids(node, out):
        if isinstance(node, dict):
            for key, value in node.items():
                if key not in ("id", "name"):
                    leaf_ids(value, out)
        elif isinstance(node, list):
            for value in node:
                if isinstance(value, (str, int)):
                    out.add(str(value))
                else:
                    leaf_ids(value, out)

    site_of_location = {}
    for region in state.get("geo") or []:
        for site in (region.get("sites") or []) if isinstance(region, dict) else []:
            ids = set()
            leaf_ids(site, ids)
            for loc_id in ids:
                site_of_location[loc_id] = site.get("id")
    lookup = state.get("lookup") or {}
    locations, types = lookup.get("locations") or {}, lookup.get("types") or {}

    jobs = []
    for row in state["listings"]:
        if not isinstance(row, dict):
            continue
        job_id, title = _to_text(row.get("id")), _to_text(row.get("t"))
        site = site_of_location.get(_to_text(row.get("l")))
        if not job_id or not title or (want_site and site and site != want_site):
            continue  # a location missing from geo is kept; its text decides (us_only)
        type_id = _to_text(row.get("y"))
        if want_types and not want_types & {type_id, str(types.get(type_id, "")).lower()}:
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")  # as in Tesla's own job links
        jobs.append({
            "title": title[:200],
            "url": f"https://{host}/careers/search/job/{slug + '-' if slug else ''}{job_id}",
            "location": _to_text(locations.get(_to_text(row.get("l")))),
            "countries": [site] if site else [],
        })
    return _dedupe_jobs(jobs)


# Sitemap mode: some careers sites (e.g. Citadel) block everything except their
# sitemap. Each job page URL becomes a job; its title and region come from the slug.
_SLUG_WORDS = {
    "c": "C++", "ai": "AI", "ml": "ML", "phd": "PhD", "hpc": "HPC", "sre": "SRE", "ui": "UI", "ux": "UX",
    "api": "API", "gpu": "GPU", "fpga": "FPGA", "asic": "ASIC", "it": "IT", "qa": "QA", "llm": "LLM",
    "etf": "ETF", "fx": "FX", "cto": "CTO", "us": "US", "uk": "UK", "emea": "EMEA", "apac": "APAC",
    "hr": "HR", "bs": "BS", "ms": "MS", "sdet": "SDET", "dmm": "DMM", "cpp": "C++", "ios": "iOS",
}
_SLUG_REGIONS = {
    "europe": "Europe", "asia": "Asia", "emea": "EMEA", "apac": "APAC", "australia": "Australia",
    "uk": "UK", "london": "London", "singapore": "Singapore", "canada": "Canada", "india": "India",
    "hong-kong": "Hong Kong", "dublin": "Dublin", "paris": "Paris", "sydney": "Sydney", "tokyo": "Tokyo",
}


def _job_from_slug_url(url: str) -> dict:
    """Title and region from a job page's slug, e.g. .../quantitative-trader-intern-us-new-york/."""
    tokens = [t for t in urlparse(url).path.rstrip("/").rsplit("/", 1)[-1].lower().split("-") if t]
    if len(tokens) > 1 and re.fullmatch(r"\d", tokens[-1]):
        tokens = tokens[:-1]  # WordPress suffix for duplicate slugs ("...-engineer-2")
    location, countries = "", []
    for i in range(len(tokens) - 1, max(len(tokens) - 5, 0), -1):  # "...-us" or "...-us-new-york"
        city = " ".join(tokens[i + 1:])
        if tokens[i] == "us" and (not city or city in _US_CITIES | {"new york"}):
            location, countries, tokens = (f"{city.title()}, US" if city else "US"), ["US"], tokens[:i]
            break
    else:
        n = next((n for n in (2, 1) if len(tokens) > n and "-".join(tokens[-n:]) in _SLUG_REGIONS), 0)
        if n:
            location, tokens = _SLUG_REGIONS["-".join(tokens[-n:])], tokens[:-n]
            # "...-new-york-london" or "...-us-europe": also in the US, so keep the US part
            # in the location (a location naming any US place is never skipped).
            for k in (3, 2, 1):
                place = " ".join(tokens[-k:])
                if len(tokens) > k and (place == "us" or place in _US_CITIES | {"new york"}):
                    location, tokens = f"{'US' if place == 'us' else place.title()} / {location}", tokens[:-k]
                    break
    title = " ".join(_SLUG_WORDS.get(t, t.capitalize()) for t in tokens if t) or url
    return {"title": title[:200], "url": url, "location": location, "countries": countries}


def fetch_sitemap_jobs(url: str, url_contains: str) -> list[dict] | None:
    """Jobs from a sitemap: every <loc> whose URL contains url_contains (the target's link_selector)."""
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
    except Exception as exc:
        log.warning(f"  [sitemap] Failed to read {url}: {exc}")
        return None
    if root.tag.rsplit("}", 1)[-1] != "urlset":
        # e.g. a sitemap index (a list of sitemaps) or a block page that happens to be XML.
        log.warning(f"  [sitemap] {url} is not a sitemap of pages (<{root.tag.rsplit('}', 1)[-1]}>)")
        return None
    locs = [el.text.strip() for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "loc" and el.text]
    return _dedupe_jobs([_job_from_slug_url(u) for u in locs if not url_contains or url_contains in u])


def fetch_talentbrew_jobs(url: str) -> list[dict] | None:
    """TalentBrew (Radancy) careers sites such as jobs.intuit.com. The search page sorts by
    relevance and ignores sort parameters, but the results endpoint it calls,
    <site>/search-jobs/results?...&SearchResultsModuleName=Search+Results&SortCriteria=1&SortDirection=1,
    sorts by date posted, newest first. It answers JSON whose "results" is the list's HTML."""
    data = _get_json(url)
    if not isinstance(data, dict) or not isinstance(data.get("results"), str):
        return None
    soup = BeautifulSoup(data["results"], "lxml")
    if soup.select_one("#search-results") is None:
        log.warning("  [talentbrew] No result list in the response (is SearchResultsModuleName in the URL?)")
        return None
    jobs = []
    for link in soup.select("#search-results-list a[href*='/job/']"):
        heading = link.find(["h2", "h3"])
        location = (link.find_parent("li") or link).select_one(".job-location, .location")
        jobs.append({
            "title": (heading or link).get_text(" ", strip=True)[:200],
            "url": urljoin(url, link["href"]),
            "location": location.get_text(" ", strip=True) if location else "",
        })
    return _dedupe_jobs(jobs)


# Feeds: new-grad lists that others maintain on GitHub. Each row names its company, so
# a feed covers many startups and mid-size companies in one request.
def _read_simplify_feed(resp, target: dict, max_age_days: float) -> list[dict]:
    """SimplifyJobs' listings.json: [{company_name, title, url, locations, date_posted,
    active, is_visible, category, ...}]. Rows posted in the last max_age_days, in the
    target's "categories" (all if none are given). Inactive rows are returned too, marked
    "listed": False, so they're remembered (and not emailed if Simplify re-activates them)."""
    rows = resp.json()
    if not isinstance(rows, list):
        raise ValueError("expected a list of listings")
    categories = {str(c).lower() for c in target.get("categories") or []}
    cutoff = time.time() - max_age_days * 86400
    jobs = []
    for row in rows:
        if not isinstance(row, dict) or row.get("is_visible") is False:
            continue
        if categories and str(row.get("category", "")).lower() not in categories:
            continue
        # Simplify adds many rows days or weeks after their date_posted, so the window is
        # wide (90 days in config_all.json): a link not seen before is new whatever its date.
        posted = row.get("date_posted")
        if not isinstance(posted, (int, float)) or posted < cutoff:
            continue
        try:
            posted_iso = datetime.fromtimestamp(posted, timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OverflowError, OSError):
            continue  # (a date no time can have: milliseconds, inf, NaN)
        title, url = _to_text(row.get("title")), _to_text(row.get("url"))
        if not title or not url.startswith(("http://", "https://")):
            continue
        locations = [str(loc) for loc in row.get("locations") or [] if loc]
        job = {
            "title": title[:200],
            "url": url,
            "company": _to_text(row.get("company_name"))[:120],
            "location": "; ".join(locations)[:300],
            "posted": posted_iso,  # (the list's date)
        }
        if not row.get("active"):
            job["listed"] = False
        jobs.append(job)
    return jobs


_MD_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_HTML_TAG = re.compile(r"<[^>]+>")


def _md_cell_text(cell: str) -> str:
    return html_lib.unescape(_HTML_TAG.sub(" ", cell)).replace("\\|", "|").strip()


def _read_speedyapply_feed(resp, target: dict, max_age_days: float) -> list[dict]:
    """speedyapply's NEW_GRAD_USA.md tables: | Company | Position | Location | [Salary |]
    Posting | Age |, where Posting links to the job and Age reads like "3d"."""
    jobs = []
    for line in resp.text.splitlines():
        if not line.startswith("|") or "href=" not in line:
            continue
        cells = [c.strip() for c in _MD_CELL_SPLIT.split(line.strip().strip("|"))]
        if len(cells) < 5:
            continue
        age = re.fullmatch(r"(\d+)\s*d", cells[-1])
        links = re.findall(r'href="([^"]+)"', cells[-2])
        if not age or not links or int(age.group(1)) > max_age_days:
            continue
        title = _md_cell_text(cells[1])
        url = html_lib.unescape(links[0]).strip()
        if not title or not url.startswith(("http://", "https://")):
            continue
        jobs.append({
            "title": title[:200],
            "url": url,
            "company": _md_cell_text(cells[0])[:120],
            "location": _md_cell_text(cells[2])[:300],
            # (the list's date: its Age, in days, from today)
            "posted": (datetime.now(timezone.utc) - timedelta(days=int(age.group(1)))).isoformat(timespec="seconds"),
        })
    return jobs


FEED_READERS = {"simplify": _read_simplify_feed, "speedyapply": _read_speedyapply_feed}


_LIST_WORKABLE_LINKS: list[str] = []  # every Workable posting link in the lists read this run (see run())


def fetch_feed_jobs(target: dict) -> list[dict] | None:
    """Postings from a "feed" target, or None if it couldn't be read. Every Workable posting
    link in it, whatever its date or category, is noted in _LIST_WORKABLE_LINKS (newest first)."""
    reader = FEED_READERS.get(str(target.get("format", "")).lower())
    if reader is None:
        log.error(f"  [feed] Unknown feed format {target.get('format')!r}; use one of: {', '.join(FEED_READERS)}")
        return None
    try:
        max_age_days = float(target.get("max_age_days", 7))
    except (TypeError, ValueError):
        max_age_days = 7.0
    try:
        resp = requests.get(target["url"], headers=HEADERS, timeout=60)
        resp.raise_for_status()
        jobs = reader(resp, target, max_age_days)
    except Exception as exc:
        log.warning(f"  [feed] Failed to read {target['url']}: {exc}")
        return None
    links = re.findall(r"https?://apply\.workable\.com/[A-Za-z0-9-]+/j/[0-9A-Fa-f]{10}", getattr(resp, "text", "") or "")
    _LIST_WORKABLE_LINKS.extend(reversed(links) if str(target.get("format", "")).lower() == "simplify" else links)
    listed = sum(1 for j in jobs if j.get("listed", True))
    log.info(f"  [feed] Found {listed} open postings from the last {max_age_days:g} days ({len(jobs) - listed} closed)")
    today = datetime.now().date().isoformat()
    return [{**job, "first_seen": today} for job in _dedupe_jobs(jobs)]


_COMPANY_SUFFIXES = {"inc", "llc", "ltd", "corp", "corporation", "co", "company", "plc", "pbc", "lp", "llp", "gmbh", "and"}


def company_key(name) -> str:
    """A company name reduced for comparison: "JPMorgan Chase & Co." -> "jpmorganchase"."""
    text = unicodedata.normalize("NFKC", str(name or "")).lower().replace("&", " and ")
    words = re.sub(r"[^a-z0-9]+", " ", text).split()
    while len(words) > 1 and words[-1] in _COMPANY_SUFFIXES:
        words.pop()
    return "".join(words)


_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def job_keys(url: str) -> set[tuple]:
    """Numbers that identify a job across different links to it: the Greenhouse job id
    (also in gh_jid=), an Ashby/Lever UUID, a Workday requisition (the company's, on any of
    its sites and either form of their address; "-1" suffix dropped), an Oracle requisition
    (its host's, whatever the language or site in the link), or otherwise a long number in
    the path on the same site."""
    parsed = urlparse(str(url or "").strip().lower())
    host = parsed.netloc.removeprefix("www.")
    query = parse_qs(parsed.query)
    keys: set[tuple] = {("gh", v) for v in query.get("gh_jid", []) if v.isdigit()}
    if host.endswith("greenhouse.io"):
        keys |= {("gh", n) for n in re.findall(r"/jobs/(\d{5,})", parsed.path)}
    if host == "apply.workable.com":
        keys |= {("workable", code) for code in re.findall(r"/j/([0-9a-f]{10})(?=/|$)", parsed.path)}
    if host in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com"):
        # /<company id>/<posting id>[-<title>] or /<company id>/<uuid>
        parts = [p for p in parsed.path.split("/") if p]
        posting = re.match(r"(\d{6,})(?:-|$)", parts[1]) if len(parts) >= 2 else None
        return ({("sr", posting.group(1))} if posting else set()) | {("uuid", u) for u in _UUID_RE.findall(parsed.path)}
    if host.endswith(".ashbyhq.com") or host.endswith(".lever.co"):
        # jobs.ashbyhq.com/<board>/<posting id>, jobs.lever.co/<company>/<posting id>: some
        # boards are named by a company-wide id (Shield AI's), which isn't the posting's.
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and _UUID_RE.fullmatch(parts[1]):
            keys.add(("uuid", parts[1]))
    else:
        keys |= {("uuid", u) for u in _UUID_RE.findall(parsed.path)}
    if oracle.job_number(url):  # (host and requisition number, whatever the language or site in the link; GS and Uber's own links too)
        keys.add(("oracle",) + oracle.job_number(url))
    for key in (jibe.job_key(url), icims.job_key(url), gem.job_key(url)):  # (an iCIMS job by its customer, on any of its sites, or on its portal; a Gem post)
        if key:
            keys.add(key)
    if "myworkday" in host:
        token = parsed.path.rstrip("/").rsplit("_", 1)[-1]
        trimmed = re.fullmatch(r"(.*\d.*?)-\d{1,2}", token)
        token = trimmed.group(1) if trimmed else token
        if re.search(r"\d", token):
            keys.add(("wd", workday.tenant_in(url) or host, token))
    elif not keys:
        keys |= {(host, n) for n in re.findall(r"(?<!\d)\d{7,}(?!\d)", parsed.path)}
    elif not host.endswith("greenhouse.io"):
        # A company site's link with its Greenhouse job id (block.xyz/careers/jobs/N?gh_jid=N, as the lists and the
        # company's Greenhouse board give it) is also the same page's link without it (as an entry reading the site records it).
        keys |= {(host, n) for n in re.findall(r"(?<!\d)\d{7,}(?!\d)", parsed.path) if ("gh", n) in keys}
    return keys


# ===================================================================
# Company job boards found through the feeds (a config entry with "mode": "boards")
# ===================================================================
# The companies in the new-grad feeds mostly post on Greenhouse, Ashby or Lever. Their
# whole boards are checked too (every "every_hours"), each as a target of its own named
# after the company, so roles the feeds never list are found. Boards are fetched in
# parallel (Lever one at a time) with the ETag from the last check, so a board that
# hasn't changed answers "304 Not Modified" with no body.
BOARD_WORKERS = 8
LEVER_WORKERS = 3            # Lever boards are read at most this many at a time,
LEVER_DELAY_SECONDS = 0.5    # each reader pausing this long between boards
BOARD_MISSING_RETRY_HOURS = 24  # a board that answers 404 is tried again a day later
# SmartRecruiters: its public Posting API (api.smartrecruiters.com, no key needed) lists a
# company's postings newest first, 100 per request. Its robots.txt asks bots other than
# LinkedIn's to stay away; you chose to read it anyway, gently: one request per company per
# check (most answered "not modified"), two at a time, paced, sent under the monitor's own
# name, and nothing more this run once it answers "too many requests" or refuses.
SMARTRECRUITERS_WORKERS = 2
# A platform down for everyone (iCIMS from Dec 17, 2026: every Jibe site and portal timing out or answering a
# maintenance page) would make each of its boards wait out its timeout, and the check took 16 minutes instead of 3,
# leaving Workday none of the run: once this many of a platform's boards in a run got no answer, and as many more for
# each that answered, the platform is taken as down and its other boards wait for the next check (fetch_boards). (Not
# "while none answered": one Jibe site still answering, Dec 30, 2026, asked early in a check's new order, kept Jibe's
# outage from being seen, and the check waited out 100 timeouts, 21 minutes.)
BOARD_OUTAGE_AFTER = 10
# A no-answer counts by what it cost the check: a refusal or a timeout whole; another, its share of the check's time
# (its seconds, with its platform's pace, over its platform's readers) over this, at most 1. An iCIMS portal refusing
# the connection in 0.3 s (as since Dec 17, 2026) costs 0.3 / 16 readers, and counts 0.01: its 388 portals, all dead,
# come to 3.6 of the 10 (they'd take 0.8 s each to reach 10), so iCIMS isn't taken as down for them, which would leave
# unread the portals back in a return in waves (still being read, seconds each, when 10 dead ones had already failed).
# A platform failing fast costs a check about 20 seconds a pass (and 20 more for each of its boards that answered).
BOARD_OUTAGE_COST_SECONDS = 2
_TIMEOUT_ERRORS = {"error (ConnectTimeout)", "error (ReadTimeout)", "error (Timeout)"}
BOARD_OUTAGE_PROBE_SECONDS = 30  # (while a platform is taken as down, one of its boards is asked this often)
# Greenhouse refuses a runner that asks too fast: once that rule stopped the Jibe sites' timeouts from slowing the
# check (Dec 21, 2026), its ~1,200 boards went out 5 to 8 a second, not 1.3, and 19 to 170 of them a check were
# refused, the rest of the run's in a block. Its boards get readers of their own, asking at most this many a second
# (1,200 boards: 5 minutes, about as long as the check takes anyway).
GREENHOUSE_WORKERS = 4
GREENHOUSE_PER_SECOND = 4.0
# A board that got no answer or a refusal ("too many requests" too) is asked once more at the end of the check, this
# long after its platform's last such answer (never longer than the check has taken so far), unless its platform is
# still taken as down; asking again, the rule taking a platform as down starts afresh (fetch_boards).
BOARD_RETRY_PAUSE_SECONDS = 60
BOARD_RETRY_WITHIN_MINUTES = 10  # (not after a check that took longer: it waited out an outage's timeouts)
ICIMS_WORKERS = 16          # iCIMS portals (each on its own host, read page by page: up to 150 pages) get readers of their own, alongside the rest
SMARTRECRUITERS_DELAY_SECONDS = 1.0
SMARTRECRUITERS_MAX_PAGES = 3          # more than one page only while a full page is all from the last few days
SMARTRECRUITERS_RECENT_DAYS = 3
_GREENHOUSE_BOARD_HOST = re.compile(r"^(?:job-)?boards(?:\.[a-z]{2,3})?\.greenhouse\.io$")
_BOARD_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_ASHBY_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]*$")


def board_api_url(job_url) -> tuple[str, str] | None:
    """(platform, the board's job-board API URL) for a posting link on Greenhouse, Ashby, Lever,
    SmartRecruiters, Workable, Oracle, Rippling, Gem or an iCIMS Jibe site (or the site's address,
    on Workday), else None (also for a link that isn't a valid URL)."""
    try:
        parsed = urlparse(str(job_url or "").strip())
    except ValueError:  # e.g. "https://[x": one bad row in a list mustn't stop the run
        return None
    host = parsed.netloc.lower().removeprefix("www.")
    parts = [p for p in parsed.path.split("/") if p]
    if _GREENHOUSE_BOARD_HOST.match(host):  # incl. job-boards.eu.greenhouse.io: same API
        slug = (parse_qs(parsed.query).get("for") or [""])[0] if parts[:1] == ["embed"] else (parts[:1] or [""])[0]
        platform, api, slug = "greenhouse", "https://boards-api.greenhouse.io/v1/boards/{}/jobs", slug.lower()
    elif host == "jobs.ashbyhq.com":
        # (a board's name can have spaces: jobs.ashbyhq.com/Alpaca%20Research, Flock Safety, The Browser Company...)
        name = unquote((parts[:1] or [""])[0]).strip()
        if not _ASHBY_NAME.match(name):
            return None
        return "ashby", "https://api.ashbyhq.com/posting-api/job-board/" + quote(name, safe="")
    elif host in ("jobs.lever.co", "jobs.eu.lever.co"):
        # (the company's name as written: Lever's API has wanted its exact case since Dec 2026, Nomagic not nomagic)
        api_host = "api.eu.lever.co" if host == "jobs.eu.lever.co" else "api.lever.co"
        platform, api, slug = "lever", f"https://{api_host}/v0/postings/{{}}", (parts[:1] or [""])[0]
    elif host in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com") \
            and (parts[:1] or [""])[0].lower() not in ("external-referrals",):
        # jobs.smartrecruiters.com/<company id>/<posting id>-<title>: the id keeps its case and digits (AECOM2).
        platform, api, slug = "smartrecruiters", "https://api.smartrecruiters.com/v1/companies/{}/postings", (parts[:1] or [""])[0]
    elif host == "apply.workable.com" and (parts[:1] or [""])[0].lower() not in ("j", "api"):
        # apply.workable.com/<account>/j/<code>: the board is the account (read through Workable's job file: boards/workable.py).
        platform, api, slug = "workable", "https://apply.workable.com/{}/", (parts[:1] or [""])[0].lower()
    elif host.endswith((".myworkdayjobs.com", ".myworkdaysite.com")):
        site = workday.site_of(job_url)  # (the company's Workday site: host and site path, any locale; boards/workday.py)
        return ("workday", site) if site else None
    elif oracle.is_host(host):
        site = oracle.site_of(job_url)  # (the company's Oracle site: host and site number; boards/oracle.py)
        return ("oracle", oracle.api_url(*site)) if site else None
    elif host == rippling.HOST:
        board = rippling.board_of(job_url)  # (boards/rippling.py)
        return ("rippling", rippling.api_url(board)) if board else None
    elif host == gem.HOST:
        board = gem.board_of(job_url)  # (boards/gem.py)
        return ("gem", gem.api_url(board)) if board else None
    elif jibe.site_of(job_url):
        return "jibe", jibe.api_url(jibe.site_of(job_url))  # (an iCIMS Jibe site, on any domain: boards/jibe.py)
    elif icims.portal_of(job_url):
        return "icims", icims.api_url(icims.portal_of(job_url))  # (an iCIMS classic portal: boards/icims.py)
    else:
        return None
    return (platform, api.format(slug)) if _BOARD_SLUG.match(slug) else None


def _url_key(url) -> str:
    """A URL without its query, for comparing board URLs: "https://host/path", lower-case."""
    parsed = urlparse(str(url or "").strip().lower())
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"


def _registry_key(board_url: str) -> str:
    """A board's key in the registry: a Workday or Oracle site's site_key (one host can have
    several sites, and a Workday site two forms of address), else its _url_key."""
    platform = _board_platform(board_url)
    if platform == "workday":
        return workday.site_key(board_url)
    if platform == "oracle":
        return oracle.site_key(board_url)
    return _url_key(board_url)


def _board_page(api_url: str) -> str:
    """The job-board page people visit, for a board's API URL."""
    parts = urlparse(api_url).path.rstrip("/").split("/")
    host = urlparse(api_url).netloc
    if host.endswith("greenhouse.io"):
        return f"https://job-boards.greenhouse.io/{parts[-2]}"
    if host.endswith("ashbyhq.com"):
        return f"https://jobs.ashbyhq.com/{parts[-1]}"
    if host == "apply.workable.com" or _board_platform(api_url) == "workday":
        return api_url
    if _board_platform(api_url) == "oracle":
        return oracle.page_url(api_url)
    if _board_platform(api_url) == "jibe":
        return jibe.page_url(api_url)
    if _board_platform(api_url) == "icims":
        return icims.page_url(api_url)
    if _board_platform(api_url) == "rippling":
        return rippling.page_url(api_url)
    if _board_platform(api_url) == "gem":
        return gem.page_url(api_url)
    if host == "api.smartrecruiters.com":
        return f"https://careers.smartrecruiters.com/{parts[-2]}"
    return f"https://{'jobs.eu.lever.co' if host == 'api.eu.lever.co' else 'jobs.lever.co'}/{parts[-1]}"


def _board_platform(api_url: str) -> str:
    """"greenhouse", "ashby", "lever", "workable", "smartrecruiters", "workday" or "oracle" for a board's URL; "unknown"
    for anything else (e.g. a registry entry from a newer version), which plan_boards then leaves out."""
    host = urlparse(api_url).netloc
    if host.endswith((".myworkdayjobs.com", ".myworkdaysite.com")):
        return "workday"
    if oracle.is_api_url(api_url):
        return "oracle"
    if jibe.is_api_url(api_url):
        return "jibe"
    if icims.is_api_url(api_url):
        return "icims"
    if rippling.is_api_url(api_url):
        return "rippling"
    if gem.is_api_url(api_url):
        return "gem"
    if host.endswith("greenhouse.io"):
        return "greenhouse"
    if host.endswith("ashbyhq.com"):
        return "ashby"
    if host == "apply.workable.com":
        return "workable"
    if host == "api.smartrecruiters.com":
        return "smartrecruiters"
    return "lever" if host in ("api.lever.co", "api.eu.lever.co") else "unknown"


def grow_board_registry(known: dict, links, via: str, today: str, missing: dict | None = None, state: dict | None = None) -> int:
    """Add the boards these (link, company) pairs point to, if new. known maps a board's
    _url_key (a Workday site's workday.site_key, the same for both forms of its address) to
    {"url", "name", "added", "via"}; a board, once in, stays. Returns how many were added.
    A Lever board that wasn't found at its last try (missing: {url: when}) and that a link names
    in another case is read under the link's case from then on (Lever's API wants the exact case,
    and boards were once noted in lower case), with the postings it recorded (state)."""
    names: dict[str, Counter] = {}
    urls: dict[str, str] = {}
    codes: dict[str, list] = {}
    for link, company in links:
        board = board_api_url(link)
        if not board:
            continue
        key = _registry_key(board[1])
        if board[0] == "workable":
            code = workable.job_code(link)
            if code and code not in codes.setdefault(key, []):
                codes[key].append(code)
        if key in known:
            old = known[key].get("url") if isinstance(known[key], dict) else None
            if board[0] == "lever" and missing and old in missing and old != board[1] and str(old).lower() == board[1].lower():
                known[key]["url"] = board[1]
                missing.pop(old, None)  # (asked again now)
                if state is not None and isinstance(state.get(old), list) and board[1] not in state:
                    # (its records move with it: what it lists that they lack is new, posted while it wasn't found)
                    state[board[1]] = state.pop(old)
                else:  # (none: its next check is a first one, which emails the roles from the last catch_up_days)
                    known[key].pop("caught_up", None)
                log.info(f"  [boards] {known[key].get('name') or key}: its Lever board is read as {board[1]} now")
            continue
        urls.setdefault(key, board[1])
        names.setdefault(key, Counter())
        if str(company or "").strip():
            names[key][str(company).strip()] += 1
    for key in sorted(urls):
        slug = workday.tenant_of(urls[key]) if _board_platform(urls[key]) == "workday" else \
            urlparse(urls[key]).netloc.split(".")[0] if _board_platform(urls[key]) == "oracle" else \
            urlparse(urls[key]).netloc if _board_platform(urls[key]) in ("jibe", "icims") else \
            (rippling.board_of(urls[key]) or gem.board_of(urls[key]) or "") if _board_platform(urls[key]) in ("rippling", "gem") else \
            urls[key].rstrip("/").split("/")[-2 if "greenhouse" in key else -1]
        name = names[key].most_common(1)[0][0] if names[key] else slug
        known[key] = {"url": urls[key], "name": name, "added": today, "via": via}
    workable.remember_codes(known, codes)
    return len(urls)


def read_company_list(item: dict, etags: dict, read_at: dict | None = None) -> list[tuple] | None:
    """(link, company) pairs from a list used only to find companies (SimplifyJobs'
    listings.json format), or None if it hasn't changed since the last read (or failed). read_at:
    {url: when it last answered} (unchanged counts), for sources.py."""
    url = item.get("url")
    outcome: dict = {}
    data = _board_get_json(etags.get(url), outcome)(url, timeout=120)
    if read_at is not None and (outcome.get("status") == 304 or isinstance(data, list)):
        read_at[url] = datetime.now().isoformat(timespec="seconds")
    if outcome.get("status") == 304:
        return None
    if not isinstance(data, list):
        log.warning(f"  [boards] Could not read {item.get('name') or url} ({outcome.get('status')})")
        return None
    etags[url] = outcome.get("etag")
    # (listings.json adds new rows at the end: newest first, so the newest job codes are kept)
    return [(row.get("url"), row.get("company_name")) for row in reversed(data) if isinstance(row, dict)]


def _board_get_json(etag: str | None, outcome: dict, user_agent: str | None = None, timeout: int = 30,
                    log_failures: bool = False):
    """A _get_json for one board: sends its saved ETag with the first request (the first page's) and
    notes that request's HTTP status (a later page's "not found" isn't the board's: the reader
    decides what a page it couldn't read means), the first page's ETag, and "throttled" on 429 or
    403 to any request. With log_failures (one of your entries), a request that fails is logged, as
    _get_json does."""
    base = {**HEADERS, "User-Agent": user_agent} if user_agent else HEADERS
    default_timeout = timeout

    def get(url, params=None, timeout=default_timeout, text=False):
        first = "status" not in outcome
        headers = {**base, "If-None-Match": etag} if etag and first else base
        get.last_status = None  # (this request's status, for a reader that needs it: boards/jibe.py)
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=timeout)
        except Exception as exc:
            outcome.setdefault("status", f"error ({exc.__class__.__name__})")
            if log_failures:
                log.warning(f"  [api] Failed to fetch {url}: {exc}")
            return None
        get.last_status = resp.status_code
        outcome.setdefault("status", resp.status_code)
        if resp.status_code in (403, 429):
            outcome["throttled"] = True
            outcome.setdefault("retry_after", resp.headers.get("Retry-After"))  # (logged: how long a refusal asks to wait)
        if resp.status_code != 200:
            if log_failures:
                log.warning(f"  [api] Failed to fetch {url}: HTTP {resp.status_code}")
            return None
        outcome.setdefault("etag", resp.headers.get("ETag") or resp.headers.get("etag"))
        if text:  # (a page, not JSON: an iCIMS portal's)
            return resp.text
        try:
            return resp.json()
        except ValueError:
            if first:
                outcome["status"] = "error (not JSON)"
            return None
    return get


class _Pacer:
    """Spaces the requests of several threads at least `interval` seconds apart: each caller waits for its own turn."""

    def __init__(self, interval: float, clock=None, sleep=None):
        self.interval, self.clock, self.sleep = interval, clock or time.monotonic, sleep or time.sleep
        self.lock = threading.Lock()
        self.next_at = None

    def wait(self) -> None:
        with self.lock:
            now = self.clock()
            at = now if self.next_at is None else max(now, self.next_at)
            self.next_at = at + self.interval
        if at > now:
            self.sleep(at - now)


# (requests' errors for a server that couldn't be reached or didn't answer in time)
_UNREACHABLE_ERRORS = {"ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout", "SSLError", "ProxyError",
                       "ChunkedEncodingError"}


def _unreachable(status) -> bool:
    """Whether a board's answer says its platform couldn't be reached: no connection, a timeout, a server error.
    Not a refusal, a page that isn't the API's or an error reading it: those may be a change in how it's read."""
    return (isinstance(status, int) and status >= 500) or \
        (isinstance(status, str) and status.startswith("error (") and status[len("error ("):-1] in _UNREACHABLE_ERRORS)


def _board_order(boards: list[dict]) -> list[dict]:
    """The boards to check in a new order each time (fetch_boards asks them in their order). A platform taken as
    down is then asked through other boards each check (those asked before it was, and the one seeing if it's
    back), so whichever of its sites come back first (iCIMS said, Dec 2026, it would bring its customers back in
    waves) are tried soon, not once the same first few in name order are back; and SmartRecruiters, refusing
    partway, leaves other boards unread each time."""
    return random.sample(boards, len(boards))


def fetch_boards(boards: list[dict], etags: dict, unreachable: set | None = None) -> dict[str, tuple]:
    """Fetch these boards, in their order. Returns {url: (status, jobs, etag)}, status being "ok" (jobs is
    the list), "unchanged" (304), "missing" (404) or "failed". Lever and SmartRecruiters boards
    are read by a few paced readers, Greenhouse boards by readers of their own asking at most
    GREENHOUSE_PER_SECOND a second, and iCIMS portals (many pages each) by readers of their own,
    alongside the rest; SmartRecruiters reading stops for this run at its first
    "429 Too Many Requests" or "403" (the rest are "failed", so they're read next time).

    A platform BOARD_OUTAGE_AFTER of whose boards this run got no answer (no response, a server
    error, a page that isn't the API's, a refusal), and as many more for each that answered (10 with
    none answering, 20 with one: a site or two still up don't hide an outage), is taken as down: its
    other boards are "failed" without being asked, so an outage doesn't eat the run. A no-answer counts
    by what it cost (BOARD_OUTAGE_COST_SECONDS): a refusal or a timeout whole, a connection refused at
    once next to nothing (asking the rest costs little either, and portals back in a return in waves,
    slower to read, would be left). One is still asked every BOARD_OUTAGE_PROBE_SECONDS, and if
    it answers, its boards not asked are asked after all, until BOARD_OUTAGE_AFTER more no-answers
    take it as down again; a paced platform's readers have already left theirs, so those are asked
    at the end, as below (a few seconds of server errors at the start of a check don't skip a whole
    platform). "Too
    many requests" isn't "no answer" there: the platform is up, asked too fast. Nor is "not found"
    either way: a board gone says nothing of its platform.

    Then the boards that got no answer or a refusal ("too many requests" too), and those not asked
    while their platform was down, are asked once more, BOARD_RETRY_PAUSE_SECONDS after their
    platform's last such answer (never longer than the check has taken so far). Not a platform still
    down: one whose readers left all its boards unasked at once (paced readers do) is asked once
    first, and if it answers, its boards are asked again. Asking again, the rule starts afresh, "too
    many requests" counting as no answer (a whole one): a platform BOARD_OUTAGE_AFTER of whose boards
    asked again get none (or as many more for each that answers) is taken as down again, and the rest
    wait for the next check. Nothing is asked again after a
    check that took over BOARD_RETRY_WITHIN_MINUTES (it waited out an outage's timeouts). Why boards
    couldn't be read is logged, by platform and answer.

    unreachable, if given, gets the boards not read because their platform couldn't be reached: no connection, a
    timeout or a server error (_unreachable); and those not asked while it was taken as down, if at least half of its
    boards asked that failed couldn't reach it (not when it was refusing, or answering with pages that aren't its
    API's: those may be a change in how it's read). sources.alarms says when a platform looks down itself."""
    started = time.monotonic()
    throttled: set = set()
    lock = threading.Lock()
    unanswered: dict[str, float] = {}  # platform -> its boards that got no answer this run (pass), each by its cost
    no_answers = Counter()             # platform -> those boards (logged)
    answered = Counter()               # platform -> its boards that answered this run (pass)
    down: dict[str, int] = {}        # platforms taken as down this run -> their boards not asked
    probed: dict[str, float] = {}    # platforms taken as down -> when one of their boards was last let through to see
    why: dict[str, object] = {}      # board -> the answer it got, while it couldn't be read
    not_asked: dict[str, dict] = {}  # boards not asked while their platform was taken as down
    last_refused: dict[str, float] = {}  # platform -> when one of its boards last got no answer or a refusal
    waits: dict[str, object] = {}    # platform -> the first Retry-After a refusal of it came with (logged)
    asking_again = [False]
    pacers = {"greenhouse": _Pacer(1 / GREENHOUSE_PER_SECOND)} if GREENHOUSE_PER_SECOND else {}

    def no_answer(status) -> bool:
        return status is None or isinstance(status, str) or (isinstance(status, int) and (status >= 500 or status == 403))

    def to_ask_again(status) -> bool:
        return no_answer(status) or status == 429

    def is_down(platform) -> bool:
        """Whether to leave this board of the platform unasked (taken as down, and not its turn to see if it's back)."""
        with lock:
            if platform not in down:
                return False
            if time.monotonic() - probed[platform] >= BOARD_OUTAGE_PROBE_SECONDS:
                probed[platform] = time.monotonic()
                return False
            down[platform] += 1
            return True

    def skip(board) -> tuple:
        with lock:
            not_asked[board["url"]] = board
        return "failed", None, None

    def one(board, asked_to=False):
        """(asked_to: is_down already said to read it)"""
        platform = _board_platform(board["url"])
        if not asked_to and is_down(platform):
            return skip(board)
        began = time.monotonic()
        if platform in pacers:
            pacers[platform].wait()
        result = read(board, platform)
        # (its share of the check's time: with its wait for its pace and its reader's after, over its platform's readers)
        readers, after = paced.get(platform, (BOARD_WORKERS, 0))
        cost = (time.monotonic() - began + after) / max(1, readers)
        status = result[3]
        with lock:
            not_asked.pop(board["url"], None)
            if result[0] == "missing":  # (a board gone says nothing of its platform: a Jibe site's "not found" can be its
                why.pop(board["url"], None)  # company's own server; one answering it, Dec 22, 2026, kept Jibe's outage from
                return result[:3]            # being seen, and the check waited out 23 minutes of its timeouts)
            if result[0] != "failed":
                why.pop(board["url"], None)
                answered[platform] += 1
                if platform in down:
                    log.info(f"  [boards] {_platform_label(board['url'])} answers again; its boards not asked are asked after all "
                             "(a paced platform's at the end of the check).")
                    del down[platform]
                    # (10 more no-answers before it's taken as down again, not those that came in while it was)
                    unanswered[platform] = min(unanswered.get(platform, 0), BOARD_OUTAGE_AFTER * answered[platform])
                return result[:3]
            why[board["url"]] = status
            if to_ask_again(status):
                last_refused[platform] = time.monotonic()
                if result[4] is not None:
                    waits.setdefault(platform, result[4])
            if no_answer(status) or asking_again[0] and status == 429:
                no_answers[platform] += 1
                unanswered[platform] = unanswered.get(platform, 0) + (
                    1 if status in (403, 429) or status in _TIMEOUT_ERRORS or BOARD_OUTAGE_COST_SECONDS <= 0
                    else min(1.0, cost / BOARD_OUTAGE_COST_SECONDS))
                if unanswered[platform] >= BOARD_OUTAGE_AFTER * (1 + answered[platform]) and platform not in down:
                    down[platform] = 0
                    probed[platform] = time.monotonic()
                    log.warning(f"  [boards] {_platform_label(board['url'])}: "
                                + (f"{no_answers[platform]} boards " if answered[platform] else f"the first {no_answers[platform]} boards ")
                                + f"{'asked again' if asking_again[0] else 'read this run'} got no answer"
                                + (f" and {answered[platform]} answered" if answered[platform] else "")
                                + f" (last: {status}); taken as down, its other boards wait for the next check.")
        return result[:3]

    def read(board, platform):
        outcome: dict = {}
        try:
            get_json = _board_get_json(etags.get(board["url"]), outcome,
                                       MONITOR_USER_AGENT if platform == "smartrecruiters" else None)
            jobs = job_board_api_reader(board["url"])[1](board["url"], get_json=get_json)
        except Exception as exc:
            jobs, outcome["status"] = None, f"error ({exc.__class__.__name__})"
        if outcome.get("throttled") and platform == "smartrecruiters":
            throttled.add(platform)
        status, wait = outcome.get("status"), outcome.get("retry_after")
        if status == 304:
            return "unchanged", None, None, status, wait
        if status == 404 and jobs is None:  # (an Ashby board whose posting API is off is read from its page: boards/ashby.py)
            return "missing", None, None, status, wait
        if jobs is None:
            log.debug(f"  [boards] {board['name']}: {status}")
            return "failed", None, None, status, wait
        return "ok", jobs, outcome.get("etag"), status, wait

    paced = {"lever": (LEVER_WORKERS, LEVER_DELAY_SECONDS), "smartrecruiters": (SMARTRECRUITERS_WORKERS, SMARTRECRUITERS_DELAY_SECONDS),
             "icims": (ICIMS_WORKERS, 0), "greenhouse": (GREENHOUSE_WORKERS, 0)}
    results: dict[str, tuple] = {}

    def paced_reader(platform, queue, delay):
        """Reads the platform's boards in turn with its other readers, each taking the next one waiting (an iCIMS
        portal can be 150 pages), and waiting delay seconds between its own."""
        first = True
        while True:
            with lock:
                if not queue:
                    return
                board = queue.pop(0)
            if platform in throttled:
                results[board["url"]] = ("failed", None, None)
                continue
            if is_down(platform):  # (no wait for a board not asked)
                results[board["url"]] = skip(board)
                continue
            if not first and delay:
                time.sleep(delay)
            first = False
            results[board["url"]] = one(board, asked_to=True)

    def read_all(batch):
        others = [b for b in batch if _board_platform(b["url"]) not in paced]
        # (two pools: the paced readers' threads, idle once their platform is done or taken as down, aren't lent to the
        # rest, which stay at BOARD_WORKERS at a time; with iCIMS down in Dec 2026, 16 idle threads more on Greenhouse
        # left 193 of its boards unread)
        with ThreadPoolExecutor(max_workers=max(1, sum(w for w, _ in paced.values()))) as paced_pool, \
                ThreadPoolExecutor(max_workers=BOARD_WORKERS) as pool:
            readers = [paced_pool.submit(paced_reader, platform, queue, delay)
                       for platform, (workers, delay) in paced.items()
                       for queue in [[b for b in batch if _board_platform(b["url"]) == platform]]
                       for _ in range(workers if queue else 0)]
            for board, result in zip(others, pool.map(one, others)):
                results[board["url"]] = result
            for done in readers:
                done.result()

    read_all(boards)
    if throttled:
        log.warning(f"  [boards] SmartRecruiters answered \"too many requests\" or refused; the rest of its "
                    f"boards wait for the next check.")

    # A check that took this long waited out an outage's timeouts: nothing more, the run needs the rest (Workday's).
    taken = (time.monotonic() - started) / 60
    # A platform still taken as down, not asked since (its paced readers left all its boards at once, with none left to
    # see if it's back: a few seconds of errors at the start of a check would skip Greenhouse for the hour): one of its
    # boards is asked now.
    probes = []
    for platform in [] if taken > BOARD_RETRY_WITHIN_MINUTES else list(down):
        if time.monotonic() - probed[platform] >= BOARD_OUTAGE_PROBE_SECONDS:
            board = next((b for u, b in not_asked.items() if _board_platform(u) == platform), None)
            if board:
                probes.append(board)
    if probes:
        with ThreadPoolExecutor(max_workers=len(probes)) as pool:
            for board, result in zip(probes, pool.map(lambda b: one(b, asked_to=True), probes)):
                results[board["url"]] = result

    # Once more, the boards that got no answer or a refusal (Greenhouse refusing a block of them) and those not asked
    # while their platform was down, if it answered again.
    again = [b for b in boards if results.get(b["url"], ("failed",))[0] == "failed"
             and _board_platform(b["url"]) not in down and _board_platform(b["url"]) not in throttled
             and (b["url"] in not_asked or (b["url"] in why and to_ask_again(why[b["url"]])))]
    again.sort(key=lambda b: b["url"] not in not_asked)  # (those not asked yet first: the others had their turn)
    if again and taken > BOARD_RETRY_WITHIN_MINUTES:
        log.info(f"  [boards] {len(again)} board(s) got no answer or a refusal; not asked again: the check took "
                 f"{taken:.0f} minutes (more than {BOARD_RETRY_WITHIN_MINUTES}), the run needs the rest.")
        again = []
    if again:
        platforms = {_board_platform(b["url"]) for b in again}
        latest = max((last_refused[p] for p in platforms if p in last_refused), default=None)
        now = time.monotonic()
        wait = 0 if latest is None else min(latest + BOARD_RETRY_PAUSE_SECONDS - now, now - started)
        log.info(f"  [boards] {len(again)} board(s) got no answer or a refusal, or weren't asked; asked again"
                 f"{f' in {wait:.0f} s' if wait >= 1 else ''}.")
        if wait > 0:
            time.sleep(wait)
        with lock:  # (asking again, the outage rule starts afresh for these platforms)
            asking_again[0] = True
            for platform in platforms:
                answered.pop(platform, None)
                unanswered.pop(platform, None)
                no_answers.pop(platform, None)
        read_all(again)
        read_now = sum(1 for b in again if results[b["url"]][0] != "failed")
        log.info(f"  [boards] Asked again: {read_now} of {len(again)} read.")

    by_answer: dict[str, Counter] = {}
    labels: dict[str, str] = {}
    left = Counter(_board_platform(u) for u in not_asked if results.get(u, ("failed",))[0] == "failed")
    for platform, n in sorted(left.items()):
        log.info(f"  [boards] {n} {platform} boards not asked this run (taken as down).")
    for board in boards:
        url = board["url"]
        if results.get(url, ("failed",))[0] == "failed" and url in why and url not in not_asked:
            platform = _board_platform(url)
            by_answer.setdefault(platform, Counter())[str(why[url])] += 1
            labels.setdefault(platform, _platform_label(url))
    if by_answer:
        log.info("  [boards] Not read, by answer: " + "; ".join(
            f"{labels[p]} " + ", ".join(f"{answer} x{n}" for answer, n in counts.most_common())
            + (f" (Retry-After: {waits[p]})" if p in waits else "") for p, counts in sorted(by_answer.items())) + ".")
    if unreachable is not None:
        asked_failed, cut_off = Counter(), Counter()  # platform -> its boards asked that failed; of those, that couldn't reach it
        for url, status in why.items():
            if results.get(url, ("failed",))[0] == "failed":
                asked_failed[_board_platform(url)] += 1
                cut_off[_board_platform(url)] += _unreachable(status)
        unreachable.update(u for u, r in results.items() if r[0] == "failed" and (_unreachable(why.get(u)) or u in not_asked
                           and 0 < asked_failed[_board_platform(u)] <= 2 * cut_off[_board_platform(u)]))
    return results


def read_workable(accounts: list[dict], meta: dict, state: dict) -> dict[str, tuple]:
    """The Workable accounts' postings ({url: (status, jobs, None)}, see boards/workable.py),
    after asking Workable about the accounts not matched in its job file yet."""
    try:
        workable.look_up_accounts(accounts, meta["known"])
    except Exception:
        log.exception("  [workable] Could not ask Workable about the companies not matched yet")
    recorded = {b["url"]: [c for c in (workable.job_code(r.get("url")) for r in [r for r in state.get(b["url"]) or []
                                                                              if isinstance(r, dict) and not r.get(EARLIER_COMPANY_MARK)]
                                     [:workable.CODES_KEPT]) if c] for b in accounts}
    moved: set = set()
    results = {url: (status, _dedupe_jobs(jobs) if jobs else jobs, etag)
               for url, (status, jobs, etag) in workable.read_feed(accounts, meta, recorded, moved).items()}
    for b in accounts:
        status, jobs, _ = results.get(b["url"], (None, None, None))
        if b["url"] in moved and status == "ok" and state.get(b["url"]) is not None:
            # Now another company than at its last check (what it recorded is the other company's):
            # its postings from before the last few days are recorded as seen, so, as at a first
            # check, only the recent ones are new. The ones emailed for the other company are kept
            # (marked), so they aren't emailed again through another entry.
            since = b.get("_recent_since")
            seen = [{"url": j["url"]} for j in jobs if not (since and _posted_since(j, since))]
            ids = {compute_job_id(j) for j in seen}
            state[b["url"]] = seen + [{**r, EARLIER_COMPANY_MARK: True} for r in state[b["url"]]
                                      if isinstance(r, dict) and r.get(REPORTED_MARK) and compute_job_id(r) not in ids]
    return results


def plan_boards(entry: dict, targets: list[dict], state: dict, meta: dict, due: bool) -> list[dict]:
    """Grow the board registry (meta["known"]) and return a target for each board in it,
    except boards the config already has an entry for.

    The registry grows from the feeds' saved postings (every run), the boards the entry
    lists under "companies", and, when the boards are due, the lists under
    "find_companies_in" (read only if they changed) and the Greenhouse boards behind the
    postings on companies' own sites that those link to (boards/greenhouse.py).

    With "catch_up_days", a board not yet caught up (its registry entry has no "caught_up"
    date: new, or first checked before catching up existed) gets "_catch_up_since", so the
    roles it lists that went up in those last days are emailed once (see check_target)."""
    today = datetime.now().date().isoformat()
    known = meta["known"]
    site_links: list[tuple] = []  # postings on companies' own sites with a Greenhouse job id (lists' first: newest first)
    for target in targets:
        rows = state.get(target.get("url")) if target.get("mode") == "feed" else None
        if isinstance(rows, list):
            pairs = [(r.get("url"), r.get("company")) for r in rows if isinstance(r, dict)]
            grow_board_registry(known, pairs, target.get("name") or "a feed", today, meta.get("missing"), state)
            site_links += [p for p in pairs if greenhouse.job_id(p[0])]
    extra = [b for b in entry.get("companies") or [] if isinstance(b, dict)]
    grow_board_registry(known, ((b.get("link"), b.get("name")) for b in extra), "your list", today, meta.get("missing"), state)
    site_links += [(b.get("link"), b.get("name")) for b in extra if greenhouse.job_id(b.get("link"))]
    platforms = set(entry.get("platforms") or ("greenhouse", "ashby", "lever"))
    if due:
        for item in entry.get("find_companies_in") or []:
            if isinstance(item, dict) and item.get("url"):
                links = read_company_list(item, meta["list_etags"], meta.setdefault("list_read", {}))
                if links:
                    added = grow_board_registry(known, links, item.get("name") or item["url"], today, meta.get("missing"), state)
                    log.info(f"  [boards] {item.get('name') or item['url']}: {added} new company board(s)")
                    site_links = [p for p in links if greenhouse.job_id(p[0])] + site_links
        if "greenhouse" in platforms and site_links:
            try:
                found = greenhouse.find_boards(site_links, meta["greenhouse_sites"], today, _listed_on_boards(state))
                added = grow_board_registry(known, found, "companies' own sites", today)
                log.info(f"  [boards] Companies' own sites: {added} new Greenhouse board(s)")
            except Exception:
                # (extra: a problem here mustn't stop the boards already known)
                log.exception("  [boards] Could not work out the Greenhouse boards behind companies' own sites")
    skip = {_url_key(t.get("url")) for t in targets if t.get("url")}
    # (and a Workday site one of your entries searches, like NVIDIA's new-grad search, or an Oracle site one reads, like JPMorgan's)
    skip |= {workday.site_key(t["url"]) for t in targets if _is_workday_entry(t)}
    skip |= {oracle.site_key(t["url"]) for t in targets if t.get("url") and oracle.site_key(t["url"])}
    # (and a company's Workday site when one of your entries, paused or not, has the company's name, like
    # PayPal's, on its Eightfold page: the same jobs under other numbers, so each would be emailed twice)
    yours = {_entry_key(t.get("name")) for t in targets
             if t.get("url") and t.get("mode") != "feed" and not _is_workday_entry(t)} - {""}
    # (and the same for a company's Oracle site, unless each of your entries with its name reads links the
    # Oracle site's can be matched with, like your Goldman Sachs and Uber entries: see oracle.FRONT_ENDS)
    yours_unmatched = {_entry_key(t.get("name")) for t in targets
                       if t.get("url") and t.get("mode") != "feed" and not oracle.knows_links_of(t["url"])} - {""}
    skip |= _greenhouse_boards_yours_cover(targets, state, meta)
    skip |= _jibe_sites_yours_cover(targets, known)
    # (an iCIMS portal whose company's Jibe site is read, under the same job numbers, or that now sends visitors elsewhere)
    skip |= {key for key, info in known.items() if _portal_skipped(info)}
    twins = jibe.same_client(known, skip, set(meta.get("missing") or {}))  # (one company's two Jibe addresses: read once)
    skip |= twins
    skip_companies = {_entry_key(n) for n in entry.get("skip_companies") or []} - {""}
    tech = _phrase_pattern(entry.get("tech_titles")) if entry.get("tech_titles") else None
    skip_titles = _phrase_pattern(entry.get("skip_titles")) if entry.get("skip_titles") else None
    level = _phrase_pattern(entry.get("level_titles")) if entry.get("level_titles") else None
    try:
        days = float(entry.get("catch_up_days") or 0)
    except (TypeError, ValueError):
        days = 0.0
    days = min(days, 365.0) if days > 0 else 0.0  # (not a number: 0)
    since = datetime.now(timezone.utc) - timedelta(days=days) if days else None

    def catch_up(info):
        """When a board not caught up yet catches up from: catch_up_days ago; a Workable account,
        which waits until it's matched in Workable's file, from the day it was added if earlier."""
        if not since or info.get("caught_up"):
            return None
        if _board_platform(info["url"]) == "workable":
            try:
                return min(since, datetime.fromisoformat(str(info.get("added"))).replace(tzinfo=timezone.utc))
            except ValueError:
                pass
        return since

    workday_rules = {"_new_within_days": workday.NEW_WITHIN_DAYS, "_retention": workday.RETENTION,
                     "_retention_reported": workday.REPORTED_RETENTION}
    last_reads = jibe.last_reads(known)  # (the latest good read of each company's Jibe sites)

    def jibe_rules(info):
        """Only a Jibe site's newest are read: a posting seen for the first time is new if it went up in the last
        week, or since the day before the site's last good read (after an outage). The company's other sites
        skipped for this one ("_twins") are its own for the queue and for _drop_repeats."""
        days = float(jibe.NEW_WITHIN_DAYS)
        read_at = last_reads.get(urlparse(info["url"]).netloc.lower())
        if read_at:
            days = max(days, (datetime.now(timezone.utc) - read_at).total_seconds() / 86400 + 1)
        client = info.get("client")
        return {"_new_within_days": days, "_retention": jibe.RETENTION, "_retention_reported": jibe.REPORTED_RETENTION,
                "_twins": sorted(known[k]["url"] for k in twins if client and known[k].get("client") == client)}

    def icims_rules(info):
        """A portal is read whole (up to icims.MAX_PAGES pages): a posting seen for the first time is new if it went up
        in the last week, or since the day before the portal's last good read (after an outage); one it no longer lists
        is forgotten after FORGET_GONE_DAYS (unless the read stopped at MAX_PAGES: run() drops the rule then)."""
        days = float(icims.NEW_WITHIN_DAYS)
        try:
            read_at = datetime.fromisoformat(str(info.get("read_at")))
            days = max(days, (datetime.now(timezone.utc) - read_at).total_seconds() / 86400 + 1)
        except (TypeError, ValueError):
            pass
        return {"_new_within_days": days, "_retention": icims.RETENTION, "_forget_gone_days": FORGET_GONE_DAYS}
    return [{"name": info["name"], "url": info["url"], "mode": "api", "_board": True, "_board_key": key,
             "_tech_titles": tech, "_skip_titles": skip_titles, "_level_titles": level, "_compact": True, "_quiet": True,
             "_catch_up_since": catch_up(info), "_recent_since": since,
             **(workday_rules if _board_platform(info["url"]) == "workday" else {}),
             **(jibe_rules(info) if _board_platform(info["url"]) == "jibe" else {}),
             **(icims_rules(info) if _board_platform(info["url"]) == "icims" else {}),
             **({"_forget_gone_days": FORGET_GONE_DAYS} if _board_platform(info["url"]) in FORGET_GONE_PLATFORMS else {})}
            for key, info in sorted(known.items(), key=lambda kv: (str(kv[1].get("name")).lower(), kv[0]))
            if key not in skip and _board_platform(info["url"]) in platforms
            and _entry_key(info.get("name")) not in skip_companies
            and not (_board_platform(info["url"]) == "workday" and _entry_key(info.get("name")) in yours)
            and not (_board_platform(info["url"]) == "oracle" and _entry_key(info.get("name")) in yours_unmatched)]


def _portal_skipped(info) -> bool:
    """An iCIMS portal not read: its company's Jibe site is (the same postings under the same numbers), or
    it now sends visitors elsewhere (_note_moved_portals)."""
    return isinstance(info, dict) and _board_platform(str(info.get("url") or "")) == "icims" \
        and bool(info.get("moved_to") or urlparse(info["url"]).netloc.lower() in jibe._CLIENTS)


def _note_portal_reads(known: dict, fetched: dict):
    """When each iCIMS portal read this run was last read whole ("read_at": after an outage, what went up since
    the day before is new, plan_boards); and whether its check this run failed ("failed_at", until one reads it:
    it isn't put first for its size then, _run)."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for info in known.values():
        if isinstance(info, dict) and _board_platform(str(info.get("url") or "")) == "icims":
            status = (fetched.get(info["url"]) or ("",))[0]
            if status == "ok" and urlparse(info["url"]).netloc.lower() not in icims.MOVED:
                info["read_at"] = now
            if status in ("ok", "unchanged"):
                info.pop("failed_at", None)
            elif status == "failed":
                info.setdefault("failed_at", now)


def _note_moved_portals(known: dict, today: str):
    """The iCIMS portals this run found sending visitors to another site (boards/icims.py, MOVED): each
    is noted ("moved_to", so it's no longer read), and a site it moved to that is an iCIMS Jibe site
    (careers-ozk.icims.com -> careers.ozk.com/careers-home/jobs) joins the registry under its name."""
    by_host = {urlparse(i["url"]).netloc.lower(): i for i in known.values()
               if isinstance(i, dict) and isinstance(i.get("url"), str) and _board_platform(i["url"]) == "icims"}
    for host, target in icims.MOVED.items():
        info = by_host.get(host)
        if info is None:
            continue
        info["moved_to"] = target
        link = target + ("&" if "?" in target else "?") + "icims=1"
        if jibe.site_of(link):
            added = grow_board_registry(known, [(link, info.get("name"))], "an iCIMS portal that moved", today)
            log.info(f"  [icims] {info.get('name')}: its portal now sends visitors to {target}"
                     + (" (an iCIMS Jibe site: added)" if added else ""))


def _jibe_sites_yours_cover(targets: list[dict], known: dict) -> set[str]:
    """The registry keys of the Jibe sites (boards/jibe.py) that one of your entries, paused or
    not, reads under another name, or whose name one of your entries has while reading another
    site: the two couldn't skip what the other emailed, so each job would be emailed twice. An
    entry with the site's name reading the site itself (your AMD entry, careers.amd.com), one of
    its classic iCIMS portals or another domain it links its postings on is matched with it, so
    both are read; a site not read yet is read once when an entry with its name reads a classic
    portal (which portals are its is learned from that read)."""
    jibes = {key: info for key, info in known.items() if isinstance(info, dict) and _board_platform(info.get("url", "")) == "jibe"}
    site_hosts = {urlparse(info["url"]).netloc.lower() for info in jibes.values()}
    sites = {key: jibe.addresses(info, site_hosts) for key, info in jibes.items()}
    skip = set()
    for t in targets:
        if not t.get("url") or t.get("mode") in ("feed", "boards") or t.get("_board"):
            continue
        host, name = urlparse(str(t["url"])).netloc.lower(), _entry_key(t.get("name"))
        for key, hosts in sites.items():
            same_name = bool(name and name == _entry_key(known[key].get("name")))
            if same_name and host.endswith(".icims.com") and "last_read" not in known[key]:
                continue
            if (host in hosts) != same_name:
                skip.add(key)
    return skip


def _greenhouse_boards_yours_cover(targets: list[dict], state: dict, meta: dict) -> set[str]:
    """The registry keys of the Greenhouse boards found through a company's own site
    (boards/greenhouse.py) that one of your entries already reads on that site's domain, unless the
    two can be matched both ways: the entry has the board's name (so each skips what the other
    emailed) and the links it recorded carry the Greenhouse job id. Otherwise a role the board
    emailed first (say while the entry's page was down) would be emailed again by the entry, like
    your "Square / Block" entry (block.xyz/careers/jobs/N) and Block's board."""
    by_domain = greenhouse.boards_by_domain(meta.get("greenhouse_sites"))
    skip = set()
    for t in targets:
        site = greenhouse.site_of(t.get("url"))
        if not site or site.endswith("greenhouse.io") or t.get("mode") in ("feed", "boards") or t.get("_board"):
            continue
        rows = state.get(t["url"]) if isinstance(state.get(t["url"]), list) else []
        with_ids = any(isinstance(r, dict) and greenhouse.job_id(r.get("url")) for r in rows)
        for name in by_domain.get(greenhouse.domain_of(site), ()):
            key = _url_key(f"https://boards-api.greenhouse.io/v1/boards/{name}/jobs")
            board_name = (meta["known"].get(key) or {}).get("name")
            if not with_ids or _entry_key(board_name) != _entry_key(t.get("name")):
                skip.add(key)
    return skip


def _listed_on_boards(state: dict):
    """listed(site) for greenhouse.find_boards: the Greenhouse job ids the boards found for a site
    have recorded (those needn't be asked about)."""
    def listed(site_boards) -> set:
        ids = set()
        for name in site_boards:
            for row in state.get(f"https://boards-api.greenhouse.io/v1/boards/{name}/jobs") or []:
                if isinstance(row, dict):
                    ids |= {key[1] for key in job_keys(row.get("url")) if key[0] == "gh"}
        return ids
    return listed


def _is_workday_entry(target: dict) -> bool:
    """One of your entries whose link is a Workday search (read by boards/workday.py, whatever its mode)."""
    return not target.get("_board") and target.get("mode") not in ("feed", "sitemap", "boards") \
        and workday.site_of(target.get("url")) is not None


def _workday_last(targets: list[dict]) -> list[dict]:
    """targets (your entries, then the company job boards) in reading order: everything on Workday
    last, your Workday entries before the company Workday sites. It must stay so: once Workday's
    browser is started (when Workday refuses plain requests), it stays open to the end of the run
    (boards/browser.py), and while it is open fetch_browser can't work, so a "browser" or
    "eightfold" entry read after it would fail."""
    last = [t for t in targets if _is_workday_entry(t)] + \
        [t for t in targets if t.get("_board") and _board_platform(t["url"]) == "workday"]
    last_ids = {id(t) for t in last}
    return [t for t in targets if id(t) not in last_ids] + last


def boards_due(entry: dict, meta: dict) -> bool:
    try:
        every = float(entry.get("every_hours", 1))
    except (TypeError, ValueError):
        every = 1.0
    return entry.get("enabled", True) is not False and \
        _hours_since(meta.get("checked_at")) >= every - EMAIL_DUE_TOLERANCE_MINUTES / 60


def _platform_label(api_url: str) -> str:
    """A board's platform as boards.md names it: "Greenhouse", ..., "iCIMS (Jibe)"."""
    platform = _board_platform(api_url)
    return {"jibe": "iCIMS (Jibe)", "icims": "iCIMS"}.get(platform) or platform.title()


def format_boards_page(meta: dict, checked: list[dict]) -> str:
    """boards.md: every company job board the monitor checks."""
    counts = Counter(_board_platform(b["url"]) for b in checked)
    checked_keys = {b.get("_board_key") or _registry_key(b["url"]) for b in checked}
    missing = {_registry_key(u) for u in meta.get("missing") or {}}
    rows = sorted((info for key, info in meta["known"].items() if key in checked_keys),
                  key=lambda i: (str(i.get("name")).lower(), i["url"]))
    gone = sum(1 for i in rows if _registry_key(i["url"]) in missing)
    waiting = sum(1 for i in rows if _board_platform(i["url"]) == "workable" and not i.get("tenant"))
    last = meta.get("workday") or {}
    lines = [
        "# Company job boards the monitor checks",
        "",
        "Checked about every hour for tech roles. A company is added the first time one of the lists "
        "the monitor reads links to its Greenhouse, Ashby, Lever, Workable, SmartRecruiters, Workday, Oracle, iCIMS (Jibe or a classic portal), Rippling or Gem board, and stays from then on. To add "
        "one yourself, add it under `companies` in targets/startups.json (for a Workable company, with a link to "
        "one of its postings: it is matched in Workable's job file through its job codes or, failing that, its name).",
        "",
        f"{len(rows)} boards: {counts['greenhouse']} Greenhouse, {counts['ashby']} Ashby, {counts['lever']} Lever, "
        f"{counts['workable']} Workable" + (f" ({waiting} not matched in Workable's file yet, so not checked yet)" if waiting else "")
        + f", {counts['smartrecruiters']} SmartRecruiters" + (f", {counts['workday']} Workday" if counts["workday"] else "")
        + (f", {counts['oracle']} Oracle" if counts["oracle"] else "")
        + (f", {counts['jibe']} iCIMS (Jibe)" if counts["jibe"] else "") + (f", {counts['icims']} iCIMS portals" if counts["icims"] else "") + (f", {counts['rippling']} Rippling" if counts["rippling"] else "")
        + (f", {counts['gem']} Gem" if counts["gem"] else "") + "."
        + (f" {gone} weren't found at the last try (tried again daily)." if gone else ""),
        "",
        *([f"Workday sites are read after everything else, for a few minutes each run (sites not tried yet first, then "
           f"those tried longest ago; one that couldn't be read at its last {workday.FAILED_TRIES_TO_WAIT} tries waits a day), "
           f"so each is read only every several hours"
           + (f": at the last run's pace, reading all {counts['workday']} takes about {-(-counts['workday'] // last['read'])} runs"
              if _workday_pace_known(last) else "")
           + f". Last run ({_md_escape(last.get('at'))}): "
           f"{last.get('read', 0)} read, {last.get('skipped', 0)} couldn't be read (tried again later)"
           + (f", {last['missing']} gone" if last.get("missing") else "")
           + f", {last.get('left', 0)} left for a later run" + (f" ({_md_escape(last['why'])})" if last.get("why") else "") + ".", ""]
          if counts["workday"] and last else []),
        "| Company | Board | Added | Found in |",
        "|---|---|---|---|",
    ]
    for info in rows:
        flag = " (not found lately)" if _registry_key(info["url"]) in missing else ""
        if _board_platform(info["url"]) == "workable" and not info.get("tenant"):
            flag = " (not matched in Workable's file yet: no current job of it found there)"
        elif _board_platform(info["url"]) == "workable" and info.get("matched_by") == "name":
            flag = " (matched by name in Workable's file)"
        elif _board_platform(info["url"]) == "workday" and not flag:
            flag = _workday_flag(info)
        lines.append(f"| {_md_escape(info.get('name'))} | [{_platform_label(info['url'])}]({_board_page(info['url'])}){flag} "
                     f"| {_md_escape(info.get('added'))} | {_md_escape(info.get('via'))} |")
    return "\n".join(lines) + "\n"


def _workday_pace_known(last: dict) -> bool:
    """Whether the last run's Workday reading (meta["workday"]) shows the usual pace: it read some
    sites and stopped only because its minutes were up (not cut short by failures or the run's age)."""
    read = last.get("read")
    return isinstance(read, int) and read > 0 and str(last.get("why") or "").startswith("time's up")


def _workday_flag(info: dict) -> str:
    """boards.md's note on a Workday site (see workday.note): not read yet, or couldn't be read lately."""
    tries = info.get("failed_tries") if isinstance(info.get("failed_tries"), int) else 0
    failed = "" if tries <= 0 else "couldn't be read at its last try" if tries == 1 else f"couldn't be read at its last {tries} tries"
    if failed and info.get("failed_why"):
        failed += "; the last: " + _md_escape(info["failed_why"])  # (a table cell)
    if not info.get("read_at"):
        return f" (not read yet: {failed or 'waiting for its turn'})"
    return f" ({failed})" if failed else ""


def boards_page_path() -> Path:
    return STATE_PATH.with_name("boards.md")


def job_board_api_reader(url: str):
    """(tag, reader) when the URL is a job-board API with a dedicated reader, else None."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host == "boards-api.greenhouse.io":
        return "greenhouse", fetch_greenhouse_api_jobs
    if host == "api.ashbyhq.com":
        return "ashby", fetch_ashby_api_jobs
    if host in ("api.lever.co", "api.eu.lever.co"):
        return "lever", fetch_lever_api_jobs
    if host == "api.smartrecruiters.com":
        return "smartrecruiters", fetch_smartrecruiters_jobs
    if oracle.is_host(host) and "/hcmRestApi/resources/" in parsed.path:
        return "oracle", fetch_oracle_hcm_jobs
    if jibe.is_api_url(url):
        return "jibe", fetch_jibe_jobs
    if icims.is_api_url(url):
        return "icims", fetch_icims_jobs
    if rippling.is_api_url(url):
        return "rippling", fetch_rippling_jobs
    if gem.is_api_url(url):
        return "gem", fetch_gem_jobs
    if parsed.path.rstrip("/").lower() == "/search-jobs/results":
        return "talentbrew", fetch_talentbrew_jobs
    return None


# ===================================================================
# US-only filter (for jobs whose location is known)
# ===================================================================
_US_STATES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
    "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky",
    "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico",
    "new york", "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania",
    "rhode island", "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont",
    "virginia", "washington", "west virginia", "wisconsin", "wyoming", "district of columbia",
}
_US_STATE_CODES = (
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
    "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC"
).split()
_US_CITIES = {
    "san francisco", "seattle", "austin", "boston", "chicago", "los angeles", "palo alto",
    "mountain view", "sunnyvale", "menlo park", "redmond", "bellevue", "denver", "atlanta", "miami",
    "pittsburgh", "philadelphia", "dallas", "houston", "san jose", "san diego", "salt lake city",
    "raleigh", "durham", "charlotte", "nashville", "portland", "phoenix", "detroit", "minneapolis",
    "santa clara", "san mateo", "cupertino", "irvine", "brooklyn", "manhattan", "jersey city",
    "arlington", "reston", "herndon", "washington, d.c.", "washington d.c.", "nyc", "sf bay area",
    "bay area", "silicon valley", "memphis", "frisco", "plano", "columbus", "boulder", "ann arbor",
}
_US_WORDS = re.compile(
    r"\bunited states\b|\bu\.s\.a?\.?(?!\w)|\busa\b|\bamericas?\b|"
    r"\b(?:" + "|".join(re.escape(c) for c in sorted(_US_STATES | _US_CITIES, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
_US_CODE = re.compile(r"(?<![A-Za-z])(?:US|" + "|".join(_US_STATE_CODES) + r")(?![A-Za-z])")
_NON_US_WORDS = re.compile(
    r"\b(?:" + "|".join(sorted([
        "canada", "toronto", "vancouver", "montreal", "ontario", "british columbia", "quebec",
        "united kingdom", "uk", "england", "scotland", "london", "manchester", "edinburgh", "ireland",
        "dublin", "germany", "berlin", "munich", "hamburg", "frankfurt", "france", "paris",
        "netherlands", "amsterdam", "spain", "madrid", "barcelona", "portugal", "lisbon", "italy",
        "milan", "poland", "warsaw", "krakow", "romania", "bucharest", "switzerland", "zurich",
        "geneva", "sweden", "stockholm", "denmark", "copenhagen", "norway", "oslo", "finland",
        "helsinki", "israel", "tel aviv", "india", "bangalore", "bengaluru", "hyderabad", "pune",
        "mumbai", "delhi", "gurgaon", "gurugram", "chennai", "noida", "singapore", "japan", "tokyo",
        "korea", "seoul", "china", "shanghai", "beijing", "shenzhen", "hong kong", "taiwan", "taipei",
        "australia", "sydney", "melbourne", "brazil", "são paulo", "sao paulo", "mexico", "mexico city",
        "argentina", "buenos aires", "chile", "colombia", "bogota", "uae", "dubai", "abu dhabi",
        "philippines", "manila", "vietnam", "malaysia", "kuala lumpur", "indonesia", "jakarta",
        "thailand", "bangkok", "south africa", "nigeria", "lagos", "kenya", "nairobi", "egypt",
        "turkey", "istanbul", "greece", "athens", "czech", "prague", "hungary", "budapest", "austria",
        "vienna", "belgium", "brussels", "luxembourg", "estonia", "tallinn", "lithuania", "latvia",
        "ukraine", "kyiv", "serbia", "belgrade", "bulgaria", "sofia", "croatia", "slovenia",
        "slovakia", "cyprus", "malta", "new zealand", "auckland", "saudi arabia", "riyadh", "qatar",
        "doha", "bahrain", "kuwait", "pakistan", "bangladesh", "sri lanka", "emea", "apac", "latam",
        "europe", "asia", "costa rica", "peru", "uruguay", "guatemala",
    ], key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
_US_COUNTRY_NAMES = {"us", "usa", "united states", "united states of america"}
# Places Workday names as countries of their own that are in the US for this filter.
_US_TERRITORIES = {"puerto rico", "guam", "united states virgin islands", "virgin islands, u.s.",
                   "u.s. virgin islands", "american samoa", "northern mariana islands"}


def is_outside_us(job: dict) -> bool:
    """True only when the job's location data clearly places it outside the US.
    Unknown, empty or ambiguous locations ("Remote") count as possibly US."""
    countries = [c.strip().lower() for c in job.get("countries") or [] if str(c).strip()]
    if countries:
        return not any(c in _US_COUNTRY_NAMES for c in countries)
    primary = str(job.get("primary_country") or "").strip().lower()
    if primary:
        # Workday names the country of a posting's first location only (boards/workday.py,
        # located()): outside the US unless that's the US or one of its others is clearly there.
        others = str(job.get("location") or "").split(";")[1:]
        return primary not in _US_COUNTRY_NAMES | _US_TERRITORIES \
            and not any(_US_WORDS.search(o) or _US_CODE.search(o) for o in others)
    location = str(job.get("location") or "").strip()
    if not location:
        return False
    parts = [p.strip() for p in re.split(r";|\||\bor\b|/", location, flags=re.IGNORECASE) if p.strip()]
    for part in parts:
        if _US_WORDS.search(part) or _US_CODE.search(part) or not _NON_US_WORDS.search(part):
            return False  # this part is (or may be) in the US
    return True


def place_unclear(job: dict) -> bool:
    """True when nothing about the job says whether it's in the US: no country, and a location
    that's empty or names nowhere the US filter knows ("2 Locations", "Homebush", "Remote")."""
    if job.get("countries") or job.get("primary_country"):
        return False
    location = str(job.get("location") or "")
    parts = [p.strip() for p in re.split(r";|\||\bor\b|/", location, flags=re.IGNORECASE) if p.strip()]
    return not any(_US_WORDS.search(p) or _US_CODE.search(p) or _NON_US_WORDS.search(p) for p in parts)


# ===================================================================
# Fetching — browser (Playwright) for JS-rendered pages
# ===================================================================
def fetch_browser(url: str, wait_for: str = "", wait_seconds: int = 8) -> tuple[str | None, list[str]]:
    """
    Load a page in a headless Chromium browser, wait for JS to render,
    and return the fully-rendered HTML plus captured JSON payloads.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log.error(
            "  [browser] Playwright not installed. Run:\n"
            "    pip install playwright && playwright install chromium"
        )
        return None, []

    payloads: list[str] = []

    def capture_response(response):
        # Some careers sites load jobs from JSON APIs instead of anchor tags.
        if len(payloads) >= 80:
            return
        try:
            ctype = (response.headers or {}).get("content-type", "").lower()
            url_lc = response.url.lower()
            likely_json = "json" in ctype or "/api/" in url_lc or "careerhub" in url_lc
            if not likely_json:
                return
            body = response.text()
            if not body:
                return
            body_lc = body.lower()
            if any(token in body_lc for token in ("position", "job", "hiring_title", "display_job_id", "requisition")):
                payloads.append(body)
        except Exception:
            return

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=HEADERS["User-Agent"],
                viewport={"width": 1280, "height": 900},
                # Pin the locale: with LANG unset Chromium reports "en-US@posix",
                # which some careers sites (Oracle HCM, e.g. JPMorgan) choke on.
                locale="en-US",
            )
            page = context.new_page()
            page.on("response", capture_response)

            log.info(f"  [browser] Loading page...")
            page.goto(url, wait_until="domcontentloaded", timeout=60000)

            # Wait for job listing elements to appear
            if wait_for:
                try:
                    log.info(f"  [browser] Waiting for selector: {wait_for}")
                    page.wait_for_selector(wait_for, timeout=15000)
                except Exception:
                    log.warning(f"  [browser] Selector '{wait_for}' not found within timeout, continuing anyway")

            # Extra settle time for lazy-loaded content
            time.sleep(wait_seconds)

            # Scroll down to trigger any lazy loading
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(2)

            html = page.content()
            browser.close()
            return html, payloads
    except Exception as exc:
        log.error(f"  [browser] Failed: {exc}")
        return None, []


def _dict_get_any(d: dict, keys: list[str]):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return None


def _to_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (str, int, float)):
        return str(value).strip()
    return ""


def _normalize_job_url(base_url: str, raw_url: str, raw_id: str) -> str:
    url = _to_text(raw_url)
    if url:
        if url.startswith(("http://", "https://")):
            return url
        return urljoin(base_url, url)

    rid = _to_text(raw_id)
    if rid:
        # Best-effort route for Microsoft/Eightfold style position detail pages.
        return urljoin(base_url, f"/careers/jobs/{rid}")
    return ""


def _extract_jobs_from_object(node, base_url: str, out: list[dict], seen: set[str]):
    if isinstance(node, dict):
        title = _to_text(
            _dict_get_any(
                node,
                [
                    "title",
                    "jobTitle",
                    "job_title",
                    "hiring_title",
                    "position_title",
                    "positionTitle",
                    "name",
                ],
            )
        )
        raw_url = _to_text(
            _dict_get_any(
                node,
                [
                    "url",
                    "jobUrl",
                    "job_url",
                    "applyUrl",
                    "apply_url",
                    "positionUrl",
                    "position_url",
                    "absolute_url",
                    "canonical_url",
                    "detail_url",
                ],
            )
        )
        raw_id = _to_text(
            _dict_get_any(
                node,
                [
                    "id",
                    "jobId",
                    "job_id",
                    "positionId",
                    "position_id",
                    "display_job_id",
                    "requisitionId",
                    "requisition_id",
                    "pid",
                    "uuid",
                ],
            )
        )

        key_blob = " ".join(str(k).lower() for k in node.keys())
        looks_jobish = any(token in key_blob for token in ("job", "position", "hiring", "requisition", "ats"))

        if title and (raw_url or raw_id) and looks_jobish:
            full_url = _normalize_job_url(base_url, raw_url, raw_id)
            if full_url and full_url not in seen and "careerhub/explore/jobs" not in full_url:
                seen.add(full_url)
                out.append({"title": title[:200], "url": full_url})

        for value in node.values():
            _extract_jobs_from_object(value, base_url, out, seen)
        return

    if isinstance(node, list):
        for item in node:
            _extract_jobs_from_object(item, base_url, out, seen)


def extract_jobs_from_json_payloads(payloads: list[str], base_url: str) -> list[dict]:
    jobs: list[dict] = []
    seen: set[str] = set()
    for payload in payloads:
        if not payload:
            continue
        text = payload.strip()
        if not text.startswith(("{", "[")):
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            continue
        _extract_jobs_from_object(data, base_url, jobs, seen)
    return jobs


def extract_jobs_from_embedded_json(html: str, base_url: str) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    blobs: list[str] = []

    for code in soup.find_all("code"):
        text = code.get_text(strip=True)
        if not text:
            continue
        if code.get("id", "").lower().endswith("data") or "position" in text.lower():
            blobs.append(html_lib.unescape(text))

    for script in soup.find_all("script", attrs={"type": "application/json"}):
        text = script.get_text(strip=True)
        if text:
            blobs.append(html_lib.unescape(text))

    return extract_jobs_from_json_payloads(blobs, base_url)


# ===================================================================
# Extraction
# ===================================================================
JOB_PATTERNS = re.compile(
    r"(job|jobs|position|opening|role|vacanc|posting|hire|recruit|talent|requisition|req)",
    re.IGNORECASE,
)

# Generic CTA link texts that carry no job-title information — fall back to URL slug
_GENERIC_LINK_TITLES = frozenset({
    "see role", "apply", "apply now", "apply here", "view job", "view role",
    "learn more", "click here", "read more", "view", "open role", "explore",
    "view open positions", "explore open roles", "explore opportunities",
})

# URL path fragments that signal nav/UI links rather than job listings
_NAV_URL_RE = re.compile(
    r"/(saved[_-]jobs|login|sign-?in|logout|register|clear|reset)(/|$|\?)",
    re.IGNORECASE,
)


def _title_from_url_slug(url: str) -> str:
    """Derive a readable title from the last non-empty path segment of a URL."""
    path = urlparse(url).path.rstrip("/")
    segment = path.rsplit("/", 1)[-1] if "/" in path else path
    if not segment or segment.startswith("?"):
        return ""
    return segment.replace("-", " ").replace("_", " ").title()

MS_JOB_URL_PATTERNS = [
    re.compile(r"/careers/(job|jobs)/", re.IGNORECASE),
    re.compile(r"/v2/global/en/job/", re.IGNORECASE),
    re.compile(r"[?&](jobid|reqid|requisition|positionid|pid)=", re.IGNORECASE),
]


_LOGIN_URL_RE = re.compile(r"/(login|sign-?in|register)(\?|/|$)", re.IGNORECASE)


def filter_target_noise_jobs(source_url: str, jobs: list[dict]) -> list[dict]:
    """Drop obvious non-job links for known noisy career pages."""
    # Always strip login/apply-redirect URLs (e.g. iCIMS "Apply Now" buttons)
    jobs = [j for j in jobs if not _LOGIN_URL_RE.search(j.get("url", ""))]

    if "apply.careers.microsoft.com/careers" not in source_url:
        return jobs

    filtered: list[dict] = []
    seen: set[str] = set()
    for job in jobs:
        job_url = (job.get("url") or "").strip()
        if not job_url or job_url in seen:
            continue
        if any(p.search(job_url) for p in MS_JOB_URL_PATTERNS):
            seen.add(job_url)
            filtered.append(job)
    return filtered


def extract_jobs_from_html(html: str, url: str, link_selector: str = "") -> list[dict]:
    """
    Extract job links from rendered HTML.
    If link_selector is given, use it directly.
    Otherwise, use heuristics to find job-like links.
    """
    soup = BeautifulSoup(html, "lxml")
    jobs: list[dict] = []
    seen: set[str] = set()

    if link_selector:
        # Direct CSS selector mode — grab all matching links
        elements = soup.select(link_selector)
        for el in elements:
            # Could be an <a> tag or a container with an <a> inside
            if el.name == "a":
                a_tag = el
            else:
                a_tag = el.find("a", href=True)

            if not a_tag or not a_tag.get("href"):
                continue

            href = a_tag["href"].strip()
            full_url = urljoin(url, href)

            # Get text: prefer the element's full text over just the <a> text
            text = el.get_text(" ", strip=True) or a_tag.get_text(" ", strip=True)

            if not text or full_url in seen or href.startswith("#"):
                continue
            if _NAV_URL_RE.search(full_url):
                continue
            if text.lower() in _GENERIC_LINK_TITLES:
                text = _title_from_url_slug(full_url) or text

            seen.add(full_url)
            jobs.append({"title": text[:200], "url": full_url})
    else:
        # Heuristic mode — scan all links for job-like patterns
        for a_tag in soup.find_all("a", href=True):
            href = a_tag["href"].strip()
            full_url = urljoin(url, href)
            text = a_tag.get_text(" ", strip=True)

            if not text or full_url in seen or href.startswith("#"):
                continue
            if _NAV_URL_RE.search(full_url):
                continue

            if JOB_PATTERNS.search(href) or JOB_PATTERNS.search(text):
                if text.lower() in _GENERIC_LINK_TITLES:
                    text = _title_from_url_slug(full_url) or text
                seen.add(full_url)
                jobs.append({"title": text[:200], "url": full_url})

    return jobs


# ===================================================================
# Diffing
# ===================================================================
def _job_identity_url(url: str) -> str:
    """Normalize a job URL for comparison: ignore case, utm_* tracking params and a trailing slash."""
    parsed = urlparse(url.strip().lower())
    query = "&".join(p for p in parsed.query.split("&") if p and not p.startswith("utm_"))
    path = parsed.path.rstrip("/")
    if parsed.netloc in _TESLA_HOSTS:
        # Tesla job links put the title before the id; a title edit keeps the id.
        path = re.sub(r"^(.*/careers/search/job/)(?:.*-)?(\d+)$", r"\1\2", path)
    elif parsed.netloc == "jobs.ashbyhq.com":
        # jobs.ashbyhq.com/<board>/<job id>: a board can go by two names (its company's main board name, or the
        # id the registry has), and its page (boards/ashby.py) and posting API may each give the other: the id decides.
        path = re.sub(r"^/[^/]+/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", r"/\1", path)
    return urlunparse(parsed._replace(path=path, query=query))


def compute_job_id(job: dict) -> str:
    # Identify a job by its URL only: titles scraped from job cards often include
    # changing text ("Posted 2 days ago") that would make the same job look new.
    raw = _job_identity_url(job["url"])
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def diff_jobs(old_jobs: list[dict], new_jobs: list[dict]) -> list[dict]:
    old_ids = {compute_job_id(j) for j in old_jobs}
    return [j for j in new_jobs if compute_job_id(j) not in old_ids]


def _today() -> str:
    return datetime.now().date().isoformat()


def merge_jobs_new_first(old_jobs: list[dict], current_jobs: list[dict], max_jobs: int,
                         max_reported: int | None = None, forget_days: float | None = None) -> list[dict]:
    """Keep new jobs first, then previously known jobs, with de-duplication and optional cap.
    With max_reported (Workday sites), the cap counts only postings not shown to you; up to
    max_reported of those marked shown (REPORTED_MARK), the latest, are kept besides.
    With forget_days (company boards read whole, FORGET_GONE_PLATFORMS), a known posting that
    isn't listed now gets GONE_KEY (today) and is forgotten once it has been missing that many
    days; one listed again loses its GONE_KEY. A posting emailed to you (REPORTED_MARK, or kept
    for a Workable account's earlier company) is never forgotten: if the company reopened the
    same posting months later, it would be emailed again (about 1% of the records)."""
    today = _today() if forget_days else None
    old_ids = {compute_job_id(j) for j in old_jobs}
    current_ids = {compute_job_id(j) for j in current_jobs}

    merged: list[dict] = []
    merged_ids: set[str] = set()

    # Prepend newly discovered items from the current scrape.
    for job in current_jobs:
        jid = compute_job_id(job)
        if jid not in old_ids and jid not in merged_ids:
            merged.append(job)
            merged_ids.add(jid)

    # Then keep already-known items in their existing state order.
    for job in old_jobs:
        jid = compute_job_id(job)
        if jid in current_ids and jid not in merged_ids:
            if today and GONE_KEY in job:  # (listed again)
                job = {k: v for k, v in job.items() if k != GONE_KEY}
            merged.append(job)
            merged_ids.add(jid)

    # Finally include carried-over items that may no longer appear this run.
    for job in old_jobs:
        jid = compute_job_id(job)
        if jid not in merged_ids:
            merged_ids.add(jid)
            if today and not job.get(REPORTED_MARK) and not job.get(EARLIER_COMPANY_MARK):
                gone = job.get(GONE_KEY)
                try:
                    if (datetime.fromisoformat(today) - datetime.fromisoformat(str(gone))).days >= forget_days:
                        continue  # (missing from its board for forget_days: forgotten)
                except (TypeError, ValueError):
                    job = {**job, GONE_KEY: today}  # (missing since today, or a date that can't be read)
            merged.append(job)

    if max_jobs > 0:
        # Never forget a job that is still listed, or it would be reported again next run.
        cap = max(max_jobs, len(current_ids))
        if max_reported is None:
            return merged[:cap]
        kept, plain, shown = [], 0, 0
        for job in merged:  # (the jobs still listed come first: always within the cap)
            if job.get(REPORTED_MARK) and shown < max_reported:
                shown += 1
            elif plain < cap:
                plain += 1
            else:
                continue
            kept.append(job)
        return kept
    return merged


# ===================================================================
# Keyword filtering
# ===================================================================
def _keyword_pattern(keyword: str) -> re.Pattern:
    """Match the keyword anywhere in a title, as typed, or as a word that a tag in the
    page split with a space ("Infra<wbr>structure" reaches the title as "Infra structure")."""
    alternatives = [re.escape(keyword)]
    letters = "".join(keyword.split())
    if letters:
        split_word = r"\s*".join(re.escape(c) for c in letters)
        end = r"(?!\w)" if keyword[-1].isspace() else ""
        alternatives.append(rf"(?<!\w){split_word}{end}")
    return re.compile("|".join(alternatives), re.IGNORECASE)


def filter_by_keywords(jobs: list[dict], keywords: list[str]) -> list[dict]:
    if not keywords:
        return jobs
    patterns = [_keyword_pattern(kw) for kw in keywords]
    return [j for j in jobs if any(p.search(j["title"]) for p in patterns)]


# ===================================================================
# Role filtering (exclusion-based)
# ===================================================================
# The role filter keeps every title unless it clearly says the role is senior,
# an internship, pure frontend, not tech (even with an engineering word: sales engineers),
# non-engineering or non-software engineering.
# Unusual titles ("Member of Technical Staff", "Forward Deployed Engineer")
# therefore pass. The word lists live in the config under "role_filter".
def _phrase_pattern(phrases) -> re.Pattern | None:
    """Whole-word, case-insensitive match of any phrase; a space in a phrase also matches
    a hyphen, slash, "&" or nothing ("front end" matches "front-end" and "frontend")."""
    parts = [r"[\s\-/&]*".join(re.escape(w) for w in str(p).split()) for p in phrases or [] if str(p).split()]
    if not parts:
        return None
    return re.compile(r"(?<!\w)(?:" + "|".join(parts) + r")(?!\w)", re.IGNORECASE)


def compile_role_filter(role_filter: dict | None) -> dict | None:
    if not isinstance(role_filter, dict):
        return None
    return {key: _phrase_pattern(value) for key, value in role_filter.items() if isinstance(value, list)}


_TITLE_TAIL_RE = re.compile(r" : | • | ⋅ | · |, United States\b")
_DASHES = str.maketrans({c: "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"})


def _title_core(title: str) -> str:
    """The job title without text some sites append after it (a teaser sentence,
    team, location or salary), which could otherwise trip the role filter."""
    title = unicodedata.normalize("NFKC", title).translate(_DASHES)
    title = re.sub(r"^\s*icon\s+", "", title, flags=re.IGNORECASE)
    return _TITLE_TAIL_RE.split(title, 1)[0]


def role_exclusion_reason(title: str, patterns: dict | None) -> str | None:
    """Why the role filter leaves this title out, or None if it's kept."""
    if not patterns:
        return None
    title = _title_core(title)

    def hit(key, text=title):
        match = patterns.get(key) and patterns[key].search(text)
        return match.group(0) if match else None

    senior_text = patterns["senior_ignore"].sub(" ", title) if patterns.get("senior_ignore") else title
    if (word := hit("exclude_senior", senior_text)):
        return f"senior ({word})"
    if (word := hit("exclude_internships")) and not hit("internship_ok_if"):
        return f"internship ({word})"
    if (word := hit("exclude_frontend")) and not hit("frontend_ok_if"):
        return f"frontend ({word})"
    # Not tech even with an engineering word in it ("Sales Engineer", "Curriculum Developer"):
    # only a title naming the role itself ("Software Engineer, Sales Platform") is kept.
    if (word := hit("exclude_non_tech")) and not hit("non_tech_ok_if"):
        return f"not tech ({word})"
    if (word := hit("exclude_non_engineering")) and not hit("engineering_signals"):
        return f"not engineering ({word})"
    if (word := hit("exclude_other_disciplines")) and not hit("software_signals"):
        return f"not software ({word})"
    return None


def split_new_jobs(jobs: list[dict], keywords: list[str], role_patterns: dict | None) -> tuple[list[dict], list[dict]]:
    """Split new jobs into (matches, left out). Left-out jobs are copies carrying a "reason"."""
    keyword_ok = {id(j) for j in filter_by_keywords(jobs, keywords)}
    matches, left_out = [], []
    for job in jobs:
        reason = "no keyword match" if id(job) not in keyword_ok else role_exclusion_reason(job["title"], role_patterns)
        if reason:
            left_out.append({**job, "reason": reason})
        else:
            matches.append(job)
    return matches, left_out



# ===================================================================
# Notifications
# ===================================================================
LEFT_OUT_HEADING = "Left out by your filters (listed so a misnamed role isn't missed)"


def _location_suffix(job: dict) -> str:
    return f" ({job['location']})" if job.get("location") else ""


def left_out_page_link() -> str:
    """Where the full left-out list can be read: on GitHub when run by the workflow."""
    repo, branch = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("JOB_MONITOR_STATE_BRANCH")
    if repo and branch:
        return f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{repo}/blob/{branch}/left_out.md"
    return str(left_out_page_path())


def summarize_left_out(jobs: list[dict], patterns: dict | None, limit: int | None = None) -> dict:
    """Counts by reason, and the postings most worth a look: titles that still look like
    engineering roles (an engineering or software/ML word in them; not those left out as
    "not tech", like sales engineers, which are only counted), those left out for
    their kind of role before those left out for their level (senior, internship), then
    those with an engineering word, then a software/ML word. Order is otherwise kept
    (oldest first); a title repeated at one company is listed once. The rest are counted."""
    limit = LEFT_OUT_EMAIL_LIMIT if limit is None else limit
    by_reason: dict[str, int] = {}
    for job in jobs:
        kind = str(job.get("reason") or "other").split(" (", 1)[0]
        by_reason[kind] = by_reason.get(kind, 0) + 1

    def signal(key: str, title: str) -> bool:
        return bool(patterns and patterns.get(key) and patterns[key].search(title))

    def technical(job: dict) -> bool:
        if str(job.get("reason", "")).startswith("not tech"):
            return False  # (sales engineers and the like, which you asked not to see: counted, and in left_out.md)
        if not (patterns and (patterns.get("software_signals") or patterns.get("engineering_signals"))):
            return True  # no word lists to judge by (e.g. keyword filters only): list them all
        title = _title_core(str(job.get("title", "")))
        return signal("software_signals", title) or signal("engineering_signals", title)

    def worth(job: dict):
        core = _title_core(str(job.get("title", "")))
        level_based = str(job.get("reason", "")).startswith(("senior", "internship"))
        return (not level_based, signal("engineering_signals", core), signal("software_signals", core))

    listed, listed_titles = [], set()
    for job in sorted((j for j in jobs if technical(j)), key=worth, reverse=True):
        title = (job.get("group") or job.get("company"), _title_key(job.get("title")))
        if title not in listed_titles and len(listed) < limit:
            listed_titles.add(title)
            listed.append(job)
    return {
        "total": len(jobs),
        "by_reason": dict(sorted(by_reason.items(), key=lambda kv: -kv[1])),
        "listed": listed,
        "link": left_out_page_link(),
    }


def _left_out_header(left_out: dict[str, list[dict]], summary: dict | None) -> tuple[str, str | None]:
    """("Left out by your filters: 37 (senior 20, ...)", "Shown: the 25 most likely..." or None)."""
    if not summary:
        return f"{LEFT_OUT_HEADING}: {sum(len(v) for v in left_out.values())}", None
    reasons = ", ".join(f"{kind} {count}" for kind, count in summary["by_reason"].items())
    header = f"Left out by your filters: {summary['total']} ({reasons})"
    shown = len(summary["listed"])
    if not shown:
        note = f"None of them look like engineering roles. They, and the last {LEFT_OUT_LOG_DAYS} days, are at: "
    elif shown < summary["total"]:
        note = (f"Below: the {shown} that look most like engineering roles. All of them, and the last "
                f"{LEFT_OUT_LOG_DAYS} days, are at: ")
    else:
        note = f"All of them are below. The last {LEFT_OUT_LOG_DAYS} days are at: "
    return header, note + summary["link"]


def pick_top(alerts: list[dict], settings, feed_urls=frozenset(), patterns: dict | None = None) -> list[dict]:
    """The roles for an email's top picks section (TOP_PICKS: settings, "top_picks" in the config;
    false, null, 0 or "off": none): a title that says new grad, university grad, early career or
    entry level first, then a level-one title (Software Engineer I, Junior), then a role from one
    of the new-grad lists (not one titled level II or more); within each, software titles first,
    then other engineering ones (role_filter patterns), then the email's order. Up to
    "limit", and only in an email with at least "when_at_least" roles."""
    if settings is True:
        settings = TOP_PICKS
    if not alerts or not settings or (isinstance(settings, str) and settings.strip().lower() in ("false", "off", "no", "none", "0")):
        return []
    settings = settings if isinstance(settings, dict) else TOP_PICKS

    def number(key: str) -> int:
        try:
            return max(0, int(settings.get(key, TOP_PICKS[key])))
        except (TypeError, ValueError):
            log.warning(f"top_picks: {key} is {settings.get(key)!r}, not a number; using {TOP_PICKS[key]}.")
            return TOP_PICKS[key]

    def phrases(key: str):
        value = settings.get(key, TOP_PICKS[key])
        return _phrase_pattern([str(p) for p in value] if isinstance(value, list) else TOP_PICKS[key])

    limit, least = number("limit"), max(1, number("when_at_least"))
    if len(alerts) < least or not limit:
        return []
    early, level_one = phrases("titles"), phrases("level_one_titles")
    software, engineering = (patterns.get(k) if patterns else None for k in ("software_signals", "engineering_signals"))

    def tier(job: dict) -> int | None:
        title = _title_core(str(job.get("title", "")))
        if early and early.search(title):
            return 0
        if level_one and level_one.search(title):
            return 1
        if job.get("source") in feed_urls and not _ABOVE_LEVEL_ONE.search(title):
            return 2
        return None

    def kind(job: dict) -> int:
        """0: a software title (software_signals), 1: another engineering one, 2: the rest (no patterns: all 0)."""
        title = _title_core(str(job.get("title", "")))
        if not (software or engineering) or (software and software.search(title)):
            return 0
        return 1 if engineering and engineering.search(title) else 2

    ranked = sorted(((t, kind(job), i, job) for i, job in enumerate(alerts) if (t := tier(job)) is not None),
                    key=lambda x: x[:3])
    picks, titles = [], set()
    for *_, job in ranked:
        key = (_group_label(job), _title_key(job.get("title")))
        if key not in titles and len(picks) < limit:
            titles.add(key)
            picks.append(job)
    return picks


# A level above the first in a title (Software Engineer II, Senior, Staff...): such a role from a new-grad list isn't a top pick.
_ABOVE_LEVEL_ONE = re.compile(r"(?<!\w)(?:ii|iii|iv|v|2|3|4|senior|sr|staff|lead|principal|manager)(?!\w)", re.IGNORECASE)


def _group_label(job: dict) -> str:
    """The company a posting is listed under, without " (via <list>)"."""
    return re.sub(r" \(via [^()]*\)$", "", str(job.get("group") or job.get("company") or "Other"))


def _part_note(part) -> str | None:
    if not part or part[1] <= 1:
        return None
    return (f"Part {part[0]} of {part[1]}: this email was split so that Gmail shows all of it "
            f"(it cuts off an email past about 100 KB).")


def _alarm_lines(alarms: list[dict]) -> list[str]:
    return [f"{a['name']}: {a['why']}" for a in alarms]


def _company_lines(company: str, jobs: list[dict]) -> list[str]:
    lines = [f"- {company}  ({len(jobs)} new)"]
    for j in jobs:
        lines += [f"    * {j['title']}{_location_suffix(j)}", f"      {j['url']}"]
    return lines + [""]


def format_plain_report(
    all_new: dict[str, list[dict]],
    left_out: dict[str, list[dict]] | None = None,
    left_out_summary: dict | None = None,
    problems: list[dict] | None = None,
    alarms: list[dict] | None = None,
    top: list[dict] | None = None,
    part: tuple[int, int] | None = None,
) -> str:
    lines = [
        "=" * 60,
        f"  JOB MONITOR ALERT — {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "=" * 60,
        "",
    ]
    if _part_note(part):
        lines += [_part_note(part), ""]
    if alarms:
        lines.append(f"⚠ {ALARMS_HEADING}:")
        lines += [f"    ! {line}" for line in _alarm_lines(alarms)]
        lines += [f"  {ALARMS_HELP}", ""]
    if problems:
        lines.append(f"⚠ {len(problems)} of your entries aren't working:")
        lines += [f"    ! {line}" for line in _problem_lines(problems)]
        lines += [f"  {PROBLEMS_HELP}", ""]
    if top:
        lines.append(f"★ {TOP_PICKS_HEADING} ({len(top)}; also listed under their companies below):")
        for j in top:
            lines += [f"    ★ {_group_label(j)}: {j['title']}{_location_suffix(j)}", f"      {j['url']}"]
        lines.append("")
    for company, jobs in all_new.items():
        lines += _company_lines(company, jobs)
    if left_out or left_out_summary:
        header, note = _left_out_header(left_out or {}, left_out_summary)
        lines.append(header)
        if note:
            lines.append(note)
        for company, jobs in (left_out or {}).items():
            lines.append(f"- {company}")
            for j in jobs:
                lines.append(f"    · {j['title']}{_location_suffix(j)}  [{j['reason']}]")
                lines.append(f"      {j['url']}")
        lines.append("")
    lines.append("Sent by job_monitor.py")
    return "\n".join(lines)


def _company_html(company: str, jobs: list[dict]) -> str:
    esc = html_lib.escape
    rows = f'<h3 style="color:#1a73e8;margin-top:24px">{esc(company)} ({len(jobs)} new)</h3><ul>'
    for j in jobs:
        rows += (
            f'<li style="margin-bottom:8px">'
            f'<a href="{esc(j["url"])}" style="color:#1a73e8;text-decoration:none;font-weight:600">'
            f'{esc(j["title"])}</a>{esc(_location_suffix(j))}</li>'
        )
    return rows + "</ul>"


def _box_html(title: str, lines: list[str], help_text: str) -> str:
    esc = html_lib.escape
    items = "".join(f'<li style="margin-bottom:4px">{esc(line)}</li>' for line in lines)
    return (f'<div style="background:#fff4e5;border-left:4px solid #f29900;padding:8px 12px;margin:16px 0">'
            f'<b>⚠ {esc(title, quote=False)}</b><ul style="margin:6px 0">{items}</ul>'
            f'<span style="color:#777;font-size:12px">{esc(help_text)}</span></div>')


def _top_html(top: list[dict]) -> str:
    esc = html_lib.escape
    items = "".join(
        f'<li style="margin-bottom:6px">{esc(_group_label(j))}: <a href="{esc(j["url"])}" '
        f'style="color:#1a73e8;text-decoration:none;font-weight:600">{esc(j["title"])}</a>{esc(_location_suffix(j))}</li>'
        for j in top)
    return (f'<div style="background:#eef4ff;border-left:4px solid #1a73e8;padding:8px 12px;margin:16px 0">'
            f'<b>★ {esc(TOP_PICKS_HEADING)} ({len(top)})</b> '
            f'<span style="color:#777;font-size:12px">also listed under their companies below</span>'
            f'<ul style="margin:6px 0">{items}</ul></div>')


def _left_out_html(left_out: dict[str, list[dict]] | None, left_out_summary: dict | None) -> str:
    esc = html_lib.escape
    if not (left_out or left_out_summary):
        return ""
    header, note = _left_out_header(left_out or {}, left_out_summary)
    rows = f'<h4 style="color:#777;margin-top:32px;margin-bottom:4px">{esc(header)}</h4>'
    if note and left_out_summary:
        link = left_out_summary["link"]
        text = esc(note[: -len(link)])
        href = f'<a href="{esc(link)}" style="color:#777">{esc(link)}</a>' if link.startswith("http") else esc(link)
        rows += f'<p style="color:#999;font-size:12px;margin-top:0">{text}{href}</p>'
    for company, jobs in (left_out or {}).items():
        rows += f'<p style="color:#777;font-size:13px;margin:12px 0 4px">{esc(company)}</p><ul style="margin-top:0">'
        for j in jobs:
            rows += (
                f'<li style="font-size:13px;color:#777"><a href="{esc(j["url"])}" style="color:#777">'
                f'{esc(j["title"])}</a>{esc(_location_suffix(j))} <span style="color:#aaa">[{esc(j["reason"])}]</span></li>'
            )
        rows += "</ul>"
    return rows


def _html_page(heading: str, rows: str) -> str:
    return f"""
    <div style="font-family:system-ui,sans-serif;max-width:600px;margin:auto;padding:20px">
      <h2 style="border-bottom:2px solid #1a73e8;padding-bottom:8px">{html_lib.escape(heading)}</h2>
      <p style="color:#555">Detected on {datetime.now().strftime('%B %d, %Y at %I:%M %p')}</p>
      {rows}
      <p style="color:#999;font-size:12px;margin-top:32px">Sent by job_monitor.py</p>
    </div>
    """


def format_html_report(
    all_new: dict[str, list[dict]],
    left_out: dict[str, list[dict]] | None = None,
    left_out_summary: dict | None = None,
    problems: list[dict] | None = None,
    alarms: list[dict] | None = None,
    top: list[dict] | None = None,
    part: tuple[int, int] | None = None,
) -> str:
    rows = _email_head_html(problems, alarms, top, part)
    rows += "".join(_company_html(company, jobs) for company, jobs in all_new.items())
    rows += _left_out_html(left_out, left_out_summary)
    return _html_page("New Job Postings Found" if all_new else "Postings left out by your filters", rows)


def _email_head_html(problems, alarms, top, part) -> str:
    rows = ""
    if _part_note(part):
        rows += f'<p style="color:#777;font-size:13px">{html_lib.escape(_part_note(part))}</p>'
    if alarms:
        rows += _box_html(ALARMS_HEADING, _alarm_lines(alarms), ALARMS_HELP)
    if problems:
        rows += _box_html(f"{len(problems)} of your entries aren't working", _problem_lines(problems), PROBLEMS_HELP)
    if top:
        rows += _top_html(top)
    return rows


def email_parts(all_new: dict[str, list[dict]], left_out=None, left_out_summary=None, problems=None, alarms=None,
                top=None, max_bytes: int | None = None) -> list[dict]:
    """The email as parts, each one's HTML under max_bytes (EMAIL_MAX_HTML_BYTES), so Gmail shows
    all of it: [{all_new, left_out, left_out_summary, problems, alarms, top, part}] for the format
    functions. The warnings and top picks go in the first part, the left-out list in the last, and
    companies in order between (a company too long for one part is continued in the next); one
    part if it all fits."""
    budget = max_bytes or EMAIL_MAX_HTML_BYTES
    page = len(_html_page("New Job Postings Found", "").encode())
    first = page + len(_email_head_html(problems, alarms, top, (1, 2)).encode())
    later = page + len(_email_head_html(None, None, None, (2, 2)).encode())
    tail = len(_left_out_html(left_out, left_out_summary).encode())
    groups: list[dict] = [{}]
    size = first
    for company, jobs in all_new.items():
        chunk: list[dict] = []
        name = company
        for job in jobs:
            grown = len(_company_html(name, chunk + [job]).encode())
            if chunk and size + grown > budget:
                groups[-1][name] = chunk
                groups.append({})
                size, chunk, name = later, [], f"{company} (continued)"
                grown = len(_company_html(name, [job]).encode())
            elif not chunk and groups[-1] and size + grown > budget:
                groups.append({})
                size = later
            chunk.append(job)
        if chunk:
            groups[-1][name] = chunk
            size += len(_company_html(name, chunk).encode())
    if tail and groups[-1] and size + tail > budget:
        groups.append({})
    count = len(groups)
    return [{"all_new": group, "left_out": left_out if i == count - 1 else None,
             "left_out_summary": left_out_summary if i == count - 1 else None,
             "problems": problems if i == 0 else None, "alarms": alarms if i == 0 else None,
             "top": top if i == 0 else None, "part": (i + 1, count)}
            for i, group in enumerate(groups)]


class SendResult:
    """What send_email did: true if every part went out (or email is off). parts: the email's parts
    (email_parts); sent: how many of them went out, in order (when some did and then sending
    failed, those roles mustn't be emailed again)."""

    def __init__(self, parts: list[dict], sent: int):
        self.parts, self.sent = parts, sent

    def __bool__(self):
        return self.sent >= len(self.parts)

    def delivered(self) -> list[dict]:
        """The roles in the parts that went out."""
        return [j for p in self.parts[:self.sent] for jobs in p["all_new"].values() for j in jobs]


def send_email(
    config: dict,
    all_new: dict[str, list[dict]],
    left_out: dict[str, list[dict]] | None = None,
    left_out_summary: dict | None = None,
    problems: list[dict] | None = None,
    alarms: list[dict] | None = None,
    top: list[dict] | None = None,
) -> SendResult:
    """Email the report, in parts if it's big (email_parts). False (a SendResult) if email is
    enabled but sending failed, maybe after some parts went out."""
    total = sum(len(v) for v in all_new.values())
    left_out_total = left_out_summary["total"] if left_out_summary else sum(len(v) for v in (left_out or {}).values())
    if total:
        subject = f"[Job Monitor] {total} new job posting{'s' if total != 1 else ''} found"
        if left_out_total:
            subject += f" (+{left_out_total} left out by filters)"
    else:
        subject = f"[Job Monitor] Digest: {left_out_total} posting{'s' if left_out_total != 1 else ''} left out by your filters"
    parts = email_parts(all_new, left_out, left_out_summary, problems, alarms, top)
    if len(parts) > 1:
        log.info(f"The email is big: it goes in {len(parts)} parts, so Gmail shows all of it.")
    messages = [(subject + (f" (part {p['part'][0]} of {p['part'][1]})" if len(parts) > 1 else ""),
                 format_plain_report(**p), format_html_report(**p)) for p in parts]
    return SendResult(parts, send_messages(config, messages))


def send_messages(config: dict, messages: list[tuple[str, str, str]]) -> int:
    """Send these (subject, plain text, HTML) emails, in order, in one connection. Returns how
    many went out: all of them if email is off or in a dry run, fewer if sending failed."""
    sent = 0
    try:
        email_cfg = config.get("email") or {}
        if not email_cfg.get("enabled"):
            log.info("Email disabled — printing report to console only.")
            return len(messages)
        if os.environ.get("JOB_MONITOR_NO_EMAIL", "").strip():
            log.info("Dry run (JOB_MONITOR_NO_EMAIL is set): printing the report instead of emailing it.")
            return len(messages)

        sender_email = email_cfg.get("sender_email") or os.environ.get("SENDER_EMAIL", "")
        sender_password = email_cfg.get("sender_password") or os.environ.get("SENDER_PASSWORD", "")

        recipients = email_cfg.get("recipient_email") or ""
        if isinstance(recipients, list):
            recipients = ", ".join(str(r).strip() for r in recipients if str(r).strip())
        if not recipients.strip():
            recipients = os.environ.get("RECIPIENT_EMAIL", "")
        if not recipients.strip():
            log.error(
                "Failed to send email: no recipient. Set recipient_email in the config "
                "or the RECIPIENT_EMAIL environment variable."
            )
            return 0

        def build(subject: str, plain: str, html: str):
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = sender_email
            msg["To"] = recipients
            # utf-8 makes MIMEText encode the parts, so long lines are wrapped safely in transit.
            msg.attach(MIMEText(plain, "plain", "utf-8"))
            msg.attach(MIMEText(html, "html", "utf-8"))
            return msg

        # Verify the server's certificate so the password can't be sent to an impostor.
        context = ssl.create_default_context()
        port = int(email_cfg["smtp_port"])
        if port == 465:
            server_cm = smtplib.SMTP_SSL(email_cfg["smtp_server"], port, context=context, timeout=SMTP_TIMEOUT_SECONDS)
        else:
            server_cm = smtplib.SMTP(email_cfg["smtp_server"], port, timeout=SMTP_TIMEOUT_SECONDS)
        with server_cm as server:
            if port != 465:
                server.ehlo()
                server.starttls(context=context)
            server.login(sender_email, sender_password)
            for subject, plain, html in messages:
                server.send_message(build(subject, plain, html))
                sent += 1
        log.info("Email sent successfully." if len(messages) == 1 else f"Email sent successfully ({len(messages)} parts).")
        return sent
    except Exception as exc:
        log.error(f"Failed to send email: {exc}" + (f" ({sent} of {len(messages)} parts were sent)" if sent else ""))
        return sent


def print_console_safe(text: str):
    """Print text without crashing on non-UTF8 Windows consoles (e.g., cp1252)."""
    try:
        print(text)
        return
    except UnicodeEncodeError:
        pass

    stdout = getattr(sys, "stdout", None)
    if stdout and hasattr(stdout, "buffer"):
        enc = getattr(stdout, "encoding", None) or "utf-8"
        payload = text if text.endswith("\n") else text + "\n"
        stdout.buffer.write(payload.encode(enc, errors="replace"))
        stdout.flush()
    else:
        # Final fallback for unusual environments.
        print(text.encode("ascii", errors="replace").decode("ascii"))


# ===================================================================
# Main
# ===================================================================
def fetch_target_jobs(url: str, mode: str, link_selector: str, wait_for: str) -> list[dict] | None:
    """Return every job currently listed for a target, or None if the page could not be fetched."""
    reader = job_board_api_reader(url)
    if reader:
        tag, read = reader
        jobs = read(url)
        if jobs is None:
            log.error(f"  [{tag}] Could not read the job board, skipping.")
            return None
        log.info(f"  [{tag}] Found {len(jobs)} jobs from the job board API")
        return jobs
    if mode == "sitemap":
        jobs = fetch_sitemap_jobs(url, link_selector)
        if jobs is None:
            log.error("  [sitemap] Could not read the sitemap, skipping.")
            return None
        log.info(f"  [sitemap] Found {len(jobs)} job pages in the sitemap")
        return jobs
    if is_tesla_careers_url(url):
        jobs = fetch_tesla_jobs(url)
        if jobs is not None:
            log.info(f"  [tesla] Found {len(jobs)} jobs from Tesla's jobs data")
            return jobs
        if urlparse(url).path.rstrip("/") == _TESLA_STATE_PATH:
            log.error("  [tesla] Could not read Tesla's jobs data, skipping.")
            return None
        log.info("  [tesla] Falling back to the careers page")

    google_jobs = fetch_google_jobs_from_page(url)
    if google_jobs is not None:
        log.info(f"  [google] Found {len(google_jobs)} job links from results page")
        return google_jobs

    # Prefer structured sources (official APIs, embedded data) over rendering the page.
    if mode in ("browser", "api", "eightfold"):
        for tag, fetcher, source in (
            ("eightfold-api", fetch_eightfold_jobs_via_api, "API"),
            ("phenom", fetch_phenom_jobs_from_page, "embedded data"),
            ("ms-api", fetch_microsoft_jobs_via_api, "API"),
        ):
            jobs = fetcher(url)
            if jobs is not None:
                log.info(f"  [{tag}] Found {len(jobs)} job links from {source}")
                return jobs

    # --- Fetch page content ---
    html = None
    browser_payloads: list[str] = []
    if mode in ("browser", "eightfold"):
        html, browser_payloads = fetch_browser(url, wait_for=wait_for)
    else:
        html = fetch_html(url)

    if html is None:
        log.error(f"  Could not fetch page, skipping.")
        return None

    # --- Extract jobs ---
    # In browser mode without an explicit selector, prefer structured data
    # before loose anchor heuristics to avoid nav/footer false positives.
    current_jobs: list[dict] = []

    if mode in ("browser", "eightfold") and not link_selector:
        if browser_payloads:
            payload_jobs = extract_jobs_from_json_payloads(browser_payloads, url)
            if payload_jobs:
                log.info(f"  [browser] Fallback extracted {len(payload_jobs)} jobs from API payloads")
                current_jobs = payload_jobs

        if not current_jobs:
            embedded_jobs = extract_jobs_from_embedded_json(html, url)
            if embedded_jobs:
                log.info(f"  [browser] Fallback extracted {len(embedded_jobs)} jobs from embedded JSON")
                current_jobs = embedded_jobs

        if not current_jobs:
            current_jobs = extract_jobs_from_html(html, url, link_selector)
    else:
        current_jobs = extract_jobs_from_html(html, url, link_selector)

        if not current_jobs and browser_payloads:
            payload_jobs = extract_jobs_from_json_payloads(browser_payloads, url)
            if payload_jobs:
                log.info(f"  [browser] Fallback extracted {len(payload_jobs)} jobs from API payloads")
                current_jobs = payload_jobs

        if not current_jobs:
            embedded_jobs = extract_jobs_from_embedded_json(html, url)
            if embedded_jobs:
                log.info(f"  [browser] Fallback extracted {len(embedded_jobs)} jobs from embedded JSON")
                current_jobs = embedded_jobs

    filtered_jobs = filter_target_noise_jobs(url, current_jobs)
    if len(filtered_jobs) != len(current_jobs):
        log.info(f"  [filter] Removed {len(current_jobs) - len(filtered_jobs)} non-job links")
        current_jobs = filtered_jobs

    log.info(f"  Found {len(current_jobs)} job links on page")

    if not current_jobs and is_tesla_careers_url(url):
        # Tesla always lists jobs, so none means the page was blocked too. Skipping
        # (instead of recording an empty first check) avoids a flood once it isn't.
        log.error("  [tesla] Tesla blocked both its jobs data and its careers page, skipping.")
        return None

    if len(current_jobs) == 0:
        log.warning(
            f"  [warning] No jobs found. If this page definitely has listings, try:\n"
            f"     - Switch mode to 'browser' if currently 'html'\n"
            f"     - Add/adjust link_selector and wait_for in config\n"
            f"     - Increase wait time for slow-loading pages"
        )

    return current_jobs


def _title_wanted(target: dict, job: dict, role_patterns: dict | None) -> bool:
    """A company job board's posting with a tech title ("_tech_titles") and no gig-work word
    ("_skip_titles"); every posting for a target without them."""
    tech, skip = target.get("_tech_titles"), target.get("_skip_titles")
    if tech is None and skip is None:
        return True
    # "new grad" and the like count as tech only with an engineering word ("Entry-Level Geologist" doesn't).
    level, engineering = target.get("_level_titles"), (role_patterns or {}).get("engineering_signals")
    title = _title_core(job["title"])
    techy = tech is None or tech.search(title) or (level and level.search(title) and (engineering is None or engineering.search(title)))
    return bool(techy and not (skip and skip.search(title)))


def _workday_place_wanted(target: dict, keywords: list[str], role_patterns: dict | None, us_only: bool):
    """For a target on Workday: which of its postings to ask Workday the place of (workday.Reader.read):
    those the US filter would email (a title it wants: _title_wanted, split_new_jobs) but can't place
    from their location (place_unclear). None when the target isn't filtered by place."""
    if not target.get("us_only", us_only):
        return None
    keywords = target.get("keyword_filters", keywords)
    return lambda job: place_unclear(job) and _title_wanted(target, job, role_patterns) \
        and bool(split_new_jobs([job], keywords, role_patterns)[0])


OLD_MARK = "old"  # a list's row listed as left out for its age (old, or seen on its company board): not one you were shown


def _feed_new_within_days(target: dict) -> float | None:
    """A list's "new_within_days": how recent (by the list's own date) a row first seen must be to be emailed."""
    try:
        days = float(target.get("new_within_days"))
    except (TypeError, ValueError):
        return None
    return days if days > 0 else None


def _seen_on_its_board(job: dict, state: dict, meta: dict, boards: dict, role_patterns, days: float, cache: dict) -> bool:
    """Whether a list's posting is a role its company's job board had when the board was first checked,
    at least `days` (new_within_days) ago, so it was that old: the board the posting links to (boards:
    this run's board targets by URL) recorded the same posting (_posting_ids: not a Workday requisition
    shared with other cities) without emailing it, and would have emailed its title (its tech_titles
    and the like: a record it left out by its own filters says nothing about the role's age; after its
    first check a board emails every new posting it wants, so an unemailed record it would want is from
    that first check). cache: board URL -> the _posting_ids of its unemailed records."""
    board = board_api_url(job["url"])
    info = meta.get("known", {}).get(_registry_key(board[1])) if board else None
    target = boards.get(info.get("url")) if isinstance(info, dict) else None
    if target is None or not job.get("posted"):
        return False
    cutoff = (datetime.now() - timedelta(days=days)).date().isoformat()
    if not str(info.get("caught_up") or "9") <= cutoff or not _title_wanted(target, job, role_patterns):
        return False
    url = target["url"]
    if url not in cache:
        cache[url] = {key for row in state.get(url) or [] if isinstance(row, dict) and isinstance(row.get("url"), str)
                      and not row.get(REPORTED_MARK) for key in _posting_ids(row["url"])}
    return bool(_posting_ids(job["url"]) & cache[url])


def check_target(
    target: dict,
    state: dict,
    default_keywords: list[str],
    role_patterns: dict | None = None,
    us_only: bool = False,
    outcome: dict | None = None,
) -> tuple[list[dict], list[dict]]:
    """Scrape one target, record what it lists in state (as seen), and return its new
    jobs split into (matches, left out by the filters; copies carrying a "reason").
    outcome, if given, gets "found": how many postings the target listed (None: unreadable).

    Company job boards (see plan_boards) come with their postings already fetched
    ("_prefetched"), only tech titles wanted ("_tech_titles") minus gig-work titles
    ("_skip_titles"), a compact record (the link only) and quiet logging. A board still to
    be caught up ("_catch_up_since", a time) also counts as new what it lists that went up
    since then and wasn't found new before, even at its first check."""
    name = target["name"]
    url = target["url"]
    mode = target.get("mode", "html")
    quiet = bool(target.get("_quiet"))
    say = log.debug if quiet else log.info
    catch_up = target.get("_catch_up_since")
    keep = target.get("_retention", STATE_RETENTION_PER_TARGET), target.get("_retention_reported"), target.get("_forget_gone_days")

    say(f"Checking: {name}")
    say(f"  URL: {url}")
    say(f"  Mode: {mode}")

    def fetch():
        if "_prefetched" in target:
            return target["_prefetched"]
        if mode == "feed":
            return fetch_feed_jobs(target)
        return fetch_target_jobs(url, mode, target.get("link_selector", ""), target.get("wait_for", ""))

    def to_record(jobs):
        if not target.get("_compact"):
            return jobs
        return [{"url": job["url"], **({GREENHOUSE_JOB_KEY: job[GREENHOUSE_JOB_KEY]} if job.get(GREENHOUSE_JOB_KEY) else {})}
                for job in jobs]

    outcome = outcome if outcome is not None else {}
    current_jobs = fetch()
    outcome["found"] = None if current_jobs is None else len(current_jobs)
    if current_jobs is None:
        return [], []

    previous_jobs = state.get(url)
    if previous_jobs == [] and is_tesla_careers_url(url):
        # Tesla always lists jobs: an empty record was made while it was blocked
        # (before blocked checks were skipped), so this is really its first check.
        previous_jobs = None
    if previous_jobs is None:
        if not current_jobs:
            # Some sites render an empty list now and then. An empty baseline would
            # make the next good check alert everything the target lists, so look again.
            say("  [baseline] First check found no jobs; checking once more.")
            current_jobs = fetch()
            outcome["found"] = None if current_jobs is None else len(current_jobs)
            if current_jobs is None:
                return [], []
        # First check of this target: record what's already listed without
        # alerting, so adding a target doesn't email every job it has.
        state[url] = merge_jobs_new_first([], to_record(current_jobs), *keep)
        if not catch_up:
            say(
                f"  [baseline] First check: recorded {len(current_jobs)} job(s). "
                f"New postings will be alerted from the next run."
            )
            return [], []
        new_jobs = [j for j in current_jobs if _posted_since(j, catch_up)]
        say(f"  [baseline] First check: recorded {len(current_jobs)} job(s); "
            f"the {len(new_jobs)} posted in the last few days count as new.")
    else:
        # --- Diff against last run ---
        new_jobs = diff_jobs(previous_jobs, current_jobs)
        if catch_up:
            # Recorded at an earlier (silent) first check: what went up recently is new to you.
            skip_ids = {compute_job_id(j) for j in new_jobs} | {
                compute_job_id(j) for j in previous_jobs if isinstance(j, dict) and j.get(REPORTED_MARK)}
            new_jobs += [j for j in current_jobs if _posted_since(j, catch_up) and compute_job_id(j) not in skip_ids]
    if target.get("_new_within_days"):
        # Only a site's newest pages are read (Workday), so a posting seen for the first time can be an old
        # one that moved up the list: it's new only if it went up recently (or its date is unknown).
        recent = datetime.now(timezone.utc) - timedelta(days=target["_new_within_days"])
        new_jobs = [j for j in new_jobs if not j.get("posted") or _posted_since(j, recent)]
    # A posting marked "listed": False (closed, e.g. in a feed) is remembered but not alerted.
    new_jobs = [j for j in new_jobs if j.get("listed", True) is not False]
    if target.get("us_only", us_only):
        outside = [j for j in new_jobs if is_outside_us(j)]
        if outside:
            say(f"  [location] Skipped {len(outside)} new posting(s) outside the US")
            new_jobs = [j for j in new_jobs if not is_outside_us(j)]
    if target.get("_tech_titles") is not None or target.get("_skip_titles") is not None:
        other = [j for j in new_jobs if not _title_wanted(target, j, role_patterns)]
        if other:
            say(f"  [tech] Skipped {len(other)} new posting(s) that aren't tech roles")
            new_jobs = [j for j in new_jobs if _title_wanted(target, j, role_patterns)]
    new_jobs, left_out = split_new_jobs(new_jobs, target.get("keyword_filters", default_keywords), role_patterns)
    if mode == "feed" and _feed_new_within_days(target):
        # A list adds many old roles late (Simplify rows dated a month or more back): a row it dates more than
        # new_within_days back is listed as left out, not emailed, so it can still be read in left_out.md.
        recent = datetime.now(timezone.utc) - timedelta(days=_feed_new_within_days(target))
        old = [j for j in new_jobs if j.get("posted") and not _posted_since(j, recent)]
        if old:
            say(f"  [old] {len(old)} new posting(s) the list dates more than {_feed_new_within_days(target):g} days back")
            old_ids = {id(j) for j in old}
            new_jobs = [j for j in new_jobs if id(j) not in old_ids]
            left_out = left_out + [{**j, "reason": f"old (posted {str(j['posted'])[:10]})"} for j in old]

    where = f" ({name})" if quiet else ""
    if new_jobs:
        log.info(f"  [new]{where} {len(new_jobs)} NEW posting(s)!")
    else:
        say(f"  No new postings since last check.")
    if left_out:
        log.info(f"  [filtered]{where} {len(left_out)} new posting(s) left out by the filters")

    if previous_jobs is not None:
        state[url] = merge_jobs_new_first(previous_jobs, to_record(current_jobs), *keep)
    return new_jobs, left_out


def run(config_override: str | None = None) -> bool:
    """Check every target once, and email what's waiting if an email is due.
    Returns False if an email was due but couldn't be sent."""
    reader = workday.Reader()  # Workday sites, through a browser once plain requests are refused (boards/workday.py)
    try:
        return _run(config_override, reader)
    finally:
        reader.close()  # (the run's one browser, if it was started: closed whatever happened)


def _run(config_override: str | None, reader: "workday.Reader") -> bool:
    config = ensure_config(config_override)
    _LIST_WORKABLE_LINKS.clear()
    _RIPPLING_DATING.clear()
    _RIPPLING_UNDATED.clear()
    _RIPPLING_DATING_FAILED.clear()
    for table in (icims.MOVED, icims.CAPPED, icims.SEEN, icims.WANTED):
        table.clear()
    state = load_state()
    loaded_state = copy.deepcopy(state)
    keywords = config.get("keyword_filters", [])
    role_patterns = compile_role_filter(config.get("role_filter"))
    # With a role filter, postings the filters leave out are recorded as seen but also
    # kept in a pool in state.json until an email has listed them, so a role the filter
    # misjudges still reaches the inbox (in the next alert, or a digest) even if it has
    # left the careers page by then.
    show_left_out = bool(config.get("show_filtered", role_patterns is not None))
    digest_hours = _digest_hours(config)
    email_every_hours = _email_every_hours(config)
    # Postings whose location data clearly puts them outside the US are skipped
    # (recorded as seen, not emailed). Unknown locations are kept.
    us_only = bool(config.get("us_only", False))
    targets = [t for t in config["targets"] if isinstance(t, dict) and not t.get("_section")]
    board_entries = [t for t in targets if t.get("mode") == "boards"]
    targets = [t for t in targets if t.get("mode") != "boards"]
    feed_urls = {t.get("url") for t in targets if t.get("mode") == "feed"}
    # Company job boards found through the feeds: listed every run (so postings they queued
    # stay this config's), fetched only when due.
    board_meta = _board_meta(state)
    try:
        jibe.learn(board_meta["known"])  # (which addresses are one iCIMS customer's, for job_keys)
    except Exception:
        log.exception("  Could not load what's known about the iCIMS (Jibe) sites")
    loaded_board_meta = copy.deepcopy(board_meta)
    board_targets, boards_now, fetched = [], False, {}
    board_unreachable: set = set()  # (boards not read because their platform couldn't be reached: sources.alarms)
    # (a full check counts from when it starts, not from the run's end once Workday is read: at the
    # run's end, the next run, 30 minutes on, would find the hour not up, and the check would come every 90)
    boards_started = datetime.now().isoformat(timespec="seconds")
    boards_on = bool(board_entries) and board_entries[0].get("enabled", True) is not False
    if board_entries:
        if len(board_entries) > 1:
            log.warning('Only the first "boards" entry in the config is used.')
        if not boards_on:
            log.info(f"Paused (\"enabled\": false): {board_entries[0].get('name') or 'company job boards'}")
        try:
            boards_now = boards_due(board_entries[0], board_meta)
            board_targets = plan_boards(board_entries[0], targets, state, board_meta, boards_now)
        except Exception:
            # The boards are extra: a problem with them mustn't stop everything else.
            log.exception("  Could not plan the company job boards, skipping them this run")
            board_targets, boards_now = [], False
    # All boards when due; boards new to the registry, or still to be caught up, right away
    # (their first check, which records what they list and emails only what's recent).
    to_fetch = [b for b in board_targets if boards_on and (boards_now or b["url"] not in state or b["_catch_up_since"])
                and _hours_since(board_meta["missing"].get(b["url"])) >= BOARD_MISSING_RETRY_HOURS]
    workable_due = any(_board_platform(b["url"]) == "workable" for b in to_fetch)
    to_fetch = [b for b in to_fetch if _board_platform(b["url"]) not in ("workable", "workday")]
    # Workday is read last, every run, as time allows (see boards/workday.py): your entries on a
    # Workday site, then the company sites (_workday_last, below).
    workday_sites = [b for b in board_targets if boards_on and _board_platform(b["url"]) == "workday"
                     and _hours_since(board_meta["missing"].get(b["url"])) >= BOARD_MISSING_RETRY_HOURS]
    if board_entries:
        reader.pause = _setting(board_entries[0], "workday_seconds_between_requests", workday.SECONDS_BETWEEN_REQUESTS, 0.5, 60)
    if workable_due and boards_now:  # (Workable's file changes hourly: new accounts wait for the next check)
        fetched.update(read_workable([b for b in board_targets if _board_platform(b["url"]) == "workable"], board_meta, state))
    if to_fetch:
        log.info(f"Checking {len(to_fetch)} of {sum(1 for b in board_targets if _board_platform(b['url']) != 'workday')} company job boards"
                 f"{'' if boards_now else ' (new ones, or catching up)'}...")
        catching_up = {b["url"] for b in to_fetch if b["_catch_up_since"]}
        # (a new Rippling board's jobs the email would keep get their dates: fetch_rippling_jobs)
        _RIPPLING_DATING_SPENT[0], _RIPPLING_DATING_OFF[0] = 0.0, False
        # (an iCIMS portal's postings it has recorded, and which its filters would keep: a new one lacking a place
        # or date gets them from its own page, boards/icims.py)
        for b in to_fetch:
            if _board_platform(b["url"]) == "icims":
                host = urlparse(b["url"]).netloc.lower()
                icims.SEEN[host] = {r["url"] for r in state.get(b["url"]) or [] if isinstance(r, dict) and isinstance(r.get("url"), str)}
                icims.WANTED[host] = (lambda job, b=b: _title_wanted(b, job, role_patterns)
                                      and bool(split_new_jobs([job], b.get("keyword_filters", keywords), role_patterns)[0]))
        _RIPPLING_DATING.update({b["url"]: (lambda job, b=b: _title_wanted(b, job, role_patterns)
                                            and not (b.get("us_only", us_only) and is_outside_us(job))
                                            and bool(split_new_jobs([job], b.get("keyword_filters", keywords), role_patterns)[0]))
                                 for b in to_fetch if b["_catch_up_since"] and _board_platform(b["url"]) == "rippling"})
        # (a Jibe site's ETag only once it's known to list newest first: boards/jibe.py, etag_ok)
        unverified = {i["url"] for i in board_meta["known"].values() if isinstance(i, dict)
                      and _board_platform(i.get("url", "")) == "jibe" and not jibe.etag_ok(i)}
        # (in a new order each check, _board_order; but the iCIMS portals with the most postings recorded first, of those
        # its last check read: a big one, read page by page, mustn't be left to the end; one the last check couldn't read
        # keeps its place in the new order, so an outage is tried through other portals each check, and after it, those
        # read since go first)
        to_fetch = _board_order(to_fetch)
        to_fetch.sort(key=lambda b: -len(state.get(b["url"]) or []) if _board_platform(b["url"]) == "icims"
                      and not (board_meta["known"].get(b["_board_key"]) or {}).get("failed_at") else 0)
        fetched.update(fetch_boards(to_fetch, {u: e for u, e in board_meta["etags"].items()
                                               if u in state and u not in catching_up and u not in unverified},
                                    board_unreachable))
        _RIPPLING_DATING.clear()
        try:
            jibe.learn(board_meta["known"], fetched)  # (a Jibe site read for the first time: its client and portals)
        except Exception:
            log.exception("  Could not note what this run's reads say about the iCIMS (Jibe) sites")
        try:
            _note_moved_portals(board_meta["known"], datetime.now().date().isoformat())
            _note_portal_reads(board_meta["known"], fetched)
        except Exception:
            log.exception("  Could not note the iCIMS portals that moved")
        for b in to_fetch:  # (a portal read only up to icims.MAX_PAGES: what it didn't reach isn't gone)
            if _board_platform(b["url"]) == "icims" and urlparse(b["url"]).netloc.lower() in icims.CAPPED:
                b.pop("_forget_gone_days", None)
    # Everything on Workday last: once Workday's browser is started it stays open to the end of the run,
    # and no "browser" entry (fetch_browser) can be read while it is open (boards/browser.py).
    targets = _workday_last(targets + board_targets)
    board_urls = {b["url"] for b in board_targets}
    # (a company's other Jibe site, skipped for the one read: what it recorded without showing you doesn't hide a
    # posting either, and what it queued is still this config's)
    seen_board_urls = board_urls | {u for b in board_targets for u in b.get("_twins") or ()}
    if board_entries:  # (and the same for an iCIMS portal not read now: its company's Jibe site is, or it moved)
        seen_board_urls |= {i["url"] for i in board_meta["known"].values() if _portal_skipped(i)}
    siblings = _sibling_urls(targets)
    # The postings waiting to be emailed are shared with any other config using the same
    # state.json; each config takes only those found by its own targets: the same link, or
    # (for postings this config file queued) the same name, so a posting still waiting when an
    # entry's link is edited (or one of a company's several entries is removed) is still emailed.
    this_config = _active_config_file
    own_urls = {t.get("url") for t in targets} | seen_board_urls
    own_names = {_entry_key(t.get("name")) for t in targets if t.get("url")} - {""}
    new_matches: list[dict] = []
    new_left_out: list[dict] = []
    first_checks: set[str] = set()
    board_seen: dict = {}  # (each board's unemailed records' _posting_ids, for _seen_on_its_board)
    boards_by_url = {b["url"]: b for b in board_targets}
    # Your entries that couldn't be read or found nothing (state[HEALTH_KEY]), and this run's news.
    health = state.get(HEALTH_KEY) if isinstance(state.get(HEALTH_KEY), dict) else {}
    health_updates: dict = {}

    for target in targets:
        name = target.get("name")
        url = target.get("url")
        if not name or not url:
            log.warning(f"Skipping target entry missing name/url: {target}")
            continue
        if target.get("enabled", True) is False:
            log.info(f"Paused (\"enabled\": false): {name}")
            continue
        is_board = bool(target.get("_board"))
        workday_entry = _is_workday_entry(target)
        if is_board and _board_platform(url) == "workday" and workday_sites:
            try:  # (all of them now, as time allows: every other target is done)
                place = _workday_place_wanted(workday_sites[0], keywords, role_patterns, us_only)
                fetched.update(_read_workday_sites(reader, workday_sites, board_entries[0], board_meta, state, feed_urls, place))
            except Exception:
                log.exception("  [workday] Could not read the company Workday sites this run")
            workday_sites = []
        if is_board:
            status, board_jobs, etag = fetched.get(url) or (None, None, None)
            if status != "ok":
                continue  # not due, unchanged since the last check, or not readable now
            target = {**target, "_prefetched": [{**job, "company": name} for job in board_jobs]}

        # One broken target (bad selector, unexpected API response) must not
        # stop the remaining targets from being checked, saved and emailed.
        first_check = url not in state
        is_feed = target.get("mode") == "feed"
        outcome: dict = {}
        try:
            with _problems_logged() as problems:
                if workday_entry:
                    place = _workday_place_wanted(target, keywords, role_patterns, us_only)
                    target = {**target, "_prefetched": workday.read_entry(reader, url, state.get(url), name, place),
                              "_new_within_days": workday.NEW_WITHIN_DAYS}
                elif not is_board and target.get("mode") == "api" and jibe.is_api_url(url):
                    # (your entry on a Jibe site: only its newest are read, as for a company's site, so an older
                    # posting that moves up into them isn't new)
                    target = {**target, "_new_within_days": jibe.NEW_WITHIN_DAYS}
                new_jobs, left_out = check_target(target, state, keywords, role_patterns, us_only, outcome)
        except Exception as exc:
            log.exception(f"  Failed to check {name}, skipping it this run")
            if not is_board:
                health_updates[url] = _health_record(health.get(url), name, None, problems + [repr(exc)], this_config)
            continue
        if not is_board:
            health_updates[url] = _health_record(health.get(url), name, outcome.get("found"), problems, this_config,
                                                 empty_ok=not is_feed and job_board_api_reader(url) is not None)
        if first_check and url in state:
            first_checks.add(url)
        if is_board:
            # Saved only now: if checking it failed, the next run must read it again.
            if etag:
                board_meta["etags"][url] = etag
            else:
                board_meta["etags"].pop(url, None)
            info = board_meta["known"].get(target.get("_board_key")) if target.get("_catch_up_since") else None
            if info is not None and url in _RIPPLING_UNDATED:
                # (a Rippling board whose dates couldn't all be had: dated again next run, a few times at most)
                info["dating_tries"] = int(info.get("dating_tries") or 0) + 1
            if info is not None and (url not in _RIPPLING_UNDATED or info["dating_tries"] >= RIPPLING_DATING_TRIES):
                if url in _RIPPLING_UNDATED:
                    log.info(f"  [rippling] {name}: no dates at {info['dating_tries']} tries; caught up without them")
                info.pop("dating_tries", None)
                info["caught_up"] = datetime.now().date().isoformat()
        if workday_entry:
            # A posting a new-grad list (or a company job board), or this entry under an earlier link (Workday
            # changed its path), already gave you isn't new here either: the same Workday requisition (_drop_repeats).
            given = {u: state.get(u) for u in feed_urls | board_urls | {url}}
            new_jobs, left_out = (_drop_repeats(jobs, given, url, feed_urls, board_urls, match_titles=False) for jobs in (new_jobs, left_out))
        if is_feed:
            new_jobs, left_out = (_drop_repeats(jobs, state, url, feed_urls, seen_board_urls) for jobs in (new_jobs, left_out))
            if new_jobs and _feed_new_within_days(target):
                # (a role its company's board already had when first checked, a week or more ago: that old)
                seen = [j for j in new_jobs if _seen_on_its_board(j, state, board_meta, boards_by_url, role_patterns,
                                                                  _feed_new_within_days(target), board_seen)]
                if seen:
                    log.info(f"  [boards] {len(seen)} of them were on their company's board when it was first checked")
                    seen_ids = {id(j) for j in seen}
                    new_jobs = [j for j in new_jobs if id(j) not in seen_ids]
                    left_out = left_out + [{**j, "reason": "seen on its company board (there at its first check, "
                                                           f"{_feed_new_within_days(target):g}+ days ago)"} for j in seen]
            # (a row moved to left out for its age isn't one you were shown: _drop_repeats doesn't match other
            # lists' postings to it by title)
            old_ids = {compute_job_id(j) for j in left_out if str(j.get("reason", "")).startswith(("old", "seen on its company board"))}
            if old_ids and isinstance(state.get(url), list):
                state[url] = [{**j, OLD_MARK: True} if isinstance(j, dict) and isinstance(j.get("url"), str)
                              and compute_job_id(j) in old_ids else j for j in state[url]]
        elif is_board:
            # A board's left-out postings aren't listed (see below), so only its matches are checked.
            new_jobs, left_out = _drop_repeats(new_jobs, state, url, feed_urls, seen_board_urls, match_titles=False), []
        elif siblings.get(url):
            found = len(new_jobs) + len(left_out)
            # Another entry listing a posting as left out doesn't stop this one emailing it.
            new_jobs = _drop_seen_by(new_jobs, state, siblings[url], (SHOWN_AS_MATCH,))
            left_out = _drop_seen_by(left_out, state, siblings[url], (SHOWN_AS_MATCH, SHOWN_AS_LEFT_OUT))
            if found > len(new_jobs) + len(left_out):
                log.info(f"  [same company] {found - len(new_jobs) - len(left_out)} of them were already "
                         f"found through another {name} entry")
        # "group" is the heading the posting is listed under in emails.
        for job in new_jobs:
            new_matches.append({**job, "group": _group_name(job, name, is_feed), "source": url, "source_name": name,
                                "source_config": this_config})
        # A company job board's left-out postings (mostly senior roles and internships at
        # hundreds of companies) are only counted, so they don't flood the left-out list.
        list_left_out = show_left_out and not is_board
        if list_left_out:
            new_left_out.extend({**job, "group": _group_name(job, name, is_feed)} for job in left_out)
        if not is_feed:
            _mark_reported(state, url, new_jobs, SHOWN_AS_MATCH)
            if list_left_out:
                _mark_reported(state, url, left_out, SHOWN_AS_LEFT_OUT)

    # Every posting found is recorded as seen right away; the ones to email wait in pools
    # in state.json until an email lists them. Save only the targets this run changed,
    # so another monitor process saving its own targets at the same time isn't
    # overwritten. A target's first check is saved only if no other process recorded
    # that target first (its earlier listing is kept, so nothing posted in between is lost).
    changed = {url: jobs for url, jobs in state.items() if not url.startswith("_") and loaded_state.get(url) != jobs}
    baselines = {url: jobs for url, jobs in changed.items() if url in first_checks}
    updates = {url: jobs for url, jobs in changed.items() if url not in baselines}
    # Job codes of Workable accounts not matched yet, from every Workable link the lists hold now.
    found: dict[str, list] = {}
    for link in _LIST_WORKABLE_LINKS:
        board, code = board_api_url(link), workable.job_code(link)
        if board and code and code not in found.setdefault(_url_key(board[1]), []):
            found[_url_key(board[1])].append(code)
    workable.remember_codes(board_meta["known"], found)
    if fetched or boards_now:
        _finish_board_check(board_meta, fetched, board_urls, full=boards_now, started=boards_started)
    if board_entries:
        page = format_boards_page(board_meta, board_targets)
        if not boards_page_path().exists() or boards_page_path().read_text(encoding="utf-8") != page:
            save_text(boards_page_path(), page)
    boards_changed = board_meta != loaded_board_meta
    # Entries of this config that are gone from it, or paused ("enabled": false, as the README
    # says to do with a site that refuses us), aren't reported any more; nor is one whose link
    # is now read as a company board (a removed entry on a board the lists link: xAI's).
    checked_urls = {t.get("url") for t in targets if t.get("enabled", True) is not False and not t.get("_board")}
    health_updates.update({url: None for url, rec in health.items() if isinstance(rec, dict)
                           and rec.get("config") == this_config and url not in checked_urls})
    health_updates = {url: rec for url, rec in health_updates.items() if rec != health.get(url)}
    problems = broken_checks({**health, **health_updates}, checked_urls)
    if problems:
        log.warning(f"[health] {len(problems)} of your entries aren't working: "
                    + "; ".join(f"{p['name']} ({p['why']})" for p in problems))
    now = datetime.now()
    entries_checked = sum(1 for t in targets if not t.get("_board") and t.get("mode") != "feed"
                          and t.get("url") and t.get("enabled", True) is not False)
    entry = board_entries[0] if board_entries else {}
    try:
        # (extra: a problem here mustn't stop the run or its email)
        source_record = _note_sources(state, loaded_state, this_config, targets, board_entries, board_meta, loaded_board_meta,
                                      fetched, boards_now, boards_on, new_matches, new_left_out, entries_checked, problems, now,
                                      board_unreachable)
        found_alarms = sources.alarms(
            source_record, now, board_meta.get("checked_at"), boards_on and bool(board_entries),
            workday_on=_setting(entry, "workday_minutes_per_run", workday.MINUTES_PER_RUN, 0, workday.RUN_MINUTES) > 0
            and "workday" in set(entry.get("platforms") or ()),
            every_hours=_setting(entry, "every_hours", 1, 0, 24 * 7))
    except Exception:
        log.exception("[sources] Could not note this run's sources")
        source_record, found_alarms = None, []
    if found_alarms:
        log.warning(f"[sources] {len(found_alarms)} may have stopped working: "
                    + "; ".join(f"{a['name']} ({a['why']})" for a in found_alarms))
    record = dict(alerts_add=new_matches, pending_add=new_left_out, left_out_log_add=new_left_out,
                  boards=board_meta if boards_changed else None, health=health_updates,
                  sources=(this_config, source_record) if source_record is not None else None)

    def daily_check(pending_now: int) -> bool:
        if source_record is None:
            return True
        return _send_daily_check(config, source_record, now, board_targets if boards_on else [], board_meta,
                                 entries_checked, problems, found_alarms, pending_now)

    pooled = [p for p in state.get(ALERT_POOL_KEY) or []
              if "source" not in p or p["source"] in own_urls
              or (p.get("source_config") == this_config and _entry_key(p.get("source_name")) in own_names)]
    alerts = _dedupe_jobs(pooled + new_matches)
    pending = _dedupe_jobs(list(state.get(PENDING_LEFT_OUT_KEY) or []) + new_left_out)
    hours_since_email = _hours_since(state.get(LAST_EMAIL_KEY))
    alerts_due = bool(alerts) and hours_since_email >= email_every_hours - EMAIL_DUE_TOLERANCE_MINUTES / 60
    digest_due = bool(pending) and hours_since_email >= digest_hours
    if not alerts_due and not digest_due:
        if alerts:
            log.info(f"{len(alerts)} matching posting(s) waiting for the next email "
                     f"(at most one email every {email_every_hours:g} hours).")
        if pending:
            log.info(f"{len(pending)} posting(s) left out by the filters will be summarised in the next email.")
        if not alerts:
            log.info("No new postings found across all targets.")
        daily_ok = daily_check(len(alerts))
        save_state(updates, baselines, **record)  # (always: the run itself is noted, sources.note_run)
        return daily_ok

    all_new = _group_by_company(alerts)
    summary = summarize_left_out(pending, role_patterns)
    left_out_report = _group_by_company(summary["listed"]) if pending else None
    top = pick_top(alerts, config.get("top_picks", TOP_PICKS), feed_urls, role_patterns)
    report = format_plain_report(all_new, left_out_report, left_out_summary=summary if pending else None, problems=problems,
                                 alarms=found_alarms, top=top)
    print_console_safe("\n" + report)
    result = send_email(config, all_new, left_out=left_out_report, left_out_summary=summary if pending else None,
                        problems=problems, alarms=found_alarms, top=top)
    if not result:
        delivered = result.delivered() if isinstance(result, SendResult) else []
        if delivered:
            # Some parts went out before sending failed: their roles aren't emailed again; the rest (and the
            # left-out list, in the last part) wait for the next run, which is due at once (last_email unchanged).
            shown = {compute_job_id(j) for j in delivered}
            _note_email_safely(source_record, now, len(delivered), 0, result.sent)
            save_state(updates, baselines, alerts_add=[j for j in new_matches if compute_job_id(j) not in shown],
                       alerts_shown=shown, pending_add=new_left_out, left_out_log_add=new_left_out,
                       boards=record["boards"], health=health_updates, sources=record["sources"])
            log.error(f"Only {result.sent} of the email's {len(result.parts)} parts were sent; the other "
                      f"{len(alerts) - len(shown)} postings are kept and the next run will send them.")
            return False
        # Everything stays in the pools, so the next run tries again (even if a
        # posting has left its careers page by then).
        save_state(updates, baselines, **record)
        log.error("The email wasn't sent; its postings are kept and the next run will try again.")
        return False

    _note_email_safely(source_record, now, len(alerts), len(pending), len(result.parts) if isinstance(result, SendResult) else 1)
    daily_ok = daily_check(0)
    save_state(
        updates,
        baselines,
        pending_shown={compute_job_id(p) for p in pending},
        alerts_shown={compute_job_id(p) for p in alerts},
        left_out_log_add=pending,  # everything the email summarised is on left_out.md
        boards=board_meta if boards_changed else None,
        health=health_updates,
        # Needed to space out emails and digests; configs using neither don't record it.
        last_email=datetime.now().isoformat(timespec="seconds") if show_left_out or email_every_hours else None,
        sources=record["sources"],
    )
    return daily_ok


def _note_email_safely(record: dict | None, now: datetime, roles: int, left_out: int, parts: int):
    if record is not None:
        try:
            sources.note_email(record, now, roles=roles, left_out=left_out, parts=parts)
        except Exception:
            log.exception("[sources] Could not note the email")


def _note_sources(state: dict, loaded_state: dict, config_id: str, targets: list[dict], board_entries: list[dict],
                  board_meta: dict, loaded_board_meta: dict, fetched: dict, boards_now: bool, boards_on: bool,
                  matches: list, left_out: list, entries: int, problems: list, now: datetime,
                  unreachable: set | frozenset = frozenset()) -> dict:
    """This config's sources record (sources.py) with this run noted: the run's numbers, which
    new-grad lists added postings, and when the lists used to find companies were last read.
    unreachable: the boards not read because their platform couldn't be reached (fetch_boards)."""
    saved = state.get(SOURCES_KEY) if isinstance(state.get(SOURCES_KEY), dict) else {}
    record = sources.record_of(saved.get(config_id))
    feeds = [t for t in targets if t.get("mode") == "feed" and t.get("url") and t.get("enabled", True) is not False]
    for feed in feeds:
        rows = state.get(feed["url"])
        if not isinstance(rows, list):
            continue  # (not read yet: its health says why)
        before = {compute_job_id(r) for r in loaded_state.get(feed["url"]) or [] if isinstance(r, dict) and r.get("url")}
        added = any(compute_job_id(r) not in before for r in rows if isinstance(r, dict) and r.get("url"))
        newest = max((str(r.get("first_seen")) for r in rows if isinstance(r, dict) and r.get("first_seen")), default=None)
        sources.note_feed(record, feed["url"], feed.get("name") or feed["url"], added, now, newest)
    entry = board_entries[0] if board_entries else {}
    lists = [i for i in entry.get("find_companies_in") or [] if isinstance(i, dict) and i.get("url")] if boards_on else []
    for item in lists:
        sources.note_list(record, item["url"], item.get("name") or item["url"], (board_meta.get("list_read") or {}).get(item["url"]))
    sources.forget_gone(record, {f["url"] for f in feeds}, {i["url"] for i in lists})
    counts = sources.board_counts({u: r for u, r in fetched.items() if _board_platform(u) != "workday"}, _board_platform,
                                  unreachable) if boards_now and boards_on else None
    for url in (board_meta.get("missing") or {}) if counts is not None else ():
        # (a board that answered 404 lately isn't read for a day: still counted, as "not found", so a platform
        # whose every board answers 404, an API that moved, is warned about)
        if url not in fetched and _board_platform(url) != "workday":
            platform_counts = counts.setdefault(_board_platform(url), {})
            platform_counts["missing"] = platform_counts.get("missing", 0) + 1
    workday_ran = (board_meta.get("workday") or {}).get("at") != (loaded_board_meta.get("workday") or {}).get("at")
    paused = not entry or _setting(entry, "workday_minutes_per_run", workday.MINUTES_PER_RUN, 0, workday.RUN_MINUTES) <= 0
    sources.note_run(record, now, boards=counts, workday=board_meta.get("workday") if workday_ran and not paused else None,
                     matches=len(matches), left_out=len(left_out), entries=entries, failing=len(problems))
    return record


def _send_daily_check(config: dict, record: dict, now: datetime, board_targets: list[dict], board_meta: dict,
                      entries: int, problems: list, found_alarms: list, pending: int) -> bool:
    """The daily "still running" email (sources.summary), when due ("daily_check_hour_utc" in the
    config: from that hour of the day, UTC on GitHub; absent or false: never). False if it couldn't
    be sent (the next run tries again)."""
    hour = config.get("daily_check_hour_utc")
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    if hour is None or hour is False or not sources.summary_due(record, now, hour, now_utc):
        return True
    platforms = Counter(_board_platform(b["url"]) for b in board_targets)
    day_ago = now - timedelta(hours=24)
    read_day = sum(1 for info in (board_meta.get("known") or {}).values() if isinstance(info, dict)
                   and _board_platform(str(info.get("url"))) == "workday"
                   and (sources._when(info.get("read_at")) or datetime.min) >= day_ago)
    facts = {"boards": {p: n for p, n in platforms.items() if p != "workday"}, "workday_sites": platforms.get("workday", 0),
             "workday_read_day": read_day, "entries": entries, "pending": pending,
             "boards_checked_at": board_meta.get("checked_at")}
    subject, plain, html = sources.summary(record, now, facts, found_alarms, _problem_lines(problems), now_utc)
    print_console_safe("\n" + plain)
    if send_messages(config, [(subject, plain, html)]) == 1:
        record["summary_at"] = now.isoformat(timespec="seconds")
        record["summary_day"] = now_utc.date().isoformat()
        return True
    log.error("The daily check email wasn't sent; the next run tries again.")
    return False


# ===================================================================
# Health: telling you when one of your entries stops working
# ===================================================================
class _ProblemCollector(logging.Handler):
    def __init__(self, messages: list):
        super().__init__(logging.WARNING)
        self.messages = messages

    def emit(self, record):
        try:
            self.messages.append(record.getMessage())
        except Exception:
            pass


@contextmanager
def _problems_logged():
    """The warnings and errors logged meanwhile, as a list of messages."""
    messages: list[str] = []
    handler = _ProblemCollector(messages)
    log.addHandler(handler)
    try:
        yield messages
    finally:
        log.removeHandler(handler)


def _problem_reason(messages: list[str]) -> str:
    """Why an entry couldn't be read, in plain words, from what was logged while checking it."""
    text = " ".join(messages)
    if re.search(r"\b429\b|Too Many Requests", text):
        return "the site is refusing us (429: too many requests)"
    if re.search(r"\b403\b|Forbidden|bot protection", text):
        return "the site is refusing access (403)"
    if re.search(r"\b404\b|Not Found", text):
        return "the page is gone (404)"
    if re.search(r"\b5\d\d\b(?: Server Error)", text):
        return "the site had an error (5xx)"
    if re.search(r"[Tt]imeout|timed out", text):
        return "the page didn't load in time"
    return "it couldn't be read"


def _health_record(previous, name: str, found, messages: list[str], config_id, empty_ok: bool = False) -> dict | None:
    """An entry's health after a check that found `found` postings (None: unreadable): None if
    it worked (or found nothing and empty_ok: a job-board API's empty list is a real answer),
    else {"name", "kind" ("failed"/"empty"), "why", "since", "config"}, keeping "since" from the
    previous record while the problem is the same kind."""
    if found or (found == 0 and empty_ok):
        return None
    kind = "empty" if found == 0 else "failed"
    previous = previous if isinstance(previous, dict) else {}
    since = previous.get("since") if previous.get("kind") == kind else None
    return {"name": name, "kind": kind,
            "why": "it found no postings (the page may have changed)" if kind == "empty" else _problem_reason(messages),
            "since": since or datetime.now().isoformat(timespec="seconds"), "config": config_id}


def broken_checks(health: dict, urls) -> list[dict]:
    """Your entries (among urls) that have failed for HEALTH_FAILED_HOURS or found nothing for
    HEALTH_EMPTY_HOURS: [{"name", "url", "why", "since"}], longest-broken first."""
    out = []
    for url, rec in (health or {}).items():
        if url not in urls or not isinstance(rec, dict):
            continue
        hours = HEALTH_EMPTY_HOURS if rec.get("kind") == "empty" else HEALTH_FAILED_HOURS
        if _hours_since(rec.get("since")) != float("inf") and _hours_since(rec.get("since")) >= hours:
            out.append({"name": rec.get("name") or url, "url": url, "why": rec.get("why") or "", "since": rec.get("since")})
    return sorted(out, key=lambda p: (str(p["since"]), str(p["name"])))


def _problem_lines(problems: list[dict]) -> list[str]:
    lines = []
    for p in problems:
        try:
            since = datetime.fromisoformat(str(p["since"])).strftime("%b %d")
        except ValueError:
            since = "a while"
        lines.append(f"{p['name']}: {p['why']}, since {since}")
    return lines


PROBLEMS_HELP = ("Their postings may still reach you through the new-grad lists. To fix one, see "
                 "\"Fixing an entry that stopped working\" in the README; to stop the warning, pause it with \"enabled\": false.")


def _read_workday_sites(reader, sites: list[dict], entry: dict, meta: dict, state: dict, feed_urls: set,
                        place=None) -> dict:
    """Read the registry's Workday sites (boards/workday.py) as time allows, most overdue first;
    each one tried is noted in the registry (workday.note), and the run's summary goes in meta["workday"].
    place: which postings to ask Workday the place of (_workday_place_wanted)."""
    linked = workday.newest_links((r.get("url"), r.get("first_seen")) for f in feed_urls
                                  for r in state.get(f) or [] if isinstance(r, dict))
    sites = workday.order(sites, meta["known"], linked)
    seen = {b["url"]: {workday.posting_key(r["url"]) for r in state.get(b["url"]) or [] if isinstance(r, dict) and r.get("url")}
            for b in sites if not b["_catch_up_since"]}
    log.info(f"Reading up to {len(sites)} company Workday sites...")
    # (the setting, up to RUN_MINUTES; and whatever it says, the reader starts no site once the run is RUN_MINUTES old)
    minutes = _setting(entry, "workday_minutes_per_run", workday.MINUTES_PER_RUN, 0, workday.RUN_MINUTES)
    results, summary = workday.read_sites(reader, sites, seen, minutes, known=meta["known"], place=place)
    now = datetime.now().isoformat(timespec="seconds")
    workday.note(meta["known"], sites, results, now, reader.whys)
    meta["workday"] = {**summary, "at": now}
    return results


def _setting(entry: dict, key: str, default: float, low: float, high: float) -> float:
    """A number from a config entry, kept between low and high (default if missing or not a number)."""
    try:
        value = float(entry.get(key, default))
    except (TypeError, ValueError):
        return default
    return min(max(value, low), high) if value == value else default


def _board_meta(state: dict) -> dict:
    """A copy of what state.json keeps about the company job boards."""
    meta = state.get(BOARDS_KEY) if isinstance(state.get(BOARDS_KEY), dict) else {}
    def part(key):
        return copy.deepcopy(meta[key]) if isinstance(meta.get(key), dict) else {}
    return {"checked_at": meta.get("checked_at"), "known": part("known"), "etags": part("etags"),
            "list_etags": part("list_etags"), "missing": part("missing"), "workable": part("workable"),
            "workday": part("workday"), "greenhouse_sites": part("greenhouse_sites"), "list_read": part("list_read")}


def _finish_board_check(meta: dict, fetched: dict, board_urls: set, full: bool, started: str | None = None):
    """Note this check of the company job boards in meta (full: all were due, from `started`), and log it."""
    now = datetime.now().isoformat(timespec="seconds")
    for url, (status, _, _) in fetched.items():
        if status == "missing":
            meta["missing"][url] = now
        elif status in ("ok", "unchanged"):
            meta["missing"].pop(url, None)
    if full:
        meta["checked_at"] = started or now
    meta["etags"] = {u: e for u, e in meta["etags"].items() if u in board_urls}
    meta["missing"] = {u: t for u, t in meta["missing"].items() if u in board_urls}
    counts = Counter(status for status, _, _ in fetched.values())
    log.info(f"[boards] {counts['ok']} read, {counts['unchanged']} unchanged since the last check, "
             f"{counts['missing']} not found, {counts['failed']} could not be read this time.")


def _group_name(job: dict, target_name: str, is_feed: bool) -> str:
    if is_feed and job.get("company"):
        return f"{job['company']} (via {target_name})"
    return target_name


def _title_key(title) -> str:
    return re.sub(r"[^a-z0-9]+", " ", unicodedata.normalize("NFKC", str(title or "")).lower()).strip()


FEED_TITLE_MATCH_DAYS = 14


def _drop_repeats(jobs: list[dict], state: dict, current_url: str, feed_urls: set,
                  board_urls=frozenset(), match_titles: bool = True) -> list[dict]:
    """A feed's (or company job board's) new postings minus those already recorded: by any
    target (same link, or the same job number under another link, see job_keys), including
    this one under an earlier link; or, with match_titles, by another feed in the last two
    weeks with the same company and title (feeds link the same job differently).

    What another company job board (board_urls) recorded without showing you (its first
    check, a non-tech title, a posting outside the US) doesn't count: the feeds list postings
    a day or two late, so a board's first check would otherwise hide them.

    A Greenhouse posting of a job you've already been shown (the same GREENHOUSE_JOB_KEY,
    e.g. the same role on a company's main and campus boards) isn't new either."""
    if not jobs:
        return jobs
    batch_ids = {compute_job_id(j) for j in jobs}
    cutoff = (datetime.now() - timedelta(days=FEED_TITLE_MATCH_DAYS)).date().isoformat()
    known_ids, known_keys, known_titles, shown_jobs = set(), set(), set(), set()
    for url, seen in state.items():
        if url.startswith("_") or not isinstance(seen, list):
            continue
        for job in seen:
            if not isinstance(job, dict) or not job.get("url"):
                continue
            if url in board_urls and url != current_url and not job.get(REPORTED_MARK):
                continue
            job_id = compute_job_id(job)
            if url == current_url and job_id in batch_ids:
                continue  # these new postings themselves (already merged into this feed's list)
            known_ids.add(job_id)
            keys = job_keys(job["url"])
            if url == current_url and url not in feed_urls and not job.get(REPORTED_MARK):
                # This entry's (or board's) own posting that it recorded without showing you
                # (outside the US, say) is another posting: sharing its Workday requisition
                # ("-1" for another city) doesn't make a new one a repeat.
                keys = {key for key in keys if key[0] != "wd"}
            known_keys |= keys
            if job.get(REPORTED_MARK) and job.get(GREENHOUSE_JOB_KEY):
                shown_jobs.add(str(job[GREENHOUSE_JOB_KEY]))
            if match_titles and url in feed_urls and url != current_url and str(job.get("first_seen", "")) >= cutoff \
                    and not job.get(OLD_MARK):
                known_titles.add((company_key(job.get("company")), _title_key(job.get("title"))))
    fresh = []
    for job in jobs:
        keys = job_keys(job["url"])
        title = (company_key(job.get("company")), _title_key(job.get("title")))
        if compute_job_id(job) in known_ids or keys & known_keys or title in known_titles \
                or (job.get(GREENHOUSE_JOB_KEY) and str(job[GREENHOUSE_JOB_KEY]) in shown_jobs):
            continue
        fresh.append(job)
        known_keys |= keys  # the same job twice in this batch (two links) is listed once
    return fresh


def _entry_key(name) -> str:
    """An entry's name reduced for comparison, in any script: case, punctuation, spaces and
    endings like "Inc" ignored ("ACME, Inc." -> "acme"). Empty if the name has no letters or
    digits."""
    text = unicodedata.normalize("NFKC", str(name or "")).casefold().replace("&", " and ")
    words = re.sub(r"[\W_]+", " ", text).split()
    while len(words) > 1 and words[-1] in _COMPANY_SUFFIXES:
        words.pop()
    return "".join(words)


def _sibling_urls(targets: list[dict]) -> dict[str, set[str]]:
    """For each company entry, the URLs of the other entries for the same company (the same
    name, see _entry_key). A company can be checked through several links (say its new-grad
    page and its full US list), and a posting one of them has already shown you isn't new
    under another (see _drop_seen_by). Paused entries stay in their company's group, so what
    they showed before isn't emailed again."""
    groups: dict[str, set[str]] = {}
    for t in targets:
        key = _entry_key(t.get("name"))
        if t.get("mode") == "feed" or not key or not t.get("url"):
            continue
        groups.setdefault(key, set()).add(t["url"])
    return {url: urls - {url} for urls in groups.values() if len(urls) > 1 for url in urls}


def _posting_ids(url: str) -> set[tuple]:
    """The ids in a link that name exactly one posting: a Greenhouse job id, an Oracle site's
    requisition number (also in your Goldman Sachs and Uber entries' links, see oracle.FRONT_ENDS),
    or the posting id of an Ashby or Lever link (the part after the board name; some boards are
    named by a company-wide id, which isn't one). Other numbers job_keys finds can be shared: Apple
    uses one number for a role in several cities, and a Workday requisition can be posted twice."""
    host = urlparse(str(url or "").strip().lower()).netloc
    ats = host.endswith(".ashbyhq.com") or host.endswith(".lever.co") or host == rippling.HOST
    return {key for key in job_keys(url)
            if key[0] in ("gh", "workable", "sr", "oracle", "jibe", "icims", "gem") or (key[0] == "uuid" and ats)}


def _mark_reported(state: dict, url: str, jobs: list[dict], shown_as: str):
    """Mark, in this entry's saved list, the postings it found new for you and how they are
    shown (SHOWN_AS_MATCH: queued for the email; SHOWN_AS_LEFT_OUT: for its left-out list),
    so another entry for the same company doesn't show them again. The mark is set when the
    posting is queued; the queue itself delivers it (even after a failed email, or this
    entry's link being edited)."""
    ids = {compute_job_id(j) for j in jobs}
    if ids and isinstance(state.get(url), list):
        state[url] = [{**j, REPORTED_MARK: shown_as}
                      if isinstance(j, dict) and isinstance(j.get("url"), str) and compute_job_id(j) in ids
                      else j for j in state[url]]


def _drop_seen_by(jobs: list[dict], state: dict, urls, shown_as) -> list[dict]:
    """These new postings minus those one of these targets (another entry for the same
    company) has already found new for you and marked as shown in one of these ways
    (REPORTED_MARK in shown_as): the same link, or the same posting id under another link
    (_posting_ids).

    Only marked postings count. What an entry recorded without showing you (at its first
    check, skipped by its own filters, or saved before this check existed) hides nothing, so
    a posting is never lost to it, whatever the order of the entries, their filters, or one
    failing or being paused. The cost: a posting shown before the mark existed can be
    emailed once more by a new entry."""
    if not jobs:
        return jobs
    known_ids, known_keys = set(), set()
    for url in urls:
        seen = state.get(url)
        for job in seen if isinstance(seen, list) else []:
            if isinstance(job, dict) and isinstance(job.get("url"), str) and job.get(REPORTED_MARK) in shown_as:
                known_ids.add(compute_job_id(job))
                known_keys |= _posting_ids(job["url"])
    return [j for j in jobs if compute_job_id(j) not in known_ids and not _posting_ids(j["url"]) & known_keys]


def _dedupe_jobs(jobs: list[dict]) -> list[dict]:
    seen, unique = set(), []
    for job in jobs:
        job_id = compute_job_id(job)
        if job_id not in seen:
            seen.add(job_id)
            unique.append(job)
    return unique


def _group_by_company(jobs: list[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for job in jobs:
        grouped.setdefault(job.get("group") or job.get("company") or "Other", []).append(job)
    return grouped


def _email_every_hours(config: dict) -> float:
    """Hours between alert emails (0 = email every run that finds something)."""
    value = config.get("email_every_hours", 0)
    try:
        hours = float(value)
        if hours >= 0:
            return hours
    except (TypeError, ValueError):
        pass
    log.warning(f"email_every_hours is {value!r}, not a number of hours; emailing every run.")
    return 0.0


def _digest_hours(config: dict) -> float:
    value = config.get("filtered_digest_hours", 24)
    try:
        hours = float(value)
        if hours >= 0:
            return hours
    except (TypeError, ValueError):
        pass
    log.warning(f"filtered_digest_hours is {value!r}, not a number of hours; using 24.")
    return 24.0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Monitor job postings from configured targets.")
    parser.add_argument(
        "--config",
        dest="config",
        default=None,
        help="Path to config file (relative to workspace or absolute).",
    )
    parser.add_argument(
        "--interval-minutes",
        dest="interval_minutes",
        type=float,
        default=0,
        help="Run repeatedly every N minutes (0 = run once).",
    )
    args = parser.parse_args()
    if args.interval_minutes and args.interval_minutes > 0:
        interval_seconds = max(1, int(args.interval_minutes * 60))
        log.info(f"Starting periodic mode: every {args.interval_minutes} minute(s)")
        while True:
            try:
                run(args.config)
            except Exception:
                log.exception("Periodic run failed")
            log.info(f"Sleeping for {interval_seconds} second(s) before next run")
            time.sleep(interval_seconds)
    else:
        sys.exit(0 if run(args.config) else 1)
