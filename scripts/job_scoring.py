"""
Scores each job against Brandon's background, picks which resume version to send,
and flags signs of a recruiting scam. Used by job_scraper.py to rank the daily digest.
Nothing here applies to jobs: it only helps decide which ones are worth applying to.
"""
import re
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Fit score
# ---------------------------------------------------------------------------

# (pattern, points, label). Patterns are regexes matched against lowercase text.
POSITIVE = [
    (r"help ?desk|service desk", 3, "help desk"),
    (r"desktop support|deskside", 3, "desktop support"),
    (r"\bit support\b|technical support|support (specialist|technician|analyst|associate)|\bit technician\b|"
     r"technology (technician|support)|computer (and|&) network tech|geek squad|technical specialist|"
     r"\bit specialist\b|computer technician|\bpc technician\b", 3, "IT support"),
    (r"apprentice|internship|\bintern\b|trainee|no experience (required|necessary)|will train|paid training|"
     r"training provided", 2, "training provided"),
    (r"\bfield\b.*technician|deployment|imaging|data center", 2, "field/deployment"),
    (r"\btier (1|i)\b|\blevel (1|i)\b|\bl1\b", 2, "tier 1"),
    (r"entry[- ]level|early[- ]career|junior|\bjr\.?\b", 2, "entry level"),
    (r"\b(analyst|technician|specialist|associate|administrator) (i|1)\b", 2, "level I"),
    (r"\bnoc\b|network operations", 3, "NOC"),
    (r"\bsoc\b|security operations", 3, "SOC"),
    (r"\biam\b|identity|access management|provisioning", 3, "identity/access"),
    (r"\bentra\b|azure ad|active directory", 3, "Entra/AD"),
    (r"\bsso\b|single sign-on|\bmfa\b|multi-?factor|okta", 2, "SSO/MFA"),
    (r"microsoft 365|office 365|\bm365\b|\bo365\b|intune", 2, "Microsoft 365"),
    (r"\baws\b|amazon web services", 2, "AWS"),
    (r"security\+|comptia", 2, "CompTIA"),
    (r"dispatcher|dispatch (center|operator|coordinator)", 3, "dispatch"),
    (r"critical facilit|mission critical|data center (operations|technician|tech\b)", 3, "data center"),
    (r"low[- ]voltage|security systems? tech|alarm (installer|technician|tech\b)|access control tech|fire alarm tech",
     3, "low voltage / security systems"),
    (r"electrician|electrical (experience|background|systems)|\bibew\b|nfpa 70e", 2, "electrical background"),
    (r"\balarm\b|central station|monitoring (center|operator|specialist|representative|agent)", 3, "alarm monitoring"),
    (r"\bgsoc\b|global security operations", 3, "GSOC"),
    (r"\bmsp\b|managed service provider", 1, "MSP"),
    (r"overnight|night shift|graveyard|3rd shift|third shift", 2, "overnight"),
    (r"\bremote\b", 1, "remote"),
]

NEGATIVE = [
    (r"\bsenior\b|\bsr\.?\b", -4, "senior"),
    (r"\blead\b|\bprincipal\b|\barchitect\b|\bmanager\b|\bdirector\b", -4, "leadership"),
    (r"\b([5-9]|1[0-9])\+? years", -4, "5+ years"),
    (r"\b[34]\+? years", -2, "3-4 years"),
    (r"ts/sci|top secret|polygraph|clearance required|active (secret|clearance)", -5, "clearance"),
    (r"\bcissp\b|\bccnp\b", -2, "advanced cert"),
    (r"truck|freight|\bcdl\b|load board|towing", -5, "trucking dispatch"),
    (r"bilingual|spanish (required|fluency)|fluent in spanish", -3, "bilingual required"),
]


# Schools hire IT techs with a high school diploma, good benefits and steady hours
SCHOOLS = re.compile(r"school district|unified|union high|community college|college district|los medanos|"
                     r"edjoin\.org|\busd\b", re.I)


# Alarm and security monitoring companies: their dispatch and monitoring jobs are a direct path into GSOC/SOC work
ALARM_COMPANIES = re.compile(
    r"bay alarm|\badt\b|vivint|brinks home|securitas|allied universal|johnson controls|pinkerton|"
    r"guardian protection|vector security|simplisafe|frontpoint|cops monitoring|rapid response monitoring|"
    r"affiliated monitoring|monitronics|alarm\.com|protection one|sonitrol|pye[- ]barker|g4s|garda", re.I)


def score_job(job):
    """Return (score, reasons): higher is a better fit."""
    text = f"{job.get('title', '')} {job.get('description', '')}".lower()
    title = job.get("title", "").lower()
    score, reasons = 0, []
    for pattern, points, label in POSITIVE:
        if re.search(pattern, text):
            # Title matches count double: they say what the job really is.
            pts = points * 2 if re.search(pattern, title) else points
            score += pts
            reasons.append(label)
    if re.search(r"\bbank\b|banking|credit union|financial institution",
                 f"{job.get('company') or ''} {job.get('title', '')}", re.I):
        score += 2
        reasons.append("bank / credit union")
    if SCHOOLS.search(f"{job.get('company') or ''} {job.get('url') or ''}"):
        score += 2
        reasons.append("school district / college")
    if ALARM_COMPANIES.search(job.get("company") or ""):
        score += 3
        reasons.append("alarm/security company")
    for pattern, points, label in NEGATIVE:
        if re.search(pattern, text):
            score += points
            reasons.append(f"-{label}")
    return score, reasons


# ---------------------------------------------------------------------------
# Which resume to send
# ---------------------------------------------------------------------------

RESUME_TRACKS = [
    (r"critical facilit|mission critical|low[- ]voltage|security systems? tech|alarm (installer|technician)|"
     r"access control tech|fire alarm tech", "Trade/Facilities (ask Claude to make one)"),
    (r"\balarm\b|central station|security dispatch|\bgsoc\b|monitoring (center|operator|representative|agent)|911|emergency dispatch",
     "SOC Analyst"),
    (r"dispatcher|geek squad|technical specialist|\bgenius\b|tech support", "Tech Support (customer service)"),
    (r"\bnoc\b|network operations|\bsoc\b|security operations|911|monitoring", "NOC Technician"),
    (r"\biam\b|identity|access management|entra|azure ad|okta|provisioning", "IT Support (identity-focused)"),
    (r"help ?desk|service desk|desktop support|\bit support\b|technical support|technology technician", "Tech Support (customer service)"),
    (r"\bfield\b|deployment|imaging|refresh|warehouse|fulfillment|data center", "Field IT Technician"),
    (r"cloud|\baws\b|security analyst|cyber", "Cloud Security (v4)"),
]


def pick_resume(job):
    text = f"{job.get('title', '')} {job.get('description', '')}".lower()
    if (job.get("company") or "").lower() == "amazon" and re.search(
            r"\bit\b|support|technician|network|data center|help ?desk", text):
        return "Amazon IT Support"
    for pattern, name in RESUME_TRACKS:
        if re.search(pattern, text):
            return name
    return "Tech Support (customer service)"


# ---------------------------------------------------------------------------
# Scam and fine-print flags
# ---------------------------------------------------------------------------

SCAM_PHRASES = [
    (r"telegram|whatsapp|signal app|google hangouts|chat interview|text interview", "Interview over chat app"),
    (r"purchase (your own )?equipment|buy equipment|equipment (check|reimbursement)", "Asks you to buy equipment"),
    (r"cashier'?s check|deposit (a|the) check|send you a check|wire transfer|gift cards?|bitcoin|crypto(currency)? payment",
     "Mentions checks, wires, gift cards, or crypto"),
    (r"training fee|pay for (your )?training|starter kit|upfront fee", "Asks for money up front"),
    (r"no interview|hired immediately|instant hire", "Promises hiring without an interview"),
]

# Real job boards and applicant tracking systems. A link to anything else whose
# domain looks like "<company>-careers.com" or "<company>jobs.net" gets flagged.
TRUSTED_HOSTS = [
    "myworkdayjobs.com", "workday.com", "greenhouse.io", "lever.co", "icims.com",
    "smartrecruiters.com", "ashbyhq.com", "jobvite.com", "taleo.net", "successfactors.com",
    "adp.com", "paylocity.com", "bamboohr.com", "ultipro.com", "ukg.com",
    "indeed.com", "linkedin.com", "dice.com", "usajobs.gov", "remoteok.com",
    "weworkremotely.com", "remotive.com", "adzuna.com", "ziprecruiter.com", "glassdoor.com",
    "amazon.jobs", "edjoin.org", "jobs.adt.com", "jobvite.com", "kaiserpermanentejobs.org", "sutterhealth.org", "governmentjobs.com", "kaiserpermanente.org", "teksystems.com", "careerbuilder.com", "monster.com", "simplyhired.com",
]

# Matched against the site's own name (e.g. "avalara-careers" in avalara-careers.com),
# not subdomains, so jobs.aerotek.com or careers.company.com are fine.
CAREERS_LOOKALIKE = re.compile(r"careers?|jobs?|hiring|recruit")


def scam_flags(job):
    flags = []
    text = f"{job.get('title', '')} {job.get('description', '')}".lower()
    for pattern, label in SCAM_PHRASES:
        if re.search(pattern, text):
            flags.append(label)

    host = urlparse(job.get("url", "")).netloc.lower().split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    trusted = any(host == t or host.endswith("." + t) for t in TRUSTED_HOSTS)
    site_name = host.split(".")[-2] if host.count(".") >= 1 else host
    if host and not trusted and CAREERS_LOOKALIKE.search(site_name):
        flags.append(f"Unfamiliar careers-style domain ({host}): check it on the company's main website")

    company = (job.get("company") or "").strip().lower()
    if company in ("", "n/a", "confidential", "unknown", "company confidential"):
        flags.append("Company not named")

    title = job.get("title", "").lower()
    if job.get("salary_min", 0) >= 120000 and re.search(r"entry|junior|tier 1|help ?desk|support", title):
        flags.append("Unusually high pay for an entry-level title")
    return flags


def fine_print(job):
    """Non-scam notes worth knowing before applying."""
    notes = []
    loc = (job.get("location") or "").lower()
    m = re.search(r"remote in [^,]+,\s*([a-z]{2})\b", loc)
    if m and m.group(1) != "ca":
        notes.append(f"'Remote in {m.group(1).upper()}' usually means you must live in that state")
    return notes


def annotate(job):
    """Add score, reasons, resume, flags, and notes to a job dict."""
    job["score"], job["reasons"] = score_job(job)
    job["resume"] = pick_resume(job)
    job["flags"] = scam_flags(job)
    job["notes"] = fine_print(job)
    return job


# ---------------------------------------------------------------------------
# Local entry-level (non-IT) jobs at nearby employers
# ---------------------------------------------------------------------------

LOCAL_EMPLOYERS = {"kaiser permanente", "sutter health", "john muir health", "bart", "amazon",
                   "contra costa county", "city of brentwood", "city of antioch", "city of pittsburg"}

# (pattern, label, resume to send)
LOCAL_ROLES = [
    (r"dispatch", "dispatch", "Medical Telephone Operator"),
    (r"process assistant|learning ambassador|fulfillment|warehouse|sortation|delivery station|"
     r"transportation associate|\bdock\b|stow|outbound|inbound|ship(ping)? associate|receive",
     "Amazon warehouse", "Amazon Process Assistant"),
    (r"environmental services|\bevs\b|housekeep|custodian|janitor|porter|laundry|linen", "custodial / EVS",
     "Environmental Services"),
    (r"food service|dietary|nutrition (aide|assistant|services)|dishwasher|\bcook\b", "food service",
     "Environmental Services"),
    (r"transporter|materials? handler|warehouse|stock|supply (tech|aide|clerk)|mail|courier", "warehouse / transport",
     "Amazon Process Assistant"),
    (r"cashier|receptionist|front desk|patient access|registration|admitting|scheduler|call center|"
     r"customer service|unit (secretary|clerk)|office clerk|\bclerk\b", "front desk / clerical",
     "Kaiser Receptionist"),
    (r"security officer|community services officer|parking", "security", "Kaiser Receptionist"),
    (r"electrician|electrical|maintenance (worker|helper|mechanic)|stationary engineer|utility worker|"
     r"facilities (tech|technician)|building engineer", "electrical / facilities",
     "Trade resume (ask Claude to make one)"),
]

LOCAL_EXCLUDE = re.compile(
    r"\b(manager|mgr|supervisor|director|lead|senior|sr\.?|chief|principal|coordinator|specialist iii|"
    r"rn|nurse|physician|therapist|pharmacist|technologist|sonographer|psychotherapist|social worker|"
    r"engineer (ii|iii|iv)|iii|iv|v)\b", re.I)


# IT titles always go through the IT track, even at the local employers
IT_TITLE = re.compile(r"\bit\b|help ?desk|service desk|desktop|technician|engineer|data center|network|"
                      r"systems|software|security analyst|cyber|cloud", re.I)


# Entry-level bank and credit union branch jobs, from any employer near home (builds customer service experience)
BANK_TITLES = re.compile(r"\bteller\b|personal banker|universal banker|relationship banker|banking associate|"
                         r"banker associate|member service(s)? (representative|rep|specialist)|"
                         r"financial service(s)? representative|branch associate", re.I)
BANK_RESUME = "Tech Support (customer service)"


def local_role(job):
    """Return (label, resume) if the title is an entry-level local role, else None."""
    title = job.get("title", "").lower()
    if BANK_TITLES.search(title) and not LOCAL_EXCLUDE.search(title):
        return "bank / credit union", BANK_RESUME
    if (job.get("company") or "").lower() not in LOCAL_EMPLOYERS:
        return None
    if LOCAL_EXCLUDE.search(title) or IT_TITLE.search(title):
        return None
    for pattern, label, resume in LOCAL_ROLES:
        if re.search(pattern, title):
            return label, resume
    return None


HOSPITALS = {"kaiser permanente", "sutter health", "john muir health"}
PRIORITY_TITLE = re.compile(r"environmental services|\bevs\b|housekeep|custodian|janitor|"
                            r"cashier|receptionist|front desk|dispatch", re.I)
# Big employers with large IT teams and internal job boards: a non-IT job here is a path into IT
STEPPING_STONE = re.compile(r"\bamazon\b|kaiser|sutter|john muir|bay alarm|contra costa county|\bbart\b|"
                            r"wells fargo|bank of america|chase|best buy|\bapple\b", re.I)
CREDIT_UNION = re.compile(r"credit union|\bpatelco\b|golden 1|travis credit|\bfcu\b", re.I)
PRIORITY_FLOOR = 10  # matches the fast-alert cutoff in job_scraper.py


def is_hospital_priority(job):
    return ((job.get("company") or "").lower() in HOSPITALS
            and bool(PRIORITY_TITLE.search(job.get("title", ""))))


def score_local(job, commute_min):
    text = f"{job.get('title', '')} {job.get('description', '')}".lower()
    label, _ = local_role(job)
    score, reasons = 6, [label]
    if commute_min is not None:
        if commute_min <= 30:
            score, reasons = score + 3, reasons + ["close to home"]
        elif commute_min <= 45:
            score, reasons = score + 1, reasons + ["short commute"]
    if re.search(r"full[- ]time", text):
        score, reasons = score + 2, reasons + ["full-time"]
    if re.search(r"night|overnight|noc shift|graveyard", text):
        score, reasons = score + 2, reasons + ["night shift"]
    if re.search(r"per diem|on-call|call-in|\b1 hours\b", text):
        score, reasons = score - 2, reasons + ["-on-call/per diem"]
    # Housekeeping and cashier/front desk jobs at the hospitals are always strong matches,
    # so they land near the top of the digest and trigger fast alerts.
    if STEPPING_STONE.search(job.get("company") or ""):
        score, reasons = score + 2, reasons + ["stepping stone to internal IT"]
    if label == "bank / credit union":
        if CREDIT_UNION.search(f"{job.get('company', '')} {text}"):
            score, reasons = score + 2, reasons + ["credit union"]
        if re.search(r"no sales goals|non-commission|no quotas", text):
            score, reasons = score + 1, reasons + ["no sales quotas"]
    if is_hospital_priority(job):
        score, reasons = max(score, PRIORITY_FLOOR), ["hospital priority"] + reasons
    return score, reasons


def annotate_local(job, commute_min):
    job["track"] = "local"
    job["score"], job["reasons"] = score_local(job, commute_min)
    job["resume"] = local_role(job)[1]
    job["flags"] = scam_flags(job)
    job["notes"] = fine_print(job)
    return job
