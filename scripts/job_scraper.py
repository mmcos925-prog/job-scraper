import os
import json
import urllib.request
import urllib.parse
import smtplib
import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from html import escape

from job_scoring import annotate, annotate_local, local_role
from company_sources import (fetch_amazon, fetch_teksystems, fetch_kaiser, fetch_sutter, fetch_johnmuir, fetch_bart,
                             fetch_contracosta, fetch_cities)
from local_info import annual_from, commute_label, commute_minutes, pay_label, too_far, MAX_COMMUTE_MIN

JOB_KEYWORDS = [
    # Entry-level IT, every common title
    "IT support specialist",
    "help desk technician",
    "desktop support technician",
    "service desk analyst",
    "technical support specialist",
    "IT technician",
    "NOC technician",
    "SOC analyst",
    "junior system administrator",
    "IT apprentice",
    "technology technician",           # the usual school district title (Antioch USD, Brentwood USD, ...)
    "computer and network technician", # community college title (Los Medanos / Contra Costa CCD)
    "geek squad",                      # Best Buy in-store tech support
    "apple technical specialist",      # Apple Store tech/customer support
    "IAM analyst",
    "entry level cloud security analyst",
    "alarm dispatcher",
    "dispatcher",
    "alarm monitoring",
    "monitoring representative",
    "data center technician",
    "critical facilities technician",
    "low voltage technician",
    "bank teller",
    "member service representative",
]

LOCATIONS = ["Brentwood CA", "Antioch CA", "Concord CA", "Walnut Creek CA", "Livermore CA", "Pittsburg CA", "remote"]
MIN_SALARY = 40000
LOCAL_ONLY_KEYWORDS = {"bank teller", "member service representative", "low voltage technician",
                       "critical facilities technician", "dispatcher",
                       "geek squad", "apple technical specialist"}

BLOCKED_EXPERIENCE = [
    "5+ years", "6+ years", "7+ years", "8+ years", "9+ years", "10+ years",
    "5+ yrs", "6+ yrs", "7+ yrs", "8+ yrs",
    "minimum 5 years", "minimum 6 years", "minimum 7 years", "minimum 8 years",
    "at least 5 years", "at least 6 years", "at least 7 years", "at least 8 years",
    "senior ", "principal ", "director", "vp ", "vice president", "head of",
    "architect ", "10+ years", "10 years experience"
]

BLOCKED_COMPANIES = []

BLOCKED_KEYWORDS = [
    "cissp required", "cism required", "cisa required",
    "10 years", "8 years", "7 years", "6 years", "5 years",
    "4 years experience required", "4+ years required",
    "not entry level", "not a junior", "no entry level",
    "hybrid", "on-site", "onsite", "in-office",
    "san francisco", "san jose", "seattle", "new york",
    "chicago", "boston", "austin", "denver",
    "must be local to", "requires relocation",
    "secret clearance required", "ts/sci required"
]

GMAIL_USER     = os.environ.get("GMAIL_USER", "")
GMAIL_PASS     = os.environ.get("GMAIL_APP_PASSWORD")
NOTIFY_EMAIL   = os.environ.get("NOTIFY_EMAIL", GMAIL_USER)
ADZUNA_APP_ID  = os.environ.get("ADZUNA_APP_ID")
ADZUNA_APP_KEY = os.environ.get("ADZUNA_APP_KEY")
TRACKER_URL    = "https://claude.ai/artifact/JTRPcgQDujFn8U3VojCuqH"
DIGEST_HOUR_UTC = 15  # 8 AM Pacific (7 AM during daylight time)
ALERT_SCORE    = 10  # fast alerts only go out for jobs scoring at least this, with no scam flags
SEEN_FILE      = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "seen_jobs.json")


def load_seen():
    try:
        if Path(SEEN_FILE).exists():
            with open(SEEN_FILE) as f:
                return set(json.load(f))
    except:
        pass
    return set()


def save_seen(seen):
    try:
        with open(SEEN_FILE, "w") as f:
            json.dump(list(seen), f)
    except:
        pass


# Employer career sites list the same title at many locations, so their postings are keyed by link.
EMPLOYER_SOURCES = {"Amazon Jobs", "TEKsystems", "Kaiser Careers", "Sutter Health Careers",
                    "John Muir Health Careers", "BART Careers"}


def dedupe_key(job):
    if job.get("source") in EMPLOYER_SOURCES and job.get("url"):
        return job["url"].lower()
    return f"{job['title'].lower().strip()}|{job['company'].lower().strip()}"


def job_id(job):
    if job.get("source") in EMPLOYER_SOURCES and job.get("url"):
        return hashlib.md5(job["url"].lower().encode()).hexdigest()
    key = f"{job['title'].lower()}{job['company'].lower()}"
    return hashlib.md5(key.encode()).hexdigest()


def clean(text):
    if not text:
        return "N/A"
    return (str(text)
            .replace("\xa0", " ").replace("\u00a0", " ")
            .replace("\u2019", "'").replace("\u2018", "'")
            .replace("\u201c", '"').replace("\u201d", '"')
            .encode("ascii", errors="replace").decode("ascii").strip())


IT_KEYWORDS = [
    "cloud", "security", "it ", "helpdesk", "help desk", "support",
    "network", "cyber", "analyst", "engineer", "technician", "specialist",
    " soc", "soc ", "aws", "azure", "linux", "system", "information technology",
    "devops", "infrastructure", "database", "software", "developer",
    "dispatch", "alarm", "alarm monitoring", "monitoring center", "monitoring representative",
    "monitoring agent", "monitoring operator"
]

# Dispatch jobs we don't want: trucking/freight load boards, drivers, towing
NOT_A_FIT_TITLE = re.compile(r"\b(driver|drivers|owner operators?|otr|cdl|trucker|truck|courier|delivery associate)\b")
NON_FIT_DISPATCH = ["truck", "freight", "load board", "logistics dispatcher", "cdl", "towing", "driver", "fleet"]

def is_entry_level(job):
    title    = job.get("title", "").lower()
    combined = (title + " " + job.get("description", "")).lower()

    # Must be IT-related
    if not any(kw in combined for kw in IT_KEYWORDS):
        return False

    if "dispatch" in title and any(w in title for w in NON_FIT_DISPATCH):
        return False
    # Driving jobs come in through the dispatch searches; none of them fit
    if NOT_A_FIT_TITLE.search(title):
        return False

    # Only check experience blockers against TITLE not full description
    for phrase in BLOCKED_EXPERIENCE:
        if phrase.lower() in title:
            return False

    company = job.get("company", "").lower()
    for blocked in BLOCKED_COMPANIES:
        if blocked.lower() in company:
            return False

    # Only check blocked keywords against title
    for phrase in BLOCKED_KEYWORDS:
        if phrase.lower() in title:
            return False

    return True


def meets_salary(job):
    sal = annual_from(job.get("salary_min", 0))  # hourly pay is converted to yearly first
    if not sal:
        return True
    return sal >= MIN_SALARY


# Adzuna's free plan allows about 250 calls a day; a full digest uses ~140, so only the first digest
# of each day searches Adzuna (later re-runs still search every other source).
ADZUNA_TODAY = True


def fetch_adzuna(keyword, location):
    if not ADZUNA_APP_ID or not ADZUNA_APP_KEY or not ADZUNA_TODAY:
        return []
    try:
        query = urllib.parse.quote(keyword)
        loc   = urllib.parse.quote(location)
        url   = (
            f"https://api.adzuna.com/v1/api/jobs/us/search/1"
            f"?app_id={ADZUNA_APP_ID}&app_key={ADZUNA_APP_KEY}"
            f"&results_per_page=20&what={query}&where={loc}"
            f"&sort_by=date&max_days_old=1"
        )
        with urllib.request.urlopen(url, timeout=10) as r:
            data = json.loads(r.read())
        jobs = []
        for j in data.get("results", []):
            sal_min = j.get("salary_min", 0)
            sal_max = j.get("salary_max", 0)
            jobs.append({
                "title":       clean(j.get("title", "N/A")),
                "company":     clean(j.get("company", {}).get("display_name", "N/A")),
                "location":    clean(j.get("location", {}).get("display_name", "N/A")),
                "url":         j.get("redirect_url", "#"),
                "salary":      f"${sal_min:,.0f} - ${sal_max:,.0f}" if sal_min else "Not listed",
                "salary_min":  sal_min or 0,
                "description": clean(j.get("description", "")),
                "source":      "Adzuna",
            })
        return jobs
    except Exception as e:
        print(f"  Adzuna error ({keyword}/{location}): {e}")
        return []


def fetch_indeed(keyword, location):
    try:
        query = urllib.parse.quote(keyword)
        loc   = urllib.parse.quote(location)
        url   = f"https://www.indeed.com/rss?q={query}&l={loc}&sort=date&fromage=1"
        req   = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            content = r.read().decode("utf-8", errors="replace")
        jobs  = []
        items = re.findall(r"<item>(.*?)</item>", content, re.DOTALL)
        for item in items[:5]:
            title   = re.search(r"<title><!\[CDATA\[(.*?)\]\]></title>", item)
            link    = re.search(r"<link>(.*?)</link>", item)
            company = re.search(r"<source.*?>(.*?)</source>", item)
            jobs.append({
                "title":       clean(title.group(1)) if title else "N/A",
                "company":     clean(company.group(1)) if company else "N/A",
                "location":    clean(location.title()),
                "url":         link.group(1).strip() if link else "#",
                "salary":      "Not listed",
                "salary_min":  0,
                "description": (title.group(1) if title else "").lower(),
                "source":      "Indeed",
            })
        return jobs
    except Exception as e:
        print(f"  Indeed error ({keyword}/{location}): {e}")
        return []



def fetch_dice(keyword):
    try:
        query   = urllib.parse.quote(keyword)
        # Search three ways - Bay Area, California, and Remote
        api_url = (
            f"https://job-search-api.svc.dhigroupinc.com/v1/dice/jobs/search"
            f"?q={query}&countryCode2=US&radius=50&radiusUnit=mi"
            f"&locationPrecision=City&location=San+Francisco%2C+California%2C+United+States"
            f"&page=1&pageSize=5&filters.postedDate=ONE&language=en"
        )
        api_url_ca = (
            f"https://job-search-api.svc.dhigroupinc.com/v1/dice/jobs/search"
            f"?q={query}&countryCode2=US&radius=50&radiusUnit=mi"
            f"&locationPrecision=City&location=Sacramento%2C+California%2C+United+States"
            f"&page=1&pageSize=5&filters.postedDate=ONE&language=en"
        )
        api_url_remote = (
            f"https://job-search-api.svc.dhigroupinc.com/v1/dice/jobs/search"
            f"?q={query}&countryCode2=US&filters.workFromHomeAvailability=Remote"
            f"&page=1&pageSize=5&filters.postedDate=ONE&language=en"
        )
        req = urllib.request.Request(api_url, headers={
            "User-Agent": "Mozilla/5.0",
            "Accept":     "application/json",
            "x-api-key":  "1YAt0R9wBg4WfsF9VB2778F5CHLAPMVW3WAZcKd8",
        })
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        jobs = []
        for j in data.get("data", [])[:10]:
            company = j.get("companyName", j.get("company", "N/A"))
            if isinstance(company, dict):
                company = company.get("name", "N/A")

            # Get location from jobLocation field
            job_location = j.get("jobLocation", {}) or {}
            if isinstance(job_location, dict):
                city    = job_location.get("city", "")
                state   = job_location.get("state", "")
                country = job_location.get("country", "")
                location = clean(f"{city}, {state}".strip(", ")) or "N/A"
            else:
                location = clean(str(job_location)) or "N/A"

            # Check remote availability
            wfh = str(j.get("workFromHomeAvailability", "") or "").lower()
            is_remote = "remote" in wfh or wfh in ["yes", "true", "1", "full"]

            # If not remote, must be California or unknown location
            if not is_remote:
                loc_lower = location.lower()
                # Only block if we have a clear non-California location
                if location not in ["n/a", "", "remote", "n, a"] and "california" not in loc_lower and ", ca" not in loc_lower:
                    # Check if it's clearly another state
                    other_states = [", tx", ", fl", ", ny", ", wa", ", or", ", co", 
                                   ", ga", ", il", ", nj", ", ma", ", nc", ", oh",
                                   ", mi", ", pa", ", az", ", va", ", dc", ", md",
                                   ", mn", ", mo", ", tn", ", nv", ", ut", ", id"]
                    if any(state in loc_lower for state in other_states):
                        continue

            if is_remote:
                location = "Remote"

            jobs.append({
                "title":       clean(j.get("title", "N/A")),
                "company":     clean(str(company)),
                "location":    location,
                "url":         j.get("detailsPageUrl", f"https://www.dice.com/jobs/detail/{j.get('id', '')}"),
                "salary":      clean(j.get("salary", "") or "Not listed"),
                "salary_min":  0,
                "description": clean(j.get("title", "") + " " + j.get("summary", "")).lower(),
                "source":      "Dice",
            })
        return jobs
    except Exception as e:
        print(f"  Dice error ({keyword}): {e}")
        return []


def fetch_ziprecruiter(keyword):
    try:
        import re as re_mod
        query = urllib.parse.quote(keyword)
        # Search Bay Area and Remote specifically
        urls = [
            f"https://api.ziprecruiter.com/jobs/v1?search={query}&location=San+Francisco+Bay+Area+CA&radius_miles=50&days_ago=1&jobs_per_page=10&page=1",
            f"https://api.ziprecruiter.com/jobs/v1?search={query}&location=Remote&days_ago=1&jobs_per_page=5&page=1",
        ]
        jobs = []
        for url in urls:
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Accept": "application/json",
                })
                with urllib.request.urlopen(req, timeout=10) as r:
                    data = json.loads(r.read())
                for j in data.get("jobs", [])[:5]:
                    city    = j.get("city", "")
                    state   = j.get("state", "")
                    location = clean(f"{city}, {state}".strip(", ")) if city else "Remote"
                    jobs.append({
                        "title":       clean(j.get("name", "N/A")),
                        "company":     clean(j.get("hiring_company", {}).get("name", "N/A")),
                        "location":    location,
                        "url":         j.get("url", "#"),
                        "salary":      clean(j.get("salary_interval", "") or "Not listed"),
                        "salary_min":  j.get("salary_min", 0) or 0,
                        "description": clean(j.get("snippet", "") + " " + j.get("name", "")).lower(),
                        "source":      "ZipRecruiter",
                    })
            except Exception as e:
                print(f"  ZipRecruiter error ({keyword}): {e}")
        return jobs
    except Exception as e:
        print(f"  ZipRecruiter error ({keyword}): {e}")
        return []

def fetch_usajobs(keyword):
    try:
        query = urllib.parse.quote(keyword)
        url   = (
            f"https://data.usajobs.gov/api/search?Keyword={query}"
            f"&ResultsPerPage=5&SortField=OpenDate&SortDirection=Desc"
            f"&JobCategoryCode=2210,2211,2212,2200"
        )
        headers = {
            "Host": "data.usajobs.gov",
            "User-Agent": GMAIL_USER,
            "Authorization-Key": os.environ.get("USAJOBS_API_KEY", ""),
        }
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        jobs  = []
        items = data.get("SearchResult", {}).get("SearchResultItems", [])
        for item in items[:5]:
            j       = item.get("MatchedObjectDescriptor", {})
            locs    = j.get("PositionLocation", [{}])
            loc     = locs[0].get("LocationName", "N/A") if locs else "N/A"
            pay     = j.get("PositionRemuneration", [{}])
            sal_min = float(pay[0].get("MinimumRange", 0)) if pay else 0
            sal_max = float(pay[0].get("MaximumRange", 0)) if pay else 0
            jobs.append({
                "title":       clean(j.get("PositionTitle", "N/A")),
                "company":     clean(j.get("OrganizationName", "Federal Agency")),
                "location":    clean(loc),
                "url":         j.get("PositionURI", "#"),
                "salary":      f"${sal_min:,.0f} - ${sal_max:,.0f}" if sal_min else "Not listed",
                "salary_min":  sal_min,
                "description": j.get("PositionTitle", "").lower(),
                "source":      "USAJobs (Federal)",
            })
        return jobs
    except Exception as e:
        print(f"  USAJobs error ({keyword}): {e}")
        return []


def fetch_remotive(keyword):
    try:
        import re as re_mod
        query = urllib.parse.quote(keyword)
        url   = f"https://remotive.com/remote-jobs/feed?search={query}"
        req   = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0"
        })
        with urllib.request.urlopen(req, timeout=10) as r:
            rss = r.read().decode("utf-8", errors="replace")
        items = re_mod.findall(r"<item>(.*?)</item>", rss, re_mod.DOTALL)
        jobs  = []
        for item in items[:5]:
            title   = re_mod.search(r"<title><!\[CDATA\[(.*?)\]\]></title>", item)
            link    = re_mod.search(r"<link>(.*?)</link>", item)
            company = re_mod.search(r"<dc:creator><!\[CDATA\[(.*?)\]\]></dc:creator>", item)
            if not title:
                continue
            jobs.append({
                "title":       clean(title.group(1)),
                "company":     clean(company.group(1)) if company else "N/A",
                "location":    "Remote",
                "url":         link.group(1).strip() if link else "#",
                "salary":      "Not listed",
                "salary_min":  0,
                "description": title.group(1).lower(),
                "source":      "Remotive",
            })
        return jobs
    except Exception as e:
        print(f"  Remotive error ({keyword}): {e}")
        return []


# ---------------------------------------------------------------------------
# Extra boards: Remote OK, We Work Remotely, and contractor Workday sites.
# These boards aren't keyword-searched per location, so each fetcher keeps
# only titles that look like the roles we want (ROLE_TERMS).
# ---------------------------------------------------------------------------

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0"

ROLE_TERMS = [
    "help desk", "helpdesk", "service desk", "desktop support", "it support",
    "technical support", "support specialist", "support technician", "support analyst",
    "it technician", "it specialist", "it analyst", "systems administrator",
    "system administrator", "sysadmin", "iam", "identity", "access management",
    "security analyst", "soc analyst", "cloud security", "cybersecurity analyst",
    "information security analyst", "it administrator", "m365", "azure administrator",
]

US_OK_REGIONS = ["anywhere", "worldwide", "united states", "usa", "north america", "americas"]


def is_target_role(title):
    t = f" {title.lower()} "
    return any(term in t for term in ROLE_TERMS)


def is_us_friendly(region):
    r = (region or "").lower().strip()
    if not r:
        return True
    if re.search(r"\bus\b", r):
        return True
    return any(x in r for x in US_OK_REGIONS)


REMOTEOK_TAGS = ["security", "sysadmin", "support", "devops"]
MAX_AGE_DAYS = 30


def fetch_remoteok():
    """Remote OK public API. Their terms ask that we link back and name Remote OK as the source."""
    jobs = []
    cutoff = datetime.now().timestamp() - MAX_AGE_DAYS * 86400
    for tag in REMOTEOK_TAGS:
        try:
            req = urllib.request.Request(f"https://remoteok.com/api?tag={tag}", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8", errors="replace"))
            for j in data[1:]:  # element 0 is the legal notice
                title = j.get("position", "")
                if not title or not is_target_role(title):
                    continue
                if int(j.get("epoch") or 0) < cutoff:
                    continue
                region = j.get("location", "")
                if not is_us_friendly(region):
                    continue
                smin, smax = j.get("salary_min") or 0, j.get("salary_max") or 0
                jobs.append({
                    "title":       clean(title),
                    "company":     clean(j.get("company")),
                    "location":    f"Remote ({clean(region)})" if region else "Remote",
                    "url":         j.get("url") or "https://remoteok.com",
                    "salary":      f"${smin:,} - ${smax:,}" if smin else "Not listed",
                    "salary_min":  smin,
                    "description": title.lower(),
                    "source":      "Remote OK",
                })
        except Exception as e:
            print(f"  Remote OK error ({tag}): {e}")
    return jobs


WWR_FEEDS = {
    "remote-devops-sysadmin-jobs": False,  # keep any target-role title
    "remote-customer-support-jobs": True,   # keep only technical / IT support titles
}


def fetch_weworkremotely():
    jobs = []
    for feed, tech_only in WWR_FEEDS.items():
        try:
            req = urllib.request.Request(f"https://weworkremotely.com/categories/{feed}.rss",
                                         headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                rss = r.read().decode("utf-8", errors="replace")
            for item in re.findall(r"<item>(.*?)</item>", rss, re.DOTALL):
                def tag(name):
                    m = re.search(rf"<{name}>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{name}>", item, re.DOTALL)
                    return m.group(1).strip() if m else ""
                raw_title = tag("title")
                company, _, title = raw_title.partition(": ")
                if not title:
                    company, title = "N/A", raw_title
                if not is_target_role(title):
                    continue
                if tech_only and not any(k in title.lower() for k in ["technical", "it ", "help desk", "helpdesk", "service desk", "desktop"]):
                    continue
                region = tag("region")
                if not is_us_friendly(region):
                    continue
                jobs.append({
                    "title":       clean(title),
                    "company":     clean(company),
                    "location":    f"Remote ({clean(region)})" if region else "Remote",
                    "url":         tag("link") or tag("guid") or "https://weworkremotely.com",
                    "salary":      "Not listed",
                    "salary_min":  0,
                    "description": title.lower(),
                    "source":      "We Work Remotely",
                })
        except Exception as e:
            print(f"  We Work Remotely error ({feed}): {e}")
    return jobs


# Government contractors on Workday: (display name, tenant, wd host, site).
# Only remote / teleworker postings are kept, so no relocation to the DC area.
WORKDAY_SITES = [
    ("Leidos",       "leidos", "wd5", "External"),
    ("GDIT",         "gdit",   "wd5", "External_Career_Site"),
    ("CACI",         "caci",   "wd1", "External"),
    ("Booz Allen",   "bah",    "wd1", "BAH_Jobs"),
    ("SAIC",         "saic",   "wd1", "External"),
]


def fetch_workday(keyword):
    jobs = []
    for name, tenant, wd, site in WORKDAY_SITES:
        try:
            base = f"https://{tenant}.{wd}.myworkdayjobs.com"
            body = json.dumps({"appliedFacets": {}, "limit": 20, "offset": 0,
                               "searchText": f"{keyword} remote"}).encode()
            req = urllib.request.Request(f"{base}/wday/cxs/{tenant}/{site}/jobs", data=body, method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "Accept": "application/json", "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8", errors="replace"))
            for p in data.get("jobPostings", []):
                title = p.get("title", "")
                loc   = p.get("locationsText", "")
                text  = f"{title} {loc}".lower()
                if "remote" not in text and "telework" not in text:
                    continue
                if not is_target_role(title):
                    continue
                if "30+" in (p.get("postedOn") or ""):
                    continue
                jobs.append({
                    "title":       clean(title),
                    "company":     name,
                    "location":    f"Remote ({clean(loc)})",
                    "url":         f"{base}/{site}{p.get('externalPath', '')}",
                    "salary":      "Not listed",
                    "salary_min":  0,
                    "description": title.lower(),
                    "source":      "Contractor Careers (Workday)",
                })
        except Exception as e:
            print(f"  Workday error ({name}, {keyword}): {e}")
    return jobs


def deduplicate(jobs):
    seen, result = set(), []
    for j in jobs:
        key = dedupe_key(j)
        if key not in seen:
            seen.add(key)
            result.append(j)
    return result


# States and cities we never want
BLOCKED_LOCATIONS = [
    "new york", "seattle", "chicago", "boston", "austin",
    "denver", "atlanta", "dallas", "houston", "phoenix",
    "miami", "portland", "minneapolis", "detroit", "las vegas",
    "nashville", "charlotte", "raleigh", "washington dc",
    "washington, dc", "arlington", "virginia", "texas", "florida",
    "georgia", "illinois", "new jersey", "massachusetts",
    "north carolina", "ohio", "michigan", "pennsylvania",
    "colorado", "arizona", "oregon", "washington state",
    "new york, ny", "ny, ny", ", ny", ", tx", ", fl",
    ", ga", ", il", ", nj", ", ma", ", nc", ", oh",
    ", mi", ", pa", ", co", ", az", ", or", ", wa",
    ", va", ", dc", ", md", ", mn", ", mo", ", tn",
    "brooklyn", "manhattan", "bronx", "queens",
]

ALLOWED_LOCATIONS = [
    "remote", "brentwood", "antioch", "concord",
    "walnut creek", "livermore", "pittsburg", "clayton",
    "pleasant hill", "bay point", "oakley", "discovery bay",
    "california", ", ca", "ca,", "bay area", "east bay",
    "united states", "usa", "nationwide", "anywhere", "n/a"
]

def is_allowed_location(job):
    location = job.get("location", "").lower().strip()

    # On-site California jobs must be a known city within commuting distance of Brentwood
    if too_far(location):
        return False

    # Fully remote jobs pass even if they name an out-of-state office
    # (e.g. "Remote (6314 Remote/Teleworker US)" or "Remote - Arlington, VA").
    # "Remote in <city>" (Indeed) and hybrid/on-site still go through the normal checks.
    is_remote = ("remote" in location or "telework" in location) and "remote in " not in location
    if is_remote and not any(x in location for x in ["hybrid", "on-site", "onsite", "in-office"]):
        return True

    # Block specific out-of-state locations first
    for blocked in BLOCKED_LOCATIONS:
        if blocked in location:
            return False

    # Always allow remote with no state specified
    if location in ["remote", "remote, remote", "anywhere", ""]:
        return True

    # Allow remote if it also mentions California
    if "remote" in location and ("ca" in location or "california" in location):
        return True

    # Allow pure remote with no location info
    if "remote" in location and not any(c.isalpha() and c not in "remote" for c in location.replace("remote", "")):
        return True

    # Allow if no location specified
    if not location or location == "n/a":
        return True

    # Block generic "United States" with no state — too broad
    if location in ["united states", "usa", "us"]:
        return False

    # Check against allowed locations
    for allowed in ALLOWED_LOCATIONS:
        if allowed in location:
            return True

    # If location has "remote" anywhere and passes blocked check, allow it
    if "remote" in location:
        return True

    return False


TOP_SCORE = 8  # jobs at or above this go in "Best matches"


def job_card(j):
    url = escape(j["url"], quote=True)
    reasons = ", ".join(r for r in j["reasons"] if not r.startswith("-")) or "general IT"
    minus = ", ".join(r[1:] for r in j["reasons"] if r.startswith("-"))
    color = "#16a34a" if j["score"] >= TOP_SCORE else ("#ca8a04" if j["score"] >= 3 else "#64748b")
    html = (
        f"<div style='background:white;border:1px solid #e2e8f0;border-radius:6px;padding:14px 16px;margin-bottom:10px;'>"
        f"<div style='float:right;background:{color};color:white;font-weight:bold;border-radius:12px;"
        f"padding:2px 10px;font-size:13px;'>{j['score']}</div>"
        f"<h3 style='margin:0 0 4px;font-size:16px;'><a href='{url}' style='color:#1a56a0;text-decoration:none;'>"
        f"{escape(j['title'])}</a></h3>"
        f"<p style='margin:0 0 4px;color:#64748b;font-size:13px;'>{escape(j['company'])} | {escape(j['location'])} | "
        f"{escape(j['source'])}</p>"
        f"<p style='margin:0 0 4px;color:#16a34a;font-size:13px;'>{escape(pay_label(j['salary'], j.get('salary_min', 0)))}"
        + (f" &nbsp;<span style='color:#475569;'>{escape(commute_label(j['location']))}</span>"
           if commute_label(j['location']) else "")
        + "</p>"
        f"<p style='margin:0 0 4px;font-size:13px;'><b>Matches:</b> {escape(reasons)}"
        + (f" &nbsp;<b style='color:#b45309;'>Watch out:</b> {escape(minus)}" if minus else "")
        + f"</p><p style='margin:0 0 6px;font-size:13px;'><b>Send resume:</b> {escape(j['resume'])}</p>"
    )
    if j["flags"]:
        html += ("<p style='margin:0 0 4px;font-size:13px;color:#b91c1c;'><b>Possible scam:</b> "
                 + escape("; ".join(j["flags"]))
                 + ". Don't send personal info until you've verified the company.</p>")
    for n in j["notes"]:
        html += f"<p style='margin:0 0 4px;font-size:13px;color:#b45309;'><b>Note:</b> {escape(n)}</p>"
    html += (f"<a href='{url}' style='display:inline-block;margin-top:4px;background:#1a56a0;color:white;"
             f"padding:6px 14px;border-radius:4px;text-decoration:none;font-size:13px;'>View and apply</a></div>")
    return html


def build_email(jobs, skipped):
    today = datetime.now().strftime("%B %d, %Y")
    head = (
        f"<html><body style='font-family:Arial,sans-serif;max-width:700px;margin:auto;'>"
        f"<div style='background:#1a56a0;padding:20px;border-radius:8px 8px 0 0;'>"
        f"<h1 style='color:white;margin:0;'>Job Digest</h1>"
    )
    if not jobs:
        return (head + f"<p style='color:#dbeafe;margin:4px 0 0;'>{today}</p></div>"
                f"<div style='padding:20px;'><p>No new postings today. {skipped} jobs were filtered "
                f"(already seen, overqualified, location, or below ${MIN_SALARY:,}).</p></div></body></html>")

    jobs = sorted(jobs, key=lambda j: j["score"], reverse=True)
    local = [j for j in jobs if j.get("track") == "local" and not j["flags"]]
    it_jobs = [j for j in jobs if j.get("track") != "local"]
    best = [j for j in it_jobs if j["score"] >= TOP_SCORE and not j["flags"]]
    flagged = [j for j in jobs if j["flags"]]
    rest = [j for j in it_jobs if j not in best and j not in flagged]

    html = head + (
        f"<p style='color:#dbeafe;margin:4px 0 0;'>{today} - {len(jobs)} new | {len(best)} best matches | "
        f"{skipped} filtered out</p></div>"
        f"<div style='padding:20px;background:#f8fafc;border:1px solid #e2e8f0;'>"
        f"<p style='margin:0 0 14px;font-size:13px;color:#475569;'>Ranked by fit score (higher is better). "
        f"Each job shows which resume to send. Nothing here was applied to automatically.</p>"
    )
    sections = [("Best IT matches", best), ("Local entry-level jobs (Amazon, Kaiser, Sutter, John Muir, BART)", local),
                ("Other new IT jobs", rest), ("Check before applying", flagged)]
    for name, group in sections:
        if not group:
            continue
        html += (f"<h2 style='color:#1a56a0;border-bottom:2px solid #1a56a0;padding-bottom:6px;font-size:18px;'>"
                 f"{name} ({len(group)})</h2>")
        html += "".join(job_card(j) for j in group)

    html += (
        f"<p style='color:#64748b;font-size:12px;text-align:center;margin-top:20px;'>"
        f"Automated digest for Brandon Coston - github.com/mmcos925-prog<br>"
        f"Applied to something? Log it in your <a href='{TRACKER_URL}'>application tracker</a>. "
        f"Drive times are rough estimates without traffic.<br>"
        f"Some listings via <a href='https://remoteok.com'>Remote OK</a> and "
        f"<a href='https://weworkremotely.com'>We Work Remotely</a>.</p>"
        f"</div></body></html>"
    )
    return html


def build_alert(jobs):
    jobs = sorted(jobs, key=lambda j: j["score"], reverse=True)
    return (
        "<html><body style='font-family:Arial,sans-serif;max-width:700px;margin:auto;'>"
        "<div style='background:#b45309;padding:16px 20px;border-radius:8px 8px 0 0;'>"
        f"<h1 style='color:white;margin:0;font-size:22px;'>New strong match{'es' if len(jobs) > 1 else ''}</h1>"
        "<p style='color:#fef3c7;margin:4px 0 0;'>Just posted. Popular jobs can close within days, so apply soon.</p></div>"
        "<div style='padding:20px;background:#f8fafc;border:1px solid #e2e8f0;'>"
        + "".join(job_card(j) for j in jobs)
        + f"<p style='color:#64748b;font-size:12px;text-align:center;'>Log applications in your "
          f"<a href='{TRACKER_URL}'>application tracker</a>. The full list still comes in tomorrow's digest.</p>"
        "</div></body></html>"
    )


def send_email(html_body, job_count, skipped, subject=None):
    if not GMAIL_PASS:
        print("Gmail app password not configured")
        return
    today   = datetime.now().strftime("%B %d, %Y")
    subject = subject or f"Job Digest {today} - {job_count} new | {skipped} filtered"
    safe    = html_body.encode("ascii", errors="replace").decode("ascii")
    raw     = (
        f"From: {GMAIL_USER}\r\n"
        f"To: {NOTIFY_EMAIL}\r\n"
        f"Subject: {subject}\r\n"
        f"MIME-Version: 1.0\r\n"
        f"Content-Type: text/html; charset=us-ascii\r\n"
        f"\r\n"
        f"{safe}"
    )
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(GMAIL_USER, GMAIL_PASS)
            server.sendmail(GMAIL_USER, NOTIFY_EMAIL,
                          raw.encode("ascii", errors="replace"))
        print(f"Email sent - {job_count} new jobs | {skipped} filtered")
    except Exception as e:
        print(f"Email failed: {e}")


def collect_jobs(mode):
    jobs = []
    print("  Searching: Amazon, TEKsystems, Kaiser, Sutter, John Muir, BART, Contra Costa County, nearby cities")
    for name, fetch in [("Amazon", fetch_amazon), ("TEKsystems", fetch_teksystems), ("Kaiser", fetch_kaiser),
                        ("Sutter", fetch_sutter), ("John Muir", fetch_johnmuir), ("BART", fetch_bart),
                        ("Contra Costa County", fetch_contracosta), ("Cities", fetch_cities)]:
        found = fetch()
        print(f"    {name}: {len(found)} postings")
        jobs += found
    if mode == "alert":
        return jobs  # alerts only watch the employer sites, which post and fill fastest

    for keyword in JOB_KEYWORDS:
        print(f"  Searching: {keyword}")
        # Branch, dispatch and trade jobs are in-person: skip the "remote" search for them to save API calls
        locs = [l for l in LOCATIONS if l != "remote"] if keyword in LOCAL_ONLY_KEYWORDS else LOCATIONS
        for loc in locs:
            jobs += fetch_adzuna(keyword, loc)
            jobs += fetch_indeed(keyword, loc)
        jobs += fetch_dice(keyword)
        jobs += fetch_usajobs(keyword)
        jobs += fetch_remotive(keyword)
        jobs += fetch_workday(keyword)

    print("  Searching: Remote OK + We Work Remotely")
    jobs += fetch_remoteok()
    jobs += fetch_weworkremotely()
    return jobs


def main():
    mode = os.environ.get("JOB_MODE", "digest").strip().lower()
    seen     = load_seen()

    # GitHub sometimes skips scheduled runs (especially on the hour), so if today's 8 AM digest
    # hasn't gone out yet, the first run after 15:00 UTC sends it instead of an alert.
    now_utc = datetime.now(timezone.utc)
    digest_marker = f"digest:{now_utc.strftime('%Y-%m-%d')}"
    if mode == "alert" and now_utc.hour >= DIGEST_HOUR_UTC and digest_marker not in seen:
        print("Today's digest hasn't been sent yet - sending it now instead of an alert")
        mode = "digest"
    global ADZUNA_TODAY
    ADZUNA_TODAY = digest_marker not in seen
    if mode == "digest" and not ADZUNA_TODAY:
        print("Today's Adzuna searches already ran - skipping Adzuna to stay under its daily limit")
    print(f"Starting job search ({mode}) - {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    all_jobs = deduplicate(collect_jobs(mode))
    print(f"Found {len(all_jobs)} unique postings before filtering")

    filtered  = []
    skipped   = 0
    new_seen  = set(seen)

    for job in all_jobs:
        jid = job_id(job)
        if jid in seen:
            skipped += 1
            continue
        # Entry-level non-IT jobs at nearby employers (custodian, cashier, front desk, etc.)
        if local_role(job):
            mins = commute_minutes(job.get("location", ""))
            if mins is None or mins > MAX_COMMUTE_MIN or not meets_salary(job):
                skipped += 1
                continue
            job = annotate_local(job, mins)
            if mode == "alert":
                if job["score"] >= ALERT_SCORE and not job["flags"]:
                    filtered.append(job)
                    new_seen.add(jid)
                continue
            filtered.append(job)
            new_seen.add(jid)
            continue
        if not is_entry_level(job):
            skipped += 1
            if mode == "digest":
                print(f"  FILTERED (experience): {job.get('title')} | {job.get('company')}")
            continue
        if not meets_salary(job):
            skipped += 1
            if mode == "digest":
                print(f"  FILTERED (salary): {job.get('title')} | {job.get('company')}")
            continue
        if not is_allowed_location(job):
            skipped += 1
            if mode == "digest":
                print(f"  FILTERED (location): {job.get('title')} | {job.get('location')} | {job.get('source')}")
            continue
        job = annotate(job)
        if job["score"] <= 0 and job["source"] in ("Amazon Jobs", "Kaiser Careers", "TEKsystems"):
            skipped += 1  # employer sites return every kind of job; keep only ones with some IT match
            continue
        if job["score"] < 0:
            skipped += 1  # more red flags than matches (management, senior, unrelated field): not worth showing
            continue
        if mode == "alert":
            # Only strong, clean matches are alerted and marked seen; the rest wait for the daily digest.
            if job["score"] >= ALERT_SCORE and not job["flags"]:
                filtered.append(job)
                new_seen.add(jid)
            continue
        filtered.append(job)
        new_seen.add(jid)

    if mode == "digest":
        # Remember that today's digest went out; keep only the last few markers
        new_seen = {s for s in new_seen if not s.startswith("digest:")} | {digest_marker}
    save_seen(new_seen)
    print(f"After filtering: {len(filtered)} new | {skipped} filtered out")
    for j in sorted(filtered, key=lambda j: j["score"], reverse=True)[:15]:
        flag = " [CHECK: " + "; ".join(j["flags"]) + "]" if j["flags"] else ""
        print(f"  {j['score']:>3} | {j['title']} | {j['company']} | {j['location']} | {j['resume']}{flag}")

    if mode == "alert":
        if filtered:
            top = max(filtered, key=lambda j: j["score"])
            subject = f"New match: {top['title']} at {top['company']}"
            if len(filtered) > 1:
                subject += f" (+{len(filtered) - 1} more)"
            send_email(build_alert(filtered), len(filtered), skipped, subject=subject)
        else:
            print("No strong new matches - no alert sent")
        return

    html = build_email(filtered, skipped)
    send_email(html, len(filtered), skipped)


if __name__ == "__main__":
    main()
