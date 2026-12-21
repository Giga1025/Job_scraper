"""Ashby boards whose public posting API is turned off (job_monitor.fetch_ashby_api_jobs reads the rest).

A company can turn off Ashby's public posting API (api.ashbyhq.com/posting-api/job-board/<board>
answers 404) while its board page, jobs.ashbyhq.com/<board>, still lists its jobs: Whatnot,
EvenUp, Chainlink Labs and Cherry did in Dec 2026. The page gets them from Ashby's own API for
board pages (PAGE_API, the jobBoardWithTeams query), which read_page reads instead. It gives each
job's title, places and team, but not when it was posted nor the places' countries: so a board read
this way records what it lists at its first check and emails nothing (its jobs have no dates), and
from then on a job not seen before is new; the US filter goes by the places' names. Each job's link
is https://jobs.ashbyhq.com/<board>/<job id>, as the posting API gives it; the posting API may name
the board otherwise (by the company's main board name where the registry has its id), so a job is
known by its id alone (job_monitor._job_identity_url), and a board that turns its API back on
doesn't email its jobs again."""
from urllib.parse import quote

import requests

from .common import HEADERS

PAGE_API = "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobBoardWithTeams"
TIMEOUT_SECONDS = 30
_QUERY = """query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) {
  jobBoard: jobBoardWithTeams(organizationHostedJobsPageName: $organizationHostedJobsPageName) {
    teams { id name parentTeamId }
    jobPostings { id title teamId locationName secondaryLocations { locationName } }
  }
}"""


def _post(url: str, body: dict):
    """The decoded answer; raises if there's none (no response, an error status, not JSON)."""
    resp = requests.post(url, json=body, headers={**HEADERS, "Content-Type": "application/json"}, timeout=TIMEOUT_SECONDS)
    resp.raise_for_status()
    return resp.json()


def read_page(board: str, post=None) -> list[dict] | None:
    """The jobs on a board's page (board: its name, as in jobs.ashbyhq.com/<board>), or None if
    there's no such board (Ashby answers {"data": {"jobBoard": null}}). Raises if it couldn't be
    asked or its answer isn't the API's, so the board is read again next time rather than taken
    as gone. post(url, json body) -> the decoded answer (raising if there's none)."""
    post = post or _post
    data = post(PAGE_API, {"operationName": "ApiJobBoardWithTeams", "query": _QUERY,
                           "variables": {"organizationHostedJobsPageName": board}})
    if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
        raise ValueError(f"Ashby's page API gave no answer for {board!r}")
    found = data["data"].get("jobBoard")
    if found is None:
        return None
    postings = found.get("jobPostings") if isinstance(found, dict) else None
    if not isinstance(postings, list):
        raise ValueError(f"Ashby's page API gave no job list for {board!r}")
    jobs = []
    for post_ in postings:
        if not isinstance(post_, dict) or not post_.get("id") or not str(post_.get("title") or "").strip():
            continue
        places = [post_.get("locationName")] + [p.get("locationName") for p in post_.get("secondaryLocations") or [] if isinstance(p, dict)]
        jobs.append({"title": " ".join(str(post_["title"]).split())[:200],
                     "url": f"https://jobs.ashbyhq.com/{quote(board, safe='')}/{post_['id']}",
                     "location": "; ".join(dict.fromkeys(str(p).strip() for p in places if isinstance(p, str) and p.strip())),
                     "countries": []})
    return jobs
