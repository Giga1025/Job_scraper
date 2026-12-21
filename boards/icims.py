"""iCIMS classic career portals: <name>.icims.com (General Dynamics Mission Systems, Charles Schwab, SAS,
Rambus, Susquehanna, Lennox, W.R. Berkley...; about 390 portals in the lists, linked like
careers-gdms.icims.com/jobs/72212/job).

A portal has no JSON API: its search page (api_url, page 0, then pr=1, 2...) lists its open postings,
20 or 50 a page, as cards with the title, the link (with the iCIMS job number), the place
("US-MA-Pittsfield": country, state, city) and, on some portals, the posting date. Most portals list
their newest first (by job number, or by posting date), but a job number is given when the job is
created, not when it's posted, so a new posting can sit below older ones, and some list A-Z
(Susquehanna): a portal is read whole (read_portal), up to MAX_PAGES pages (most have 1-8; all but
two of about 350 have at most 150). A read that stopped at MAX_PAGES (CAPPED) doesn't make what it
didn't reach gone; a whole read does (job_monitor forgets a posting missing from its portal for
FORGET_GONE_DAYS), and a page that can't be read fails the whole read. A posting seen for the first
time whose card dates it more than NEW_WITHIN_DAYS back isn't new (job_monitor's "_new_within_days").

A customer's portals (careers-vhb and careers2-vhb.icims.com) share its job numbers, so a posting on
two of them, or on one and the customer's Jibe site, is one posting (job_key: by customer).

A portal whose company also has an iCIMS Jibe site (boards/jibe.py: careers-amd.icims.com for
careers.amd.com) lists the same postings under the same numbers, so it isn't read; one that now
sends visitors to such a site (careers-ozk.icims.com to careers.ozk.com) has that site added to
the registry instead (moved_to).

Many portals show no place or date on their cards (Charles Schwab, SAS, Rambus): a posting not seen
before that the boards' filters would keep (WANTED) and that lacks either gets them from its own
page (its JobPosting data: datePosted and every place's addressCountry), at most DETAILS_PER_READ a
portal a read (the highest job numbers first), so the US filter and the first check's catch-up can
use them. A page without a real date says "now minus two years" (iCIMS's placeholder), and one
without a real country "UNAVAILABLE": neither is taken."""
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import lxml.html

MAX_PAGES = 150
NEW_WITHIN_DAYS = 7
DETAILS_PER_READ = 20
PAGE_TRIES = 2  # (a page that fails is asked for once more before the read fails)
RETENTION = 2 * MAX_PAGES * 50  # (postings kept per portal: twice the most a read can list, 50 a page)
OLDEST_DATE_DAYS = 300  # (a page's datePosted further back than this is iCIMS's placeholder: no date)
_NO_PLACE = {"UNAVAILABLE", "N/A", "NONE", "NULL", "UNKNOWN"}
# Card fields named for a place that aren't one ("Location Type": Hybrid; "Work Location": Onsite) or are
# only part of one (an address, a postal code, a site's own name)
_NOT_A_PLACE = re.compile(r"type|classification|detail|multi|postal|zip|address|external id|work location|seat|"
                          r"name linked|org data|brand", re.I)

HOST = re.compile(r"^[a-z0-9-]+\.icims\.com$")
_JOB_PATH = re.compile(r"^/jobs/(\d+)(?:/|$)")
_REDIRECT = re.compile(r"location\.href\s*=\s*['\"](https?:[^'\"]+)['\"]")

# Portals found this run to send visitors to another site: host -> that site's address (job_monitor
# adds it to the registry, and stops reading the portal); and those whose read stopped at MAX_PAGES.
MOVED: dict[str, str] = {}
CAPPED: set = set()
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


def customer(host: str) -> str:
    """The iCIMS customer a portal belongs to, by the name after the portal's own: careers-vhb and
    careers2-vhb.icims.com are VHB's ("vhb"), and list the same job under the same number."""
    label = str(host or "").lower().split(".")[0]
    return label.split("-", 1)[1] if "-" in label else label


def job_key(link) -> tuple | None:
    """("icims", the portal's customer, job number) for a posting's link on a portal, else None."""
    if ".icims.com/jobs/" not in str(link or "").lower():  # (most links: quickly)
        return None
    parsed = _parse(link)
    host = _host(parsed)
    match = _JOB_PATH.match(parsed.path) if HOST.match(host) else None
    return ("icims", customer(host), match.group(1)) if match else None


_US_STATES = set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND "
                 "OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR GU VI".split())
_FULL_PLACE = re.compile(r"^[A-Za-z]{2}-[^-]*-")  # (country, region, city: "US-MA-Pittsfield", "US--Telework")
_SHORT_PLACE = re.compile(r"^([A-Za-z]{2})-([^-]*)$")  # (country, then a city, "Remote" or nothing: "IN-Pune", "US-")


def _states_first(places: list[str]) -> bool:
    """Whether a page's places put the US state first ("VA-Arlington", "FL-Titusville"): none is
    country-region-city or in the US ("US-..."), and some start with a state."""
    return not any(_FULL_PLACE.match(p.strip()) or p.strip().upper().startswith("US-") for p in places) and any(
        (m := _SHORT_PLACE.match(p.strip())) and m.group(1).upper() in _US_STATES for p in places)


def _countries(places: list[str], states_first: bool = False) -> list[str]:
    """The countries of a card's places ("US-MA-Pittsfield", "CA-ON-Toronto", "US--Telework", "IN-Pune",
    "US-"): none if a place doesn't start with a two-letter country, or the page puts states first
    (states_first) and the place starts with one, so the US filter reads the places' text."""
    codes = []
    for place in (p.strip() for p in places):
        short = _SHORT_PLACE.match(place)
        if _FULL_PLACE.match(place):
            codes.append(place[:2].upper())
        elif short and not (states_first and short.group(1).upper() in _US_STATES):
            codes.append(short.group(1).upper())
        else:
            codes.append(None)
    return [] if None in codes or not codes else list(dict.fromkeys(codes))


def _split_places(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\s*[|;]\s*|\n", text) if p.strip()]


def _has_class(name: str) -> str:
    return f"contains(concat(' ', normalize-space(@class), ' '), ' {name} ')"


def _text(element, separator: str) -> str:
    """An element's text, each piece stripped and the non-empty ones joined (as BeautifulSoup's get_text)."""
    return separator.join(t.strip() for t in element.xpath(".//text()") if t.strip())


def _first(element, path: str):
    found = element.xpath(path)
    return found[0] if found else None


def _tree(html: str):
    if not (html or "").strip():
        return None
    try:
        return lxml.html.document_fromstring(html)
    except ValueError:  # (a page that declares its encoding)
        return lxml.html.document_fromstring(html.encode("utf-8"))


def jobs_from(html: str, host: str) -> list[dict]:
    """The postings on one search page: title, link (without the frame's in_iframe), places, their
    countries, and the card's posting date where the portal shows one. (Read with lxml itself: a
    portal can be 150 pages, every hour.)"""
    tree = _tree(html)
    if tree is None:
        return []
    jobs = []
    for card in tree.xpath(f"//li[{_has_class('iCIMS_JobCardItem')}] | //div[{_has_class('iCIMS_JobsTable')}]//div[{_has_class('row')}]"):
        anchor = _first(card, ".//a[contains(@href, '/jobs/')]")
        href = anchor.get("href", "") if anchor is not None else ""
        if not job_key(href) or _host(_parse(href)) != host:
            continue
        title_tag = _first(anchor, ".//*[self::h3 or self::h2]")
        title = _text(anchor if title_tag is None else title_tag, " ")
        if not title:
            continue
        parsed = _parse(href)
        query = {k: v for k, v in parse_qs(parsed.query).items() if k.lower() not in ("in_iframe", "mobile", "needsredirect")}
        url = f"https://{host}{parsed.path}" + ("?" + "&".join(f"{k}={v[0]}" for k, v in query.items()) if query else "")
        places = []
        for tag in card.xpath(f".//div[{_has_class('iCIMS_JobHeaderTag')}] | .//dl/div"):
            name, value = _first(tag, ".//dt"), _first(tag, ".//dd")
            label = _text(name, " ") if name is not None else ""
            if value is not None and "location" in label.lower() and not _NOT_A_PLACE.search(label):
                places += _split_places(_text(value, "\n"))
        for side in card.xpath(f".//div[{_has_class('header')}]"):  # (the place in the card's header: "Job Locations US-MA-Boston | US-IL-Chicago")
            name = _first(side, f".//span[{_has_class('field-label')}]")
            label = _text(name, " ") if name is not None else ""
            if "location" in label.lower() and not _NOT_A_PLACE.search(label):
                places += [p for span in side.xpath(f"./span[not({_has_class('field-label')})]") for p in _split_places(_text(span, "\n"))]
        job = {"title": title[:200], "url": url, "location": "; ".join(dict.fromkeys(places))[:300], "places": places}
        for span in card.xpath(".//span[@title]"):
            try:
                when = datetime.strptime(span.get("title").strip(), "%m/%d/%Y %I:%M %p")
            except ValueError:
                continue
            job["posted"] = when.replace(tzinfo=timezone.utc).isoformat()
            break
        jobs.append(job)
    states_first = _states_first([p for job in jobs for p in job["places"]])
    for job in jobs:
        job["countries"] = _countries(job.pop("places"), states_first)
    return jobs


def moved_to(html: str, host: str) -> str | None:
    """The site a portal's search page sends visitors to (a short page that only does that:
    careers-ozk.icims.com -> https://careers.ozk.com/careers-home/jobs), else None."""
    if not html or len(html) > 2000:
        return None
    match = _REDIRECT.search(html)
    target = match.group(1).replace("\\/", "/") if match else ""
    return target if target and _host(_parse(target)) not in ("", host) else None


def _real(value) -> str:
    text = str(value or "").strip()
    return "" if text.upper() in _NO_PLACE else text


def details(html: str) -> dict:
    """What a posting's own page says in its JobPosting data: "posted" (datePosted, unless it's iCIMS's
    placeholder for none, OLDEST_DATE_DAYS or more back), "countries" (every place's addressCountry,
    if each has a real one) and "location" (city, state, country of each)."""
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
            when = (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
            if when > datetime.now(timezone.utc) - timedelta(days=OLDEST_DATE_DAYS):
                out["posted"] = when.isoformat()
        except ValueError:
            pass
        places = data.get("jobLocation") or []
        addresses = [p.get("address") for p in (places if isinstance(places, list) else [places])
                     if isinstance(p, dict) and isinstance(p.get("address"), dict)]
        countries = [_real(a.get("addressCountry")).upper() for a in addresses]
        if addresses and all(countries):
            out["countries"] = list(dict.fromkeys(countries))
        places = [", ".join(p for p in (_real(a.get(k)) for k in ("addressLocality", "addressRegion", "addressCountry")) if p)
                  for a in addresses]
        if any(places):
            out["location"] = "; ".join(dict.fromkeys(p for p in places if p))[:300]
        break
    return out


def _get(get_page, url):
    for _ in range(PAGE_TRIES):
        html = get_page(url)
        if html is not None:
            return html
    return None


def read_portal(host: str, get_page) -> list[dict] | None:
    """A portal's postings, its pages read in turn up to MAX_PAGES (get_page(url) -> the page's
    HTML, or None): None if its first page couldn't be read, or a later one twice (nothing is taken
    from part of a read: not as gone, nor as seen at a first check); [] (and MOVED noted) if it
    sends visitors elsewhere. Postings not seen before that lack a place or date get them from
    their own page (see the module's notes)."""
    html = get_page(api_url(host))
    if html is None:
        return None
    target = moved_to(html, host)
    if target:
        MOVED[host] = target
        return []
    jobs = jobs_from(html, host)
    page = 0
    seen = {job["url"] for job in jobs}
    while jobs and f"pr={page + 1}" in html:
        if page + 1 >= MAX_PAGES:
            CAPPED.add(host)
            break
        page += 1
        html = _get(get_page, api_url(host, page))
        if html is None:
            return None
        more = [job for job in jobs_from(html, host) if job["url"] not in seen]
        if not more:
            break  # (the last page again, or none: the end)
        jobs += more
        seen |= {job["url"] for job in more}
    recorded, wanted = SEEN.get(host, set()), WANTED.get(host)
    lacking = sorted((job for job in jobs if job["url"] not in recorded and (not job["countries"] or not job.get("posted"))
                      and wanted and wanted(job)), key=lambda job: -int(job_key(job["url"])[2]))
    for job in lacking[:DETAILS_PER_READ]:
        found = details(_get(get_page, job["url"] + ("&" if "?" in job["url"] else "?") + "in_iframe=1") or "")
        if found.get("countries") and not job["countries"]:
            job["countries"] = found["countries"]
        if found.get("location") and not job["location"]:
            job["location"] = found["location"]
        if found.get("posted") and not job.get("posted"):
            job["posted"] = found["posted"]
    return jobs
