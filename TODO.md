# To-do

**Goal:** cover as many companies as possible, straight from their own job boards, so LinkedIn and
Jobright aren't needed.

## Next
- [x] **iCIMS career sites built on Jibe** (Nov 2026): about 130 sites the lists link (AMD, Keysight,
      Rivian, Garmin, Viasat, ICE, Schneider Electric...) are company boards now, read each hour
      through their public API (`boards/jibe.py`).
- [ ] **Oracle sites, older postings**: like a Jibe site, an Oracle site is read only for its newest
      100, so an older posting can move up into them when newer ones close and be emailed as new.
      Jibe sites count a posting seen for the first time as new only if it went up in the last 7
      days (`_new_within_days`); check the emails for old Oracle postings, and give Oracle the
      same rule if they show up.
- [x] **iCIMS classic portals** (Dec 2026): about 390 portals the lists link (General Dynamics
      Mission Systems, Charles Schwab, SAS, Rambus...), read whole from their search pages, with a
      new posting's place and date from its own page where its card lacks them (`boards/icims.py`).
      About 36 are covered by their company's Jibe site and skipped; Bank OZK's and VTG's portals
      now lead to Jibe sites, which are added instead.
- [ ] **Portals that lead elsewhere**: Atlassian's iCIMS portals now send visitors to
      atlassian.com/company/careers (not a platform read here); find how that page lists jobs.
- [x] **Workday**: about 37% of the lists' postings (about 1,340 company sites: about 640 from the
      new-grad lists, about 700 more from the internship list). Read through the headless browser
      when Workday refuses plain requests from GitHub's machines (since Nov 16), a few minutes per
      run, in turns (the rest of each run: about 240 sites, each about every 3 hours); your NVIDIA, Salesforce, Circle and Intel
      entries too.
- [x] **Workday, after the first days** (checked Dec 2026): sites are read on GitHub through the
      browser, about 430-480 a run of about 1,810 (each about every 2 hours), with few skipped.

## More companies
- [x] **Boards gone (404)** (Dec 2026): of about 150 companies whose boards answered "not found"
      or couldn't be read, about 40 moved to boards not checked yet (added under `companies` in
      `targets/startups.json`: Thoughtworks, MaintainX, Marqeta, LiveRamp, Harness, Spring Health
      for Alma, SonarSource for Gitar...). About 30 are read again without that: Lever boards whose
      names have capitals (Nomagic, CesiumAstro, Aprio...), Ashby boards with the posting API off
      (Whatnot, EvenUp...). About 10 are gone for good.
- [ ] **Platforms not read yet**: about 20 companies moved to platforms the monitor doesn't read
      (Teamtailor, BambooHR, Pinpoint, Breezy, Kula, Avature, Darwinbox...): 3Pillar Global,
      60 Decibels, AI Fund, Apera, Atlas Energy, Autoroboto, AvicenaTech, Buyers Edge, Everstream,
      Fundamental Research Labs, Hankook, Latitude, Lindy, SHEIN, Sennos, Shyft, ThreatLocker,
      Transcarent, Trio, eternal.ag. Worth a module only if a platform gathers several more.
- [ ] **Workday sites that moved** (Dec 2026): Workday is moving companies to new data centers
      (wd5 -> wd115 or wd504, wd1 -> wd115, wd3 -> wd116 or wd502), and the old address then answers
      a server error. Of about 50 sites failing for weeks, about 25 had moved (added under
      `companies`, or already read at the new address through the lists); some left Workday
      (Dell for Oracle, ThoughtSpot and 23andMe for Rippling; Northrop Grumman for Eightfold, Gensler
      for Avature, not read here); about 12 answer at the same address from elsewhere and fail on
      GitHub for another reason, which `boards.md` now names for each site. Next: when a site
      answers a server error, try its tenant and site on the other data centers through the browser
      (a few a run) and follow it.
- [ ] **iCIMS outage** (from Dec 17, 2026): every Jibe site and classic portal times out or shows
      a maintenance page (status.icims.com too). A check now leaves a platform whose boards don't
      answer for the next check (10 timeouts or refusals, and 10 more for each that answered; a
      connection refused at once hardly counts, so every iCIMS portal is still asked each check
      while they fail in well under 0.8 s, as since Dec 17).
      Once iCIMS is back (it said from about Jan 2, in waves), confirm the sites read again: each
      Jibe site and portal catches up from before its last good read.
- [ ] **A time limit for the board check**: it has none of its own. One healthy site no longer
      hides an outage (Dec 30, 2026: a platform is taken as down after 10 boards with no answer,
      and 10 more for each that answered), but a platform with many sites up and many timing out
      (say a third of iCIMS back, the rest waiting out timeouts rather than refusing at once) can
      still make the check take 20 minutes or more, leaving Workday nothing and nearing GitHub's
      40-minute limit (a run cut off saves nothing). Next: stop asking after about 12 minutes;
      what's left is "failed", read next check.
- [ ] **All of Workable**: its hourly file (already read in full) has every Workable company, about
      5,300. Watch them all, with a block list of staffing and gig companies (about 2 real extra
      roles a day, about 10 junk ones before the block list).
- [x] **Oracle Recruiting Cloud** (Nov 2026): every Oracle company site the lists link (about 180:
      American Express, Fortinet, Oracle, Texas Instruments, Cummins...) is a company board now,
      read each hour (its newest 100 postings) with the reader the JPMorgan entry uses.
- [x] **Greenhouse boards behind companies' own sites** (Nov 2026): the lists link about 260
      companies' Greenhouse postings through their own careers sites (`...?gh_jid=...`: Airbnb,
      AQR, Akuna Capital, Duolingo, Block...); `boards/greenhouse.py` works out each one's board
      (about 225 found at once, about 210 of them new) and adds it to the registry.
- [ ] **The sites still not matched** (about 30: Aurora, DigitalOcean, Oscar Health, Navan,
      SentinelOne, Skyscanner...): they're matched once the lists link one of their open postings;
      check `greenhouse_sites` in `state.json` after a few weeks for any still missing (some may
      have left Greenhouse).
- [x] **Rippling and Gem** (Nov 2026): about 180 Rippling boards the lists link, and Gem boards
      (Nuvo, Casap, 43North's companies, Albacore), read whole each hour (`boards/rippling.py`, `boards/gem.py`).
- [ ] **Other job sites the lists link**: TikTok/ByteDance, Jobvite, BambooHR.
- [ ] **Companies on job sites not read yet** (Nov 2026, from a list of companies to cover):
      JazzHR (H2O.ai, SWJ Technology), Dayforce
      (Interactive Brokers, Ultimus), Avature (Koch / Molex), SuccessFactors / Eightfold (NetApp),
      Recruitee (Aikido Security), Paylocity, UltiPro (Salk Institute), RippleHire (UST), and own
      sites (TCS, Mphasis, FullStack). JazzHR and Recruitee have public job APIs.
- [ ] **Beyond the four lists**: find more sources of companies (other new-grad lists, startup
      directories) so the registry grows past what the lists link.

## Fewer wrong roles
- [x] **Old roles from the lists** (Dec 2026): a list row first seen is emailed only if the list dates
      it within `new_within_days` (7), and only if its company's board didn't already have it at its
      first check a week or more ago; the others go to the left-out section with the reason. Possible later: use the company board's own posting date where we read the board.
- [ ] **Filter clean-up**: SmartRecruiters' big non-tech employers bring non-software roles through
      loose title words ("Back End" night shift, CNC programmer, sales representative for
      infrastructure, curriculum developer, civil and environmental engineers). Decide on postdocs.
- [ ] **US filter misses** ("IN - Jaipur", "2 Locations") and engineering-but-not-software titles.
- [x] **Duplicate link**: Salesforce sometimes listed one job with and without the page's filters
      after "?". Workday entries now keep a link a posting was already recorded with.

## State size (`state.json` on `monitor-state`; GitHub warns at 50 MB, refuses 100 MB)
- [x] **Forget closed postings** (Nov 2026): it was 22.6 MB after the whole new-grad list added
      1,039 companies, and grew every day, because each company board kept every posting it had
      ever listed (up to 1,000 a board; the median board had 20, so almost none reached the cap).
      Now a Greenhouse, Ashby, Lever or Workable board keeps the postings it lists now plus those
      that closed in the last 60 days: a closed one gets a "gone" date and is deleted after 60
      days missing (one that comes back loses the date). Postings still listed are never deleted.
      A posting that was emailed to you is never forgotten (about 1%), so a reopened one isn't
      emailed twice. The file is also written without indentation (22.6 MB -> 18.5 MB, same
      content), and each run logs its size ("Saved state.json: ... MB") so growth can be watched.
- [x] **Saved compressed** (Dec 2026): it reached 47 MB (Workday and Oracle records, about +1 MB
      a day); the workflow now keeps `state.json.gz` on the branch (41 MB -> about 6 MB, growing
      about 0.15 MB a day), loading an old plain `state.json` once.
- [ ] **Check the size after late January 2027** (closed board postings are forgotten from about
      Jan 19). If `state.json.gz` ever heads for 50 MB: store Workday postings by a short key
      (tenant + job number) instead of the whole link, or keep fewer per site; or split the state
      into one file per platform.
- [ ] SmartRecruiters boards still keep up to 1,000 postings each (0.8 MB today): only their
      newest pages are read, so a posting missing there may still be open and isn't forgotten.

## Not missing anything
- [x] **Big emails in parts** (Nov 2026): Gmail cuts off an email past about 100 KB (about 450
      roles); an email over 80 KB now goes as "part 1 of N", each under 80 KB.
- [x] **Top picks** at the top of emails with 10 or more roles (new-grad titles, the lists' roles,
      level-one titles).
- [x] **A whole source stopping** (Nov 2026): a warning at the top of every email (Workday reading
      nothing, a platform's boards mostly failing, boards not checked, a list gone quiet), and a
      daily "still running" email: `sources.py`.
- [ ] **After a couple of weeks of daily checks**: look at the warnings that came (and any that
      should have): tune the thresholds in `sources.py` (3 runs, 3 checks, half the boards, 3
      days); a warning that's often wrong gets ignored.

## Housekeeping
- [x] Deleted the stale `state.json` on `main` and the old log of workflow run 37739926237 (Dec 2026).
- [x] Your entries (Dec 2026): xAI's Greenhouse board is gone; its roles are on SpaceX's board now
      (already checked hourly among the company boards), so the xAI entry is removed. The Uber
      University entry is removed: the all-US Uber entry lists the same roles, and Uber's Oracle
      site is read among the boards too.
