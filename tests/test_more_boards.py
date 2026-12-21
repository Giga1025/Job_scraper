"""Tests of boards/jibe.py, boards/rippling.py and boards/gem.py's own helpers (how they're used in a
run: JibeRipplingGemBoardTests in test_job_monitor.py)."""
import sys
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from boards import ashby, gem, icims, jibe, oracle, rippling  # noqa: E402

COUNTRY_NAMES = {"US": "United States", "IN": "India", "CA": "Canada", "GB": "United Kingdom", "MY": "Malaysia"}


def jibe_item(number, title="Software Engineer", posted="2026-11-20T21:14:00+0000", country="US", others=(),
              client="acme", canonical=None, apply_host="careers-acme.icims.com", country_name="", created=None,
              place=None, location_name=None):
    """One posting as a Jibe site's API gives it (a country's name from its code unless given; None: no name)."""
    return {"data": {"title": title, "req_id": str(number), "slug": str(number), "posted_date": posted, "create_date": created,
                     "location_name": location_name,
                     "country_code": country, "country": COUNTRY_NAMES.get(country) if country_name == "" else country_name,
                     "additional_locations": [{"country_code": c, "country": COUNTRY_NAMES.get(c), "city": f"City {c}"}
                                              for c in others] or None,
                     "full_location": place or f"Somewhere, {country}", "apply_url": f"https://{apply_host}/jobs/{number}/login",
                     "client_code": client, "language": "en-us", "meta_data": {"canonical_url": canonical}}}


class JibeTests(unittest.TestCase):
    def setUp(self):
        jibe.learn({})
        self.addCleanup(jibe.learn, {})

    def test_links_and_the_api(self):
        api = "https://careers.acme.com/api/jobs?page=1&limit=100&sortBy=posted_date&descending=true&internal=false"
        self.assertEqual(jibe.api_url("careers.acme.com"), api)
        self.assertIn("page=3&", jibe.api_url("careers.acme.com", 3))
        for link in ("https://careers.acme.com/jobs/85806?icims=1", "https://careers.acme.com/careers-home/jobs/85806?lang=en-us&icims=1",
                     "https://acme.jibeapply.com/jobs/85806", "https://acme.jibeapply.com/jobs/85806/", api,
                     "https://careers.acme.com/jobs?icims=1", "https://careers.acme.com/careers-home/jobs?icims=1",
                     "https://acme.jibeapply.com/jobs", "https://acme.jibeapply.com/careers-home/jobs/"):  # (and its search page)
            self.assertEqual(jibe.site_of(link), link.split("/")[2], link)
        # A company's own domain counts only with icims=1 (or once it's known as a Jibe site); never a classic portal.
        for other in ("https://careers.acme.com/jobs/85806", "https://careers.acme.com/jobs/85806?icims=0",
                      "https://careers-acme.icims.com/jobs/85806/job?icims=1", "https://careers.acme.com/api/jobs?page=1",
                      "https://careers.acme.com/jobs/abc?icims=1", "https://careers.acme.com/careers-home/jobs",
                      "https://careers.acme.com/jobs/85806/apply?icims=1", "https://acme.jibeapply.com/about", "not a link", None):
            self.assertIsNone(jibe.site_of(other), other)
        jibe.learn({"a": {"url": api}})
        self.assertEqual(jibe.site_of("https://careers.acme.com/careers-home/jobs"), "careers.acme.com")  # (known now)
        self.assertIsNone(jibe.job_key("https://careers.acme.com/careers-home/jobs"))  # (a page, not a posting)
        self.assertTrue(jibe.is_api_url(api))
        self.assertFalse(jibe.is_api_url("https://careers.acme.com/api/jobs?page=1"))
        self.assertEqual(jibe.page_url(api), "https://careers.acme.com/jobs")

    def test_a_posting_is_known_by_its_customer_on_any_of_its_addresses(self):
        self.assertEqual(jibe.job_key("https://careers.acme.com/jobs/77?icims=1"), ("jibe", "careers.acme.com", "77"))
        self.assertIsNone(jibe.job_key("https://careers.acme.com/careers-home/jobs/77"))  # (not known as a Jibe site yet)
        self.assertIsNone(jibe.job_key("https://careers-acme.icims.com/jobs/77/job"))
        api = jibe.api_url("careers.acme.com")
        other = jibe.api_url("acme.jibeapply.com")
        known = {"a": {"url": api, "name": "Acme"}, "b": {"url": other, "name": "Acme"}, "c": {"url": "https://x.com/y"}}
        jobs = jibe.jobs_from({"jobs": [jibe_item(77), jibe_item(78, apply_host="globalcareers-acme.icims.com")]}, "careers.acme.com")
        jibe.learn(known, {api: ("ok", jobs, None), other: ("failed", None, None)})
        self.assertEqual(known["a"]["client"], "acme")
        self.assertEqual(known["a"]["portals"], ["careers-acme.icims.com", "globalcareers-acme.icims.com"])
        self.assertNotIn("client", known["b"])
        for link in ("https://careers.acme.com/jobs/77?lang=en-us", "https://careers.acme.com/careers-home/jobs/77",
                     "https://careers-acme.icims.com/jobs/77/software-engineer/job", "https://globalcareers-acme.icims.com/jobs/77/login"):
            self.assertEqual(jibe.job_key(link), ("jibe", "acme", "77"), link)
        # The other address isn't matched to the customer until it's read; then it's the same job, and only one is read.
        self.assertEqual(jibe.job_key("https://acme.jibeapply.com/jobs/77"), ("jibe", "acme.jibeapply.com", "77"))
        self.assertEqual(jibe.same_client(known), set())
        jibe.learn(known, {other: ("ok", jobs, None)})
        self.assertEqual(jibe.job_key("https://acme.jibeapply.com/jobs/77"), ("jibe", "acme", "77"))
        self.assertEqual(jibe.same_client(known), {"b"})
        # What was learned stays in the registry (the next run starts from it), and a failed read forgets nothing.
        jibe.learn({}, None)
        self.assertIsNone(jibe.job_key("https://careers-acme.icims.com/jobs/77/job"))
        jibe.learn(known, {api: ("failed", None, None)})
        self.assertEqual(jibe.job_key("https://careers-acme.icims.com/jobs/77/job"), ("jibe", "acme", "77"))

    def test_a_site_linking_its_postings_on_another_domain(self):
        # Schneider Electric's se.jibeapply.com links its postings on careers.se.com: the same job on either.
        api = jibe.api_url("se.jibeapply.com")
        known = {"se": {"url": api, "name": "Schneider Electric"}}
        jobs = jibe.jobs_from({"jobs": [jibe_item(5, client="se", canonical="https://careers.se.com/jobs/5?lang=en-us")]},
                              "se.jibeapply.com")
        self.assertEqual(jobs[0]["url"], "https://se.jibeapply.com/jobs/5?lang=en-us")  # (the site's own link: it opens the posting)
        self.assertEqual(jobs[0]["named_hosts"], ["careers.se.com"])
        self.assertIsNone(jibe.job_key("https://careers.se.com/jobs/5?lang=en-us"))  # (not learned yet)
        jibe.learn(known, {api: ("ok", jobs, None)})
        self.assertEqual(known["se"]["aliases"], ["careers.se.com"])
        self.assertEqual(jibe.addresses(known["se"], {"se.jibeapply.com"}), {"se.jibeapply.com", "careers.se.com", "careers-acme.icims.com"})
        for link in (jobs[0]["url"], "https://careers.se.com/jobs/5?lang=en-us", "https://careers.se.com/careers-home/jobs/5"):
            self.assertEqual(jibe.job_key(link), ("jibe", "se", "5"), link)
        self.assertIsNone(jibe.site_of("https://careers.se.com/jobs/6"))  # (a domain for keys, not a site to read)
        self.assertIsNone(jibe.job_key("https://careers.se.com/about"))

    def test_a_domain_that_is_another_sites_isnt_learned_as_this_ones(self):
        # H-E-B's careers.heb.com names careers.hrblock.com (H&R Block's own site) for its postings, where they aren't found.
        heb, hrb = jibe.api_url("careers.heb.com"), jibe.api_url("careers.hrblock.com")
        known = {"heb": {"url": heb, "name": "H-E-B", "aliases": ["careers.hrblock.com"]}, "hrb": {"url": hrb, "name": "H&R Block"}}
        jobs = jibe.jobs_from({"jobs": [jibe_item(254650, client="heb", canonical="https://careers.hrblock.com/jobs/254650?lang=en-us",
                                                  apply_host="jobs-heb.icims.com")]}, "careers.heb.com")
        self.assertEqual(jobs[0]["url"], "https://careers.heb.com/jobs/254650?lang=en-us")  # (the link that opens it)
        jibe.learn(known, {heb: ("ok", jobs, None), hrb: ("ok", jibe.jobs_from({"jobs": [jibe_item(76987, client="hrblock")]},
                                                                                 "careers.hrblock.com"), None)})
        self.assertNotIn("aliases", known["heb"])  # (the one saved earlier is dropped too)
        self.assertEqual(jibe.job_key("https://careers.heb.com/jobs/254650?icims=1"), ("jibe", "heb", "254650"))
        self.assertEqual(jibe.job_key("https://careers.hrblock.com/jobs/254650"), ("jibe", "hrblock", "254650"))
        self.assertEqual(jibe.addresses(known["heb"], {"careers.heb.com", "careers.hrblock.com"}), {"careers.heb.com", "jobs-heb.icims.com"})
        # A canonical link that isn't a posting's page isn't a domain for its postings either.
        odd = jibe.jobs_from({"jobs": [jibe_item(5, canonical="https://elsewhere.com/careers-home")]}, "careers.acme.com")
        self.assertEqual((odd[0]["url"], odd[0]["named_hosts"]), ("https://careers.acme.com/jobs/5?lang=en-us", []))

    def test_one_site_per_customer_one_that_can_be_read(self):
        sites = {k: jibe.api_url(h) for k, h in (("a", "acme.jibeapply.com"), ("b", "careers.acme.com"), ("c", "jobs.acme.com"))}
        known = {k: {"url": u, "name": "Acme", "client": "acme", "last_read": "ok"} for k, u in sites.items()}
        known["z"] = {"url": jibe.api_url("other.jibeapply.com"), "client": "other"}
        self.assertEqual(jibe.same_client(known), {"b", "c"})  # (the first by key)
        self.assertEqual(jibe.same_client(known, skipped={"a"}), {"a", "c"})  # (skipped for another reason: the next)
        self.assertEqual(jibe.same_client(known, missing={sites["a"], sites["b"]}), {"a", "b"})  # ("not found" at its last try)
        self.assertEqual(jibe.same_client(known, skipped={"a", "b", "c"}), set())  # (none can be read: nothing more)
        self.assertEqual(jibe.same_client(known, missing=set(sites.values())), set())  # (all tried again)
        # A site whose last read failed gives way to the next whose didn't.
        api_a, api_b = sites["a"], sites["b"]
        jibe.learn(known, {api_a: ("failed", None, None)})
        self.assertEqual(known["a"]["last_read"], "failed")
        self.assertEqual(jibe.same_client(known), {"a", "c"})
        jibe.learn(known, {api_b: ("unchanged", None, None)})
        self.assertEqual((known["b"]["last_read"], jibe.same_client(known)), ("ok", {"a", "c"}))
        jibe.learn(known, {api_b: ("missing", None, None)})
        self.assertEqual(jibe.same_client(known), {"a", "b"})
        jibe.learn(known, {sites["c"]: ("failed", None, None)})
        self.assertEqual(jibe.same_client(known), {"b", "c"})  # (all failed: the first)
        jibe.learn(known, {api_a: ("ok", [], None)})
        self.assertEqual((known["a"]["last_read"], jibe.same_client(known)), ("ok", {"b", "c"}))

    def test_odd_registry_entries_dont_stop_it(self):
        known = {"a": {"url": jibe.api_url("careers.acme.com"), "client": "acme", "portals": "careers-acme.icims.com",
                       "aliases": [None, 5, "careers.acme.org"]},
                 "b": {"url": ["not", "a", "string"]}, "c": None, "d": {"url": None}}
        jibe.learn(known, {"https://elsewhere.com/api/jobs?sortBy=posted_date": ("ok", [], None)})
        self.assertEqual(jibe.job_key("https://careers.acme.org/jobs/9"), ("jibe", "acme", "9"))
        self.assertIsNone(jibe.job_key("https://careers-acme.icims.com/jobs/9/job"))  # (portals isn't a list: ignored)
        self.assertEqual(jibe.same_client(known), set())

    def test_postings_are_read_with_every_country_and_their_date(self):
        data = {"jobs": [jibe_item(1, "Software Engineer I", country="IN", others=("US",)),
                         jibe_item(6, "Embedded Software Engineer", country="FM", country_name="United States"),  # (Viasat's)
                         jibe_item(7, "Policy Counsel", country="ZA", country_name=None),  # (Viasat's "Remote - Virginia": no name)
                         jibe_item(10, "Firmware Engineer", country="IN", others=("ZZ",)),  # (one of its places names no country)
                         jibe_item(11, "AV Programmer", country="GB", country_name=None, place="Farnborough",
                                   location_name="United Kingdom"),  # (AVI-SPL's: the place names its country elsewhere)
                         jibe_item(8, "Network Engineer", country="PR", country_name="Puerto Rico"),
                         jibe_item(9, "Bulk-loaded Engineer", posted="2026-09-01T10:00:00+0000", created="2026-11-19T08:00:00Z"),
                         jibe_item(2, "Data Engineer", posted="November 20, 2026", canonical="https://careers.acme.com/jobs/2?lang=fr-fr"),
                         jibe_item(3, " "), {"data": None}, "junk",
                         jibe_item("", "No id"), jibe_item(4, "Late", posted="soon", apply_host="apply.example.com")],
                "totalCount": 9}
        jobs = jibe.jobs_from(data, "careers.acme.com")
        self.assertEqual([(j["title"], j["url"], j["countries"], j.get("posted")) for j in jobs], [
            ("Software Engineer I", "https://careers.acme.com/jobs/1?lang=en-us", ["India", "United States"], "2026-11-20T21:14:00+00:00"),
            ("Embedded Software Engineer", "https://careers.acme.com/jobs/6?lang=en-us", ["United States"], "2026-11-20T21:14:00+00:00"),
            ("Policy Counsel", "https://careers.acme.com/jobs/7?lang=en-us", [], "2026-11-20T21:14:00+00:00"),
            ("Firmware Engineer", "https://careers.acme.com/jobs/10?lang=en-us", [], "2026-11-20T21:14:00+00:00"),
            ("AV Programmer", "https://careers.acme.com/jobs/11?lang=en-us", [], "2026-11-20T21:14:00+00:00"),
            ("Network Engineer", "https://careers.acme.com/jobs/8?lang=en-us", ["United States"], "2026-11-20T21:14:00+00:00"),
            # (it reached the site long after its posting date: it went up then; the API's order is by the posting date)
            ("Bulk-loaded Engineer", "https://careers.acme.com/jobs/9?lang=en-us", ["United States"], "2026-11-19T08:00:00+00:00"),
            ("Data Engineer", "https://careers.acme.com/jobs/2?lang=fr-fr", ["United States"], "2026-11-20T00:00:00+00:00"),
            ("Late", "https://careers.acme.com/jobs/4?lang=en-us", ["United States"], None)])
        self.assertEqual(jobs[6]["listed"], "2026-09-01T10:00:00+00:00")
        self.assertEqual(jobs[4]["location"], "Farnborough, United Kingdom")
        self.assertEqual(jobs[0]["location"], "Somewhere, IN; City US, United States")
        self.assertEqual(jobs[3]["location"], "Somewhere, IN; City ZZ")
        self.assertEqual([j["apply_hosts"] for j in jobs], [["careers-acme.icims.com"]] * 8 + [[]])
        self.assertEqual(jobs[0]["client"], "acme")
        self.assertEqual(jibe.jobs_from({"jobs": None}, "x"), [])
        self.assertEqual(jibe.jobs_from(None, "x"), [])

    def test_the_next_page_is_read_only_for_a_busy_site(self):
        now = datetime.now(timezone.utc)
        full = [{"listed": (now - timedelta(hours=1)).isoformat()}] * jibe.LIMIT
        old = full[:-1] + [{"listed": (now - timedelta(days=jibe.DEEP_DAYS + 1)).isoformat()}]
        self.assertTrue(jibe.read_further(full, jibe.LIMIT))
        self.assertFalse(jibe.read_further(full, jibe.LIMIT - 1))  # (the last page)
        self.assertFalse(jibe.read_further(old, jibe.LIMIT))
        self.assertTrue(jibe.read_further(old, jibe.LIMIT, since=now - timedelta(days=jibe.DEEP_DAYS + 2)))  # (after an outage)
        self.assertFalse(jibe.read_further(full[:-1] + [{}], jibe.LIMIT))
        self.assertFalse(jibe.read_further(full[:-1] + [{"listed": "soon"}], jibe.LIMIT))
        self.assertFalse(jibe.read_further([], jibe.LIMIT))
        self.assertTrue(jibe.read_further(full[:-1] + [{"listed": now.replace(tzinfo=None).isoformat()}], jibe.LIMIT))

    def test_a_site_that_cant_list_newest_first(self):
        day = lambda d: (datetime.now(timezone.utc) - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:00+0000")
        asked = []

        def site(pages, refused=None):
            def get(url, params=None, timeout=None):
                asked.append(url)
                get.last_status = refused if refused and "sortBy" in url else 200
                return None if refused and "sortBy" in url else pages.get(int(url.split("page=")[1].split("&")[0]))
            return get
        # Bowman: the sort is ignored, oldest first (374): its last pages are read, back to DEEP_DAYS days.
        sorted_pages = {1: {"jobs": [jibe_item(n, posted=day(300 - n)) for n in range(100)], "totalCount": 374},
                        4: {"jobs": [jibe_item(4000 + n, posted=day(2 - n / 40)) for n in range(74)], "totalCount": 374},
                        3: {"jobs": [jibe_item(3000 + n, posted=day(9 - n / 20)) for n in range(100)], "totalCount": 374},
                        2: {"jobs": [jibe_item(2000 + n, posted=day(60)) for n in range(100)], "totalCount": 374}}
        jobs = jibe.read_site("careers.bowman.com", site(sorted_pages))
        self.assertEqual(asked, [jibe.api_url("careers.bowman.com", n) for n in (1, 4, 3)])
        self.assertEqual(len(jobs), 274)
        # (a last page that comes back empty, a posting having closed meanwhile: the page before it is read)
        asked.clear()
        emptied = {**sorted_pages, 4: {"jobs": [], "totalCount": 374}}
        self.assertEqual(len(jibe.read_site("careers.bowman.com", site(emptied))), 200)
        self.assertEqual(asked, [jibe.api_url("careers.bowman.com", n) for n in (1, 4, 3)])
        asked.clear()
        known = {"b": {"url": jibe.api_url("careers.bowman.com")}}
        jibe.learn(known, {known["b"]["url"]: ("ok", [], None)})
        self.assertEqual(known["b"]["order"], "oldest first")
        self.assertFalse(jibe.etag_ok(known["b"]))  # (its first page doesn't change when new postings go up)
        # A site listing newest first: its ETag can be used.
        jibe.read_site("careers.acme.com", site({1: {"jobs": [jibe_item(1, posted=day(1)), jibe_item(2, posted=day(2))]}}))
        known = {"a": {"url": jibe.api_url("careers.acme.com")}}
        jibe.learn(known, {known["a"]["url"]: ("ok", [], None)})
        self.assertTrue(jibe.etag_ok(known["a"]))
        self.assertFalse(jibe.etag_ok({"url": "x"}))
        # AVI-SPL: the sort is refused (503): read in its own order, up to MAX_PAGES, every time.
        asked.clear()
        own = {1: {"jobs": [jibe_item(n, posted=day(n)) for n in range(100)]}, 2: {"jobs": [jibe_item(200 + n) for n in range(55)]}}
        self.assertEqual(len(jibe.read_site("careers.avispl.com", site(own, refused=503))), 155)
        self.assertEqual(asked, [jibe.api_url("careers.avispl.com")] + [jibe.unsorted_url("careers.avispl.com", n) for n in (1, 2)])
        # No answer (a timeout), not found or throttled: as for any board, nothing more is asked.
        for status in (None, 404, 429, 403):
            asked.clear()
            self.assertIsNone(jibe.read_site("careers.acme.com", site(own, refused=status or -1) if status else
                                             (lambda url, params=None: asked.append(url))))
            self.assertEqual(len(asked), 1, status)
        # Unchanged since the last read (304): nothing more is asked.
        asked.clear()

        def unchanged(url, params=None):
            asked.append(url)
            return None
        unchanged.last_status = 304
        self.assertIsNone(jibe.read_site("careers.acme.com", unchanged))
        self.assertEqual(asked, [jibe.api_url("careers.acme.com")])

    def test_a_companys_last_good_read_counts_for_all_its_sites(self):
        old, recent = (datetime.now(timezone.utc) - timedelta(days=d) for d in (30, 1))
        known = {"b": {"url": jibe.api_url("careers.acme.com"), "client": "acme", "read_at": old.isoformat()},
                 "a": {"url": jibe.api_url("acme.jibeapply.com"), "client": "acme", "read_at": recent.isoformat()},
                 "c": {"url": jibe.api_url("careers.other.com"), "read_at": old.isoformat()}, "d": {"url": jibe.api_url("x.jibeapply.com")}}
        self.assertEqual(jibe.last_reads(known), {"acme.jibeapply.com": recent, "careers.acme.com": recent, "careers.other.com": old})

    def test_after_an_outage_a_site_is_read_back_to_its_last_good_read(self):
        day = lambda d: (datetime.now(timezone.utc) - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:00+0000")
        pages = {n: {"jobs": [jibe_item(n * 1000 + i, posted=day(n * 2 - 1 + i / 100)) for i in range(100)]} for n in (1, 2, 3, 4)}
        get = lambda url, params=None: pages[int(url.split("page=")[1].split("&")[0])]
        self.assertEqual(len(jibe.read_site("careers.acme.com", get)), 200)  # (back DEEP_DAYS days)
        known = {"a": {"url": jibe.api_url("careers.acme.com"), "read_at": (datetime.now(timezone.utc) - timedelta(days=6)).isoformat()}}
        jibe.learn(known)
        self.assertEqual(len(jibe.read_site("careers.acme.com", get)), 400)  # (back to a day before its last good read)
        jibe.learn(known, {known["a"]["url"]: ("unchanged", None, None)})
        self.assertLess(datetime.now(timezone.utc) - datetime.fromisoformat(known["a"]["read_at"]), timedelta(minutes=1))


class AshbyPageTests(unittest.TestCase):
    def test_a_boards_page_is_read_when_its_posting_api_is_off(self):
        asked = []

        def post(url, body):
            asked.append((url, body))
            return {"data": {"jobBoard": {"teams": [{"id": "t1", "name": "Eng"}], "jobPostings": [
                {"id": "0e7ecf76-1111-4a2b-9c3d-000000000001", "title": " Software  Engineer, New Grad ", "teamId": "t1",
                 "locationName": "New York, NY", "secondaryLocations": [{"locationName": "Remote - US"}, {"locationName": "New York, NY"}]},
                {"id": "0e7ecf76-1111-4a2b-9c3d-000000000002", "title": "Designer", "locationName": None, "secondaryLocations": None},
                {"id": "", "title": "No id"}, {"id": "3", "title": "  "}, None]}}}

        jobs = ashby.read_page("Alpaca Research", post)
        self.assertEqual(asked[0][0], ashby.PAGE_API)
        self.assertEqual(asked[0][1]["variables"], {"organizationHostedJobsPageName": "Alpaca Research"})
        self.assertEqual(jobs, [
            {"title": "Software Engineer, New Grad", "url": "https://jobs.ashbyhq.com/Alpaca%20Research/0e7ecf76-1111-4a2b-9c3d-000000000001",
             "location": "New York, NY; Remote - US", "countries": []},
            {"title": "Designer", "url": "https://jobs.ashbyhq.com/Alpaca%20Research/0e7ecf76-1111-4a2b-9c3d-000000000002",
             "location": "", "countries": []}])
        self.assertEqual(ashby.read_page("acme", lambda url, body: {"data": {"jobBoard": {"jobPostings": []}}}), [])
        self.assertIsNone(ashby.read_page("gone", lambda url, body: {"data": {"jobBoard": None}}))  # (no such board)
        # An answer that isn't the API's raises: the board is read again next time, not taken as gone.
        for answer in (None, {"errors": [{"message": "x"}]}, {"data": None}, [], "x", {"data": {"jobBoard": {"teams": []}}}):
            with self.assertRaises(ValueError, msg=answer):
                ashby.read_page("acme", lambda url, body: answer)


class OracleOwnDomainTests(unittest.TestCase):
    def test_an_oracle_site_on_a_companys_own_domain(self):
        # (Dell's left Workday for an Oracle site at enterpriseplatform.dell.com in Dec 2026)
        link = "https://enterpriseplatform.dell.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/303228"
        self.assertEqual(oracle.site_of(link), ("enterpriseplatform.dell.com", "CX_1001"))
        self.assertEqual(oracle.job_number(link), ("enterpriseplatform.dell.com", "303228"))
        self.assertTrue(oracle.is_api_url(oracle.api_url("enterpriseplatform.dell.com", "CX_1001")))
        for other in ("https://careers.example.com/hcmUI/CandidateExperience/en/sites/CX_1/job/1", "https://dell.com/x"):
            self.assertIsNone(oracle.site_of(other), other)


class RipplingTests(unittest.TestCase):
    def test_links_and_the_api(self):
        api = "https://ats.rippling.com/api/v2/board/Acme-Careers/jobs?page=0&pageSize=1000&groupJobsByLocation=true"
        uuid = "84d388b6-7656-434c-8862-0312eb6b97ac"
        for link in (f"https://ats.rippling.com/Acme-Careers/jobs/{uuid}", "https://ats.rippling.com/Acme-Careers/jobs",
                     f"https://ats.rippling.com/en-GB/Acme-Careers/jobs/{uuid}/apply", "https://ats.rippling.com/embed/Acme-Careers/jobs",
                     f"https://ATS.rippling.com/fr/Acme-Careers/jobs/{uuid}?src=x", api):
            self.assertEqual(rippling.board_of(link), "Acme-Careers", link)  # (case kept: the API needs it)
        self.assertEqual(rippling.read_url("Acme-Careers", 2), "https://api.rippling.com/platform/api/ats/v2/board/Acme-Careers/jobs"
                                                               "?page=2&pageSize=1000&groupJobsByLocation=true")
        for other in ("https://ats.rippling.com/", "https://ats.rippling.com/Acme/about", "https://ats.rippling.com/api/jobs",
                      f"https://example.com/Acme/jobs/{uuid}", "https://ats.rippling.com/Acme/jobs/123", None, "::"):
            self.assertIsNone(rippling.board_of(other), other)
        self.assertEqual(rippling.api_url("Acme-Careers"), api)
        self.assertIn("page=2&", rippling.api_url("Acme-Careers", 2))
        self.assertTrue(rippling.is_api_url(api))
        self.assertFalse(rippling.is_api_url("https://ats.rippling.com/Acme-Careers/jobs"))
        self.assertEqual(rippling.page_url(api), "https://ats.rippling.com/Acme-Careers/jobs")

    def test_postings_are_read_with_every_place(self):
        data = {"items": [{"id": "1", "name": " Software Engineer ", "url": "https://ats.rippling.com/acme/jobs/1",
                           "locations": [{"name": "New York, NY", "countryCode": "US"}, {"name": "Toronto, ON", "countryCode": "CA"},
                                         {"name": "New York, NY", "countryCode": "US"}]},
                          {"id": "2", "name": "Remote role", "url": "https://ats.rippling.com/acme/jobs/2", "locations": None},
                          {"id": "3", "name": "", "url": "https://ats.rippling.com/acme/jobs/3"}, {"name": "No link"}, None],
                "totalPages": "3"}
        jobs, pages = rippling.jobs_from(data)
        self.assertEqual(pages, 3)
        self.assertEqual(jobs, [{"title": "Software Engineer", "url": "https://ats.rippling.com/acme/jobs/1",
                                 "location": "New York, NY; Toronto, ON", "countries": ["US", "CA"]},
                                {"title": "Remote role", "url": "https://ats.rippling.com/acme/jobs/2", "location": "", "countries": []}])
        self.assertEqual(rippling.jobs_from(None), ([], 1))
        self.assertEqual(rippling.jobs_from({"items": [], "totalPages": "x"}), ([], 1))


class GemTests(unittest.TestCase):
    def test_links_and_the_api(self):
        post = "https://jobs.gem.com/Nuvo/am9icG9zdDokPSI5BRzuYHmUj-Ig7JJz"
        for link in (post, post + "/application", "https://jobs.gem.com/Nuvo", "https://jobs.gem.com/Nuvo/",
                     "https://api.gem.com/job_board/v0/Nuvo/job_posts/"):
            self.assertEqual(gem.board_of(link), "Nuvo", link)
        for other in ("https://jobs.gem.com/", "https://jobs.gem.com/api/x", "https://example.com/Nuvo",
                      "https://jobs.gem.com/Nuvo/a/b/c", "https://api.gem.com/Nuvo", None):
            self.assertIsNone(gem.board_of(other), other)
        self.assertEqual(gem.job_key(post), ("gem", "nuvo", "am9icG9zdDokPSI5BRzuYHmUj-Ig7JJz"))
        self.assertEqual(gem.job_key(post.replace("Nuvo", "nuvo")), gem.job_key(post))
        self.assertNotEqual(gem.job_key(post.lower()), gem.job_key(post))  # (the posting id's case matters)
        self.assertIsNone(gem.job_key("https://jobs.gem.com/Nuvo"))
        self.assertEqual(gem.api_url("Nuvo"), "https://api.gem.com/job_board/v0/Nuvo/job_posts/")
        self.assertTrue(gem.is_api_url(gem.api_url("Nuvo")))
        self.assertFalse(gem.is_api_url(post))
        self.assertEqual(gem.page_url(gem.api_url("Nuvo")), "https://jobs.gem.com/Nuvo")

    def test_postings_are_read_with_their_countries(self):
        def post(n, offices, **extra):
            return {"id": str(n), "title": f"Role {n}", "absolute_url": f"https://jobs.gem.com/acme/{n}",
                    "first_published_at": "2026-11-20T21:06:10.407Z", "created_at": "2026-11-01T00:00:00Z",
                    "offices": [{"name": "x", "location": {"name": o}} for o in offices], **extra}
        data = [post(1, ["Toronto, Canada", "United States - Remote"]),
                post(2, ["Remote", "London, United Kingdom"]),  # ("Remote" names no country: the places decide)
                post(3, [], location={"name": "Philadelphia, United States"}, first_published_at=None),
                post(4, ["Taiwan, Province of China - Remote"]), {"title": "No link"}, post(5, [], title=" "), "junk"]
        jobs = gem.jobs_from(data)
        self.assertEqual([(j["title"], j["location"], j["countries"], j.get("posted")) for j in jobs], [
            ("Role 1", "Toronto, Canada; United States - Remote", ["Canada", "United States"], "2026-11-20T21:06:10+00:00"),
            ("Role 2", "Remote; London, United Kingdom", [], "2026-11-20T21:06:10+00:00"),
            ("Role 3", "Philadelphia, United States", ["United States"], "2026-11-01T00:00:00+00:00"),
            ("Role 4", "Taiwan, Province of China - Remote", ["Taiwan, Province of China"], "2026-11-20T21:06:10+00:00")])
        self.assertEqual(gem.jobs_from({"not": "a list"}), [])


def icims_card(number, title, posted=None, place="US-MA-Pittsfield", host="careers-acme.icims.com"):
    """One job card as an iCIMS portal's search page shows it (posted: "12/11/2026 5:11 PM"; place None: no place)."""
    date = f'<div class="col-xs-6 header right"><span title="{posted}">2 days ago</span></div>' if posted else ""
    where = (f'<div class="iCIMS_JobHeaderTag"><dt class="iCIMS_JobHeaderField">Job Location</dt>'
             f'<dd class="iCIMS_JobHeaderData"><span>{place}</span></dd></div>') if place else ""
    return (f'<li class="iCIMS_JobCardItem"><div class="row">{date}<div class="col-xs-12 title">'
            f'<a class="iCIMS_Anchor" href="https://{host}/jobs/{number}/{title.lower().replace(" ", "-")}/job?in_iframe=1">'
            f'<h3>{title}</h3></a></div><div class="col-xs-12 additionalFields"><dl class="iCIMS_JobHeaderGroup">'
            f'<div class="iCIMS_JobHeaderTag"><dt class="iCIMS_JobHeaderField">ID</dt><dd class="iCIMS_JobHeaderData">'
            f'<span>2026-{number}</span></dd></div>{where}</dl></div></div></li>')


def icims_page(*cards, next_page=None, host="careers-acme.icims.com"):
    more = f'<a href="https://{host}/jobs/search?pr={next_page}&amp;in_iframe=1">next</a>' if next_page else ""
    return f'<html><body><ul class="container-fluid iCIMS_JobsTable">{"".join(cards)}</ul>{more}</body></html>'


class IcimsTests(unittest.TestCase):
    HOST = "careers-acme.icims.com"

    def setUp(self):
        for table in (icims.MOVED, icims.CAPPED, icims.SEEN, icims.WANTED):
            table.clear()
        self.addCleanup(lambda: [t.clear() for t in (icims.MOVED, icims.CAPPED, icims.SEEN, icims.WANTED)])

    def test_links_and_the_board(self):
        api = "https://careers-acme.icims.com/jobs/search?ss=1&in_iframe=1"
        self.assertEqual(icims.api_url(self.HOST), api)
        self.assertEqual(icims.api_url(self.HOST, 2), api + "&pr=2")
        for link in ("https://careers-acme.icims.com/jobs/72212/job?mobile=true&needsRedirect=false",
                     "https://careers-acme.icims.com/jobs/72212/software-engineer/job", api, "https://CAREERS-acme.icims.com/jobs/intro"):
            self.assertEqual(icims.portal_of(link), self.HOST, link)
        for other in ("https://careers-acme.icims.com/", "https://icims.com/jobs/1/job", "https://careers.acme.com/jobs/1?icims=1", None, "::"):
            self.assertIsNone(icims.portal_of(other), other)
        self.assertTrue(icims.is_api_url(api))
        self.assertFalse(icims.is_api_url("https://careers-acme.icims.com/jobs/search?ss=1"))  # (the page people see)
        self.assertEqual(icims.page_url(api), "https://careers-acme.icims.com/jobs/search?ss=1")
        key = ("icims", "acme", "72212")
        for link in ("https://careers-acme.icims.com/jobs/72212/job?mobile=true&needsRedirect=false",
                     "https://careers-acme.icims.com/jobs/72212/software-engineer/job", "https://careers-acme.icims.com/jobs/72212",
                     "https://campus-acme.icims.com/jobs/72212/software-engineer/job"):  # (the customer's other portal: the same job)
            self.assertEqual(icims.job_key(link), key, link)
        self.assertEqual([icims.customer(h) for h in ("careers-vhb.icims.com", "careers2-vhb.icims.com", "careers-kimley-horn.icims.com",
                                                      "acme.icims.com")], ["vhb", "vhb", "kimley-horn", "acme"])
        self.assertIsNone(icims.job_key("https://careers-acme.icims.com/jobs/search?pr=1"))
        self.assertIsNone(icims.job_key("https://careers.acme.com/jobs/72212"))

    def test_a_search_page_is_read_card_by_card(self):
        page = icims_page(icims_card(90052, "Software Engineer", "12/11/2026 5:11 PM"),
                          icims_card(90053, "ML Engineer", place="CA-ON-Toronto | US-VA-Herndon"),
                          icims_card(90054, "Data Engineer", place=None),
                          icims_card(90055, "Platform Engineer", place="Remote"),
                          icims_card(90056, "Systems Engineer", place="US-VA-Herndon | Remote"),  # (one place without a country)
                          icims_card(1, "Elsewhere", host="careers-other.icims.com"),
                          icims_card(90057, "Test Engineer", place="IN-Pune"),  # (a country and a city)
                          icims_card(90060, "QA Engineer", place="CA-"),  # (a country and nothing)
                          # (the place in the card's header; a field named for a place that isn't one)
                          '<li class="iCIMS_JobCardItem"><div class="row"><div class="col-xs-6 header left"><span class="sr-only field-label">'
                          'Job Locations</span><span>US-MA-Boston | CA-ON-Toronto</span></div><div class="col-xs-12 title">'
                          '<a class="iCIMS_Anchor" href="https://careers-acme.icims.com/jobs/90058/x/job?in_iframe=1"><h3>Cloud Engineer</h3></a>'
                          '</div><dl><div class="iCIMS_JobHeaderTag"><dt>Location Type</dt><dd><span>Hybrid</span></dd></div></dl></div></li>')
        jobs = icims.jobs_from(page, self.HOST)
        self.assertEqual([(j["title"], j["url"], j["location"], j["countries"], j.get("posted")) for j in jobs], [
            ("Software Engineer", "https://careers-acme.icims.com/jobs/90052/software-engineer/job", "US-MA-Pittsfield", ["US"],
             "2026-12-11T17:11:00+00:00"),
            ("ML Engineer", "https://careers-acme.icims.com/jobs/90053/ml-engineer/job", "CA-ON-Toronto; US-VA-Herndon", ["CA", "US"], None),
            ("Data Engineer", "https://careers-acme.icims.com/jobs/90054/data-engineer/job", "", [], None),
            ("Platform Engineer", "https://careers-acme.icims.com/jobs/90055/platform-engineer/job", "Remote", [], None),
            ("Systems Engineer", "https://careers-acme.icims.com/jobs/90056/systems-engineer/job", "US-VA-Herndon; Remote", [], None),
            ("Test Engineer", "https://careers-acme.icims.com/jobs/90057/test-engineer/job", "IN-Pune", ["IN"], None),
            ("QA Engineer", "https://careers-acme.icims.com/jobs/90060/qa-engineer/job", "CA-", ["CA"], None),
            ("Cloud Engineer", "https://careers-acme.icims.com/jobs/90058/x/job", "US-MA-Boston; CA-ON-Toronto", ["US", "CA"], None)])
        self.assertEqual(icims.jobs_from("", self.HOST), [])
        # A portal that puts the state first ("VA-Arlington", "FL-Titusville"; no country-region-city anywhere on the page):
        # those aren't countries, though "IN-Pune" elsewhere is one.
        states = icims_page(icims_card(1, "Test Engineer", place="VA-Arlington"), icims_card(2, "Data Engineer", place="FL-Titusville"),
                            icims_card(3, "ML Engineer", place="Remote"))
        self.assertEqual([j["countries"] for j in icims.jobs_from(states, self.HOST)], [[], [], []])
        india = icims_page(icims_card(1, "Test Engineer", place="IN-Pune"), icims_card(2, "Data Engineer", place="US-Remote"))
        self.assertEqual([j["countries"] for j in icims.jobs_from(india, self.HOST)], [["IN"], ["US"]])
        # (a page that declares its encoding, which lxml won't take as text)
        declared = '<?xml version="1.0" encoding="utf-8"?>' + icims_page(icims_card(90059, "Software Engineer"))
        self.assertEqual([j["title"] for j in icims.jobs_from(declared, self.HOST)], ["Software Engineer"])

    def test_a_portal_is_read_page_by_page(self):
        pages = {0: icims_page(*[icims_card(100 + n, f"Engineer {n}") for n in range(20)], next_page=1),
                 1: icims_page(*[icims_card(200 + n, f"Engineer {n}") for n in range(20)], next_page=2),
                 2: icims_page(*[icims_card(300 + n, f"Engineer {n}") for n in range(5)])}
        asked = []

        def get(url):
            asked.append(url)
            return pages.get(int(url.split("pr=")[1]) if "pr=" in url else 0)
        self.assertEqual(len(icims.read_portal(self.HOST, get)), 45)
        self.assertEqual(asked, [icims.api_url(self.HOST, n) for n in (0, 1, 2)])
        # A page that can't be read is asked for again; one that can't be read twice fails the whole read (nothing is
        # taken from part of one: not as gone, nor as seen at a first check).
        failed = []

        def once(url):
            if "pr=1" in url and not failed:
                failed.append(url)
                return None
            return get(url)
        self.assertEqual(len(icims.read_portal(self.HOST, once)), 45)
        self.assertIsNone(icims.read_portal(self.HOST, lambda u: pages[0] if "pr=" not in u else None))
        self.assertIsNone(icims.read_portal(self.HOST, lambda u: None))
        # A page repeating the last ends the read.
        self.assertEqual(len(icims.read_portal(self.HOST, lambda u: pages[0])), 20)
        # A portal listing A-Z (Susquehanna, 14 pages) is read to its last page.
        a_z = lambda u: icims_page(*[icims_card((int(u.split("pr=")[1]) if "pr=" in u else 0) * 100 + n, "Engineer") for n in range(20)],
                                   next_page=((int(u.split("pr=")[1]) if "pr=" in u else 0) + 1) if "pr=13" not in u else None)
        self.assertEqual(len(icims.read_portal(self.HOST, a_z)), 280)
        self.assertEqual(icims.CAPPED, set())
        # At most MAX_PAGES pages: a read stopped there is noted (CAPPED).
        endless = lambda u: icims_page(*[icims_card(int(u.split("pr=")[1]) * 100 + n if "pr=" in u else n, "Engineer")
                                         for n in range(20)], next_page=(int(u.split("pr=")[1]) + 1) if "pr=" in u else 1)
        with mock.patch.object(icims, "MAX_PAGES", 4):
            self.assertEqual(len(icims.read_portal(self.HOST, endless)), 80)
        self.assertEqual(icims.CAPPED, {self.HOST})

    def test_a_portal_that_moved_is_noted(self):
        stub = "<html><script>location.href = 'https:\\/\\/careers.acme.com\\/careers-home\\/jobs';</script></html>"
        self.assertEqual(icims.read_portal(self.HOST, lambda u: stub), [])
        self.assertEqual(icims.MOVED, {self.HOST: "https://careers.acme.com/careers-home/jobs"})
        self.assertIsNone(icims.moved_to(icims_page(icims_card(1, "Engineer")), self.HOST))  # (a real page)
        # (nor is a whole page that only has such a line somewhere: a sign-in button, say)
        full = icims_page(*[icims_card(n, "Engineer") for n in range(5)]) + "<script>function signIn() { location.href = 'https://login.acme.com/'; }</script>"
        self.assertIsNone(icims.moved_to(full, self.HOST))
        self.assertEqual(len(icims.read_portal(self.HOST, lambda u: full)), 5)
        self.assertIsNone(icims.moved_to("<script>location.href = '/jobs/intro';</script>", self.HOST))

    def test_a_new_posting_lacking_a_place_or_date_gets_them_from_its_page(self):
        when = (datetime.now(timezone.utc) - timedelta(days=3)).replace(microsecond=0)
        detail = ('<script type="application/ld+json">{"@type": "JobPosting", "title": "x", "datePosted": "%s", '
                  '"jobLocation": [{"@type": "Place", "address": {"addressCountry": "IN", "addressLocality": "Pune", "addressRegion": "MH"}}]}'
                  '</script>') % when.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        page = icims_page(icims_card(1, "Software Engineer", place=None), icims_card(2, "Data Engineer", place=None),
                          icims_card(3, "Office Manager", place=None), icims_card(4, "ML Engineer"))
        asked = []

        def get(url):
            asked.append(url)
            return detail if "/jobs/" in url and "search" not in url else page
        icims.SEEN[self.HOST] = {"https://careers-acme.icims.com/jobs/2/data-engineer/job"}  # (recorded before: not new)
        icims.WANTED[self.HOST] = lambda job: "Engineer" in job["title"]
        jobs = {j["title"]: j for j in icims.read_portal(self.HOST, get)}
        self.assertEqual((jobs["Software Engineer"]["countries"], jobs["Software Engineer"]["location"], jobs["Software Engineer"]["posted"]),
                         (["IN"], "Pune, MH, IN", when.isoformat()))
        self.assertEqual([u for u in asked if "search" not in u],  # (the highest job numbers first; 4: no date on its card)
                         ["https://careers-acme.icims.com/jobs/4/ml-engineer/job?in_iframe=1",
                          "https://careers-acme.icims.com/jobs/1/software-engineer/job?in_iframe=1"])
        self.assertEqual(jobs["ML Engineer"]["countries"], ["US"])  # (its card's place stays)
        self.assertEqual(jobs["Data Engineer"]["countries"], [])
        # A posting's page that doesn't answer is asked for once more.
        failed = set()

        def flaky(url):
            if "search" not in url and url not in failed:
                failed.add(url)
                return None
            return get(url)
        jobs = {j["title"]: j for j in icims.read_portal(self.HOST, flaky)}
        self.assertEqual(jobs["Software Engineer"]["countries"], ["IN"])
        self.assertEqual(icims.details("<html></html>"), {})
        # A page without a real date gives iCIMS's placeholder, now minus two years, and one without a real country
        # "UNAVAILABLE": neither is taken (the posting isn't old, nor outside the US).
        placeholder = ('<script type="application/ld+json">{"@type": "JobPosting", "datePosted": "%s", "jobLocation": [{"address": '
                       '{"addressCountry": "UNAVAILABLE", "addressLocality": "Boston", "addressRegion": "UNAVAILABLE"}}]}</script>'
                       % (datetime.now(timezone.utc) - timedelta(days=730)).isoformat())
        self.assertEqual(icims.details(placeholder), {"location": "Boston"})


if __name__ == "__main__":
    unittest.main()
