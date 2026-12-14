"""iCIMS classic career portals: <name>.icims.com (General Dynamics Mission Systems, Charles Schwab, SAS,
Rambus, Susquehanna, Lennox, W.R. Berkley...; about 390 portals in the lists, linked like
careers-gdms.icims.com/jobs/72212/job).

A portal has no JSON API: its search page (api_url, page 0, then pr=1, 2...) lists its open postings,
20 or 50 a page, as cards with the title, the link (with the iCIMS job number), the place
("US-MA-Pittsfield": country, state, city) and, on some portals, the posting date. Portals list
their newest first (by job number, or by posting date), but a job number is given when the job is
created, not when it's posted, so a new posting can sit below older ones: a portal is read whole
(read_portal), up to MAX_PAGES pages (most have 1-8; a few big employers more, read only for their
newest). So a posting missing from a read may still be open on a big portal; none is forgotten for
that (job_monitor.FORGET_GONE_PLATFORMS). A posting seen for the first time whose card dates it more
than NEW_WITHIN_DAYS back isn't new (job_monitor's "_new_within_days").

A portal whose company also has an iCIMS Jibe site (boards/jibe.py: careers-amd.icims.com for
careers.amd.com) lists the same postings under the same numbers, so it isn't read; one that now
sends visitors to such a site (careers-ozk.icims.com to careers.ozk.com) has that site added to
the registry instead (moved_to).

Many portals show no place or date on their cards (Charles Schwab, SAS, Rambus): a posting not seen
before that the boards' filters would keep (WANTED) and that lacks either gets them from its own
page (its JobPosting data: datePosted and every place's addressCountry), at most DETAILS_PER_READ a
portal a read, so the US filter and the first check's catch-up can use them."""
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

MAX_PAGES = 10
NEW_WITHIN_DAYS = 7
DETAILS_PER_READ = 20

HOST = re.compile(r"^[a-z0-9-]+\.icims\.com$")
_JOB_PATH = re.compile(r"^/jobs/(\d+)(?:/|$)")
_REDIRECT = re.compile(r"location\.href\s*=\s*['\"](https?:[^'\"]+)['\"]")

# Portals found this run to send visitors to another site: host -> that site's address (job_monitor
# adds it to the registry, and stops reading the portal).
MOVED: dict[str, str] = {}
# Set by job_monitor before a run reads the portals: host -> the links of the postings the portal has
# recorded (SEEN), and host -> which postings the boards' filters would keep (WANTED: job -> bool).
SEEN: dict[str, set] = {}
WANTED: dict = {}


def _parse(link):
    try:
        return urlparse(str(link or "").strip())
    except ValueError:
        return None


def _host(parsed) -> str:
    return parsed.netloc.lower().split("@")[-1].split(":")[0] if parsed else ""


def portal_of(link) -> str | None:
    """The host of the iCIMS portal a link (a posting's, a search page's, or the board's own URL) is on."""
    parsed = _parse(link)
    host = _host(parsed)
    if not HOST.match(host) or not parsed.path.startswith("/jobs"):
        return None
    return host


def api_url(host: str, page: int = 0) -> str:
    """A page of a portal's search (page 0: its newest), as the portal's own page frames it."""
    return f"https://{host}/jobs/search?ss=1&in_iframe=1" + (f"&pr={page}" if page else "")


def is_api_url(url) -> bool:
    parsed = _parse(url)
    return bool(parsed) and bool(HOST.match(_host(parsed))) and parsed.path.rstrip("/") == "/jobs/search" \
        and "in_iframe=1" in parsed.query


def page_url(url) -> str:
    return f"https://{_host(_parse(url))}/jobs/search?ss=1"


def job_key(link) -> tuple | None:
    """("icims", portal host, job number) for a posting's link on a portal, else None."""
    if ".icims.com/jobs/" not in str(link or "").lower():  # (most links: quickly)
        return None
    parsed = _parse(link)
    host = _host(parsed)
    match = _JOB_PATH.match(parsed.path) if HOST.match(host) else None
    return ("icims", host, match.group(1)) if match else None


def _countries(places: list[str]) -> list[str]:
    """The countries of a card's places ("US-MA-Pittsfield", "CA-ON-Toronto", "US--Telework"): none
    if a place doesn't start with a two-letter country, so the US filter reads the places' text."""
    codes = [p.split("-", 1)[0].strip().upper() if re.match(r"^[A-Za-z]{2}-", p.strip()) else None for p in places]
    return [] if None in codes or not codes else list(dict.fromkeys(codes))


def jobs_from(html: str, host: str) -> list[dict]:
    """The postings on one search page: title, link (without the frame's in_iframe), places, their
    countries, and the card's posting date where the portal shows one."""
    soup = BeautifulSoup(html or "", "lxml")
    jobs = []
    for card in soup.select("li.iCIMS_JobCardItem, div.iCIMS_JobsTable div.row"):
        anchor = card.select_one("a.iCIMS_Anchor[href*='/jobs/'], a[href*='/jobs/']")
        href = anchor.get("href", "") if anchor else ""
        if not job_key(href) or job_key(href)[1] != host:
            continue
        title_tag = anchor.select_one("h3, h2") or anchor
        title = title_tag.get_text(" ", strip=True)
        if not title:
            continue
        parsed = _parse(href)
        query = {k: v for k, v in parse_qs(parsed.query).items() if k.lower() not in ("in_iframe", "mobile", "needsredirect")}
        url = f"https://{host}{parsed.path}" + ("?" + "&".join(f"{k}={v[0]}" for k, v in query.items()) if query else "")
        places = []
        for tag in card.select("div.iCIMS_JobHeaderTag, dl > div"):
            name, value = tag.select_one("dt"), tag.select_one("dd")
            if name and value and "location" in name.get_text(" ", strip=True).lower():
                places += [p.strip() for p in re.split(r"\s*[|;]\s*|\n", value.get_text("\n", strip=True)) if p.strip()]
        job = {"title": title[:200], "url": url, "location": "; ".join(dict.fromkeys(places))[:300],
               "countries": _countries(places)}
        for span in card.select("span[title]"):
            try:
                when = datetime.strptime(span["title"].strip(), "%m/%d/%Y %I:%M %p")
            except ValueError:
                continue
            job["posted"] = when.replace(tzinfo=timezone.utc).isoformat()
            break
        jobs.append(job)
    return jobs


def moved_to(html: str, host: str) -> str | None:
    """The site a portal's search page sends visitors to (a short page that only does that:
    careers-ozk.icims.com -> https://careers.ozk.com/careers-home/jobs), else None."""
    if not html or len(html) > 2000:
        return None
    match = _REDIRECT.search(html)
    target = match.group(1).replace("\\/", "/") if match else ""
    return target if target and _host(_parse(target)) not in ("", host) else None


def details(html: str) -> dict:
    """What a posting's own page says in its JobPosting data: "posted" (datePosted), "countries"
    (every place's addressCountry) and "location" (city, state, country of each)."""
    out: dict = {}
    for block in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html or "", re.S):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "JobPosting":
            continue
        try:
            when = datetime.fromisoformat(str(data.get("datePosted", "")).replace("Z", "+00:00"))
            out["posted"] = (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
        places = data.get("jobLocation") or []
        addresses = [p.get("address") for p in (places if isinstance(places, list) else [places])
                     if isinstance(p, dict) and isinstance(p.get("address"), dict)]
        countries = [str(a.get("addressCountry") or "").strip().upper() for a in addresses]
        if addresses and all(countries):
            out["countries"] = list(dict.fromkeys(countries))
            out["location"] = "; ".join(dict.fromkeys(", ".join(str(a[k]).strip() for k in ("addressLocality", "addressRegion", "addressCountry")
                                                               if a.get(k)) for a in addresses))[:300]
        break
    return out


def read_portal(host: str, get_page) -> list[dict] | None:
    """A portal's postings, its pages read in turn up to MAX_PAGES (get_page(url) -> the page's
    HTML, or None): None if its first page couldn't be read; [] (and MOVED noted) if it sends
    visitors elsewhere. Postings not seen before that lack a place or date get them from their own
    page (see the module's notes)."""
    html = get_page(api_url(host))
    if html is None:
        return None
    target = moved_to(html, host)
    if target:
        MOVED[host] = target
        return []
    jobs = jobs_from(html, host)
    size, page = len(jobs), 0
    seen = {job["url"] for job in jobs}
    while size and page + 1 < MAX_PAGES and f"pr={page + 1}" in html:
        page += 1
        html = get_page(api_url(host, page))
        more = [job for job in jobs_from(html, host) if job["url"] not in seen] if html else []
        if not more:
            break  # (what was read stands: a portal's postings aren't forgotten for missing from a read)
        jobs += more
        seen |= {job["url"] for job in more}
    recorded, wanted = SEEN.get(host, set()), WANTED.get(host)
    lacking = [job for job in jobs if job["url"] not in recorded and (not job["countries"] or not job.get("posted"))
               and wanted and wanted(job)]
    for job in lacking[:DETAILS_PER_READ]:
        found = details(get_page(job["url"] + ("&" if "?" in job["url"] else "?") + "in_iframe=1") or "")
        if found.get("countries") and not job["countries"]:
            job["countries"], job["location"] = found["countries"], job["location"] or found.get("location", "")
        if found.get("posted") and not job.get("posted"):
            job["posted"] = found["posted"]
    return jobs
