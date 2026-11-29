# India SWE Job Search

A local, read-only job-search pipeline for **software engineers in India**. It crawls company job boards and LinkedIn's public job search, filters roles against *your* requirements (level, years asked, city, pay floor, stack), scores them, and puts everything into a single offline **dashboard** where you can mark each role (Applied, Interviewing…) and keep notes.

**Live dashboard: https://24yash.github.io/india-swe-job-search/** (GitHub Pages serves whatever is on `main`, so it shows the latest committed crawl). Your Applied/comment marks are saved in your own browser.

The repo ships with a real data snapshot (see `output/`): about 200 ranked roles, 100+ leads and a bank of about 600 companies with pay evidence. Open `dashboard.html` to browse it right away, or personalise it and re-crawl.

![Dashboard: ranked shortlist with pay evidence, stack, status and comments](docs/dashboard-shortlist.png)

<details><summary>More screenshots: leads and company bank</summary>

![Leads: roles that pass every filter except pay evidence](docs/dashboard-leads.png)
![Company bank: every tracked company, hiring or quiet, with pay evidence and coverage](docs/dashboard-company-bank.png)

</details>

Tip: link straight to a tab with `dashboard.html#lead` or `dashboard.html#companies`.

> Scores and "gaps" in the snapshot were computed with the example profile in `profile.json` (backend/platform, 0–3 years, ₹20 LPA+, Java-leaning). Re-run with your own profile to re-rank.

---

## Quick start (human)

```bash
git clone https://github.com/24yash/india-swe-job-search && cd india-swe-job-search
python3 -m pip install requests        # the only dependency (Python 3.10+)
open dashboard.html                    # browse the shipped snapshot (macOS; xdg-open on Linux)
```

To use your own requirements:

1. Edit **`profile.json`**, at minimum:
   - `max_min_years`: the highest "N+ years" ask you'll accept;
   - `min_pay_lpa`: your pay floor;
   - `title`: which titles count (see *Filters* below: core `include`, the `exclude` lists, and opt-in `families` such as `ai`, `infra`, `data`);
   - `stack`: keywords and weights for your skills;
   - `gaps`: skills you lack, flagged per role;
   - `exclude_companies`: **add your current employer**;
   - `linkedin.queries` / `locations`.
2. Run the refresh:
   ```bash
   ./refresh.sh
   ```
   - About 1 minute: every company job board is crawled, and the shortlist and dashboard are rebuilt.
   - Then LinkedIn runs in the background (light mode, ~5–15 min) and rebuilds the dashboard every ~40 postings. Progress: `tail -f output/linkedin.log`.
   - For an occasional exhaustive pass (hours), run `python3 crawl.py --sources linkedin --deep`.
   - LinkedIn progress is saved every ~2 minutes (`linkedin.checkpoint_seconds`) with atomic writes, network drops are retried for ~16 minutes, and re-running the same command on the same day resumes the company sweep where it stopped. Keep a laptop plugged in for `--deep`: on battery it may sleep.
3. Open or reload `dashboard.html`; reload again later to see the LinkedIn results. Your marks carry over (see *Dashboard* below).

## Quick start (AI agent)

If you're an agent (Claude Code, Codex, Cursor…), follow **`.claude/skills/job-search/SKILL.md`**. Claude Code picks it up as the `/job-search` skill. In short:
1. Ask the user for their requirements and write them into `profile.json`.
2. Run `./refresh.sh` (fast sources in ~1 min; LinkedIn continues in the background).
3. Optionally check pay for new companies (below).
4. **Open `dashboard.html` for the user at the end.**

---

## How it works

```
profile.json  companies.json  tiers.json          ← your criteria, boards crawled directly, company bank
        │            │             │
        ▼            ▼             ▼
   crawl.py  ── fetch → normalise → resolve company → filter → score → dedupe
        │      --sources fast      company job boards, 10 in parallel (~1 min)
        │      --sources linkedin  LinkedIn, throttled; re-scores + rebuilds every ~40 postings
        │      --deep              LinkedIn per-city searches + big company sweep (hours; occasional)
        │      --rescore           re-score saved data only (~2 s), e.g. after editing tiers.json
        │
        ├─ output/jobs-<date>.csv              roles passing every filter, ranked
        ├─ output/leads-unverified-pay-<date>.csv   pass everything except pay evidence
        ├─ output/rejected-<date>.csv          dropped roles + reason (to audit the filters)
        ├─ output/rejected-titles-<date>.csv   roles dropped by title alone
        ├─ output/company-bank-<date>.csv      every tracked company: hiring now / quiet / below bar
        └─ output/raw/<source>.json            latest raw data per source (git-ignored); a failed or slow
                                               source keeps its previous data instead of emptying the results
   report.py           → output/shortlist-table-<date>.md
   build_dashboard.py  → dashboard.html (static, data embedded; keeps output/job-archive.json)
```

### Sources
| Source | Covers |
|---|---|
| Greenhouse, Lever, Ashby, SmartRecruiters public APIs | Stripe, Databricks, Rubrik, MongoDB, Razorpay, Groww, CRED, Meesho, Snowflake, Sarvam, Freshworks, Swiggy… |
| Workday search API (each board's own India facet: every India posting, not a capped keyword search) | Cisco, Salesforce, Adobe, eBay, Mastercard, Target, PayPal, Walmart Global Tech, Citi, Capital One, Cadence… |
| Oracle Recruiting Cloud (every India requisition; broad keywords for sites with 3,000+), Eightfold (PCSX and the older v2 API), Rippling public feeds | JPMorgan Chase, American Express, Oracle, Honeywell, BNY, Citi, Qualcomm, Micron, Autodesk, Microsoft, ThoughtSpot, DTCC, HSBC, Netflix, Ericsson |
| Company portals (`portals/`: one small reader per site, plus a generic job-links reader) | Apple, Goldman Sachs, Uber, Juspay, Urban Company, ShareChat, Nutanix, Intuit, D. E. Shaw India |
| Careers-site sitemaps + schema.org JobPosting pages (`portals/sitemap.py`) | Phenom, iCIMS, Avature and SuccessFactors sites and custom ones: Fiserv, WEX, Disney, Arm, BlackRock, Moody's, BCG, Lowe's…; Meta (every job page read once, then cached by ID) and Millennium |
| iCIMS Jibe feeds; Keka, Zoho Recruit, Kula, Darwinbox, Workable, Freshteam and Recruitee pages | AMD, DocuSign, Cvent, ICE; Slice, Acko, Cashfree, Fynd, Jupiter, Zepto, MobiKwik, KreditBee, Delhivery, Innovaccer, Trexquant, Lenskart, Log9… |
| JazzHR, Teamtailor, Avature and custom job-link pages (generic links reader) | Tesco, iRage, AlphaGrep, Jar, FrontRow, D. E. Shaw India… |
| SuccessFactors job feeds (`sitemal.xml`), Jobvite, Zwayam, RippleHire, PyjamaHR, Zappyhire, TurboHire pass-through feeds, Spire2Grow, MediaTek's and Zerodha's job APIs | Standard Chartered, Nomura, PayU, Fujitsu; Aryaka, Forescout; Snapmint, GreyOrange, cult.fit; HDFC Bank, Axis Bank, FreeCharge, Cimpress; Zoid, smallcase; Credgenics; Khatabook, Navi; Myntra; MediaTek; Zerodha |
| Generic readers configured per site: one public JSON call or a page's `__NEXT_DATA__` (`portals/jsonlist.py`, incl. Talent500 for India tech centres), job cards without per-job links (`portals/cards.py`); Klimb, Deel, Homerun, PocketHRMS, Webbtree boards | American Airlines, Deltek, Moglix, Dezerv, Upstox, Pratilipi; Indifi, TransBnk, graph ai; IndiaMART, Zema Global, Ghost, Agilitas, Billdesk |
| Amazon, Atlassian, Google careers | their own endpoints |
| LinkedIn public guest search (no login) | **light (default):** role keywords across India + a 40-company sweep (companies active last run and top-tier employers with no readable board), plus every run the companies whose own board no script can read (`linkedin_every_run` in `tiers.json`: Flipkart, Ola, Revolut, Wayfair, Citadel, UBS, Jio…). **`--deep`:** adds 7-city searches and a 180-company rotating sweep |

Add a company: `python3 discover_ats.py <slug> …` finds its board (Workday: `--workday <tenant>`). **`python3 discover_ats.py --bank`** does this for every company in the bank that has no direct board. It tries likely board names on Greenhouse, Lever, Ashby and SmartRecruiters (and reports Workable and Recruitee boards, which `crawl.py` can't read yet), checks the board's company name, and writes `output/discovered-boards.json` for review. One run turned 42 LinkedIn-only companies into direct sources. **`--careers`** reads boards straight from the careers URLs in the bank and from VC portfolio job boards' apply links, and names companies on platforms the crawler can't read yet (Darwinbox, Keka, Zoho Recruit). **`python3 import_lists.py`** grows the bank from public lists ([moreThanFAANGM](https://github.com/Kaustubh-Natuskar/moreThanFAANGM), [ISJB](https://github.com/pHequals7/isjb) VC portfolios). Put hits in `companies.json`; otherwise add it to `tiers.json` and the LinkedIn sweep will cover it.

**`python3 find_careers.py`** goes further for companies with no known board. It finds each company's website, opens its careers page (rendered in headless Chrome when the job list is built with JavaScript), follows its "open roles" links, and works out which job platform serves the openings. Then it verifies the platform for India roles and the right company. `--more` runs a second pass for Keka, Zoho Recruit and Kula pages, Eightfold tenants, Jibe feeds and JobPosting sitemaps. See [CAREERS_DISCOVERY.md](CAREERS_DISCOVERY.md) for the study behind it, the readers it led to, and how to add more companies.

### Filters (in order; each rejection records its reason)
1. India location.
2. Title, in this order (all regexes in `profile.json` `title`):
   - `exclude`: seniority (including MTS-3+ and SDE-4+), intern/contract, and work that isn't development (SRE/DevOps, data engineering, QA/SDET, recruiters, technical writers, production support), on the whole title;
   - `exclude_head`: words that also name teams or products (manager, lead, director, architect, test, security engineer…), checked only against the title's head when the head is a core title, so "SWE II, Ads Manager" stays and "Engineering Manager" goes;
   - `exclude_level`: III / 3 numerals don't drop a title; the role is dropped only if the job description states no years or more than `max_min_years`;
   - `exclude_client` / `exclude_domain`: stack or domain words (frontend, mobile, hardware design…) that drop a title unless it also carries a strong developer marker (`client_override`, `core_override`, or any core title). Empty `exclude_client` keeps frontend and mobile roles;
   - `include`: core development titles (software engineer/developer in any spelling, SDE/SWE, backend, full stack, MTS, FDE, Programmer Analyst, "<language> developer"…);
   - `exclude_unless_core`: drops a *non*-core title that names non-development work (data engineering, data science, sales, security operations, network, electrical…): "Security Engineer" goes, "Software Engineer - Security" stays;
   - `families` + `families_enabled`: titles with no role word ("Engineer - Target India", "AI Engineer") pass only if their family is enabled **and** the job description shows development work (`software_jd`: at least two development terms, more than hardware/ops penalty terms, and at least one term that means building software). A disabled family keeps its titles out even when `generic` would match.
   Every row carries `role_family`, and the dashboard tags non-core rows. `tests/test_titles.py` holds the audited cases.
3. Profile fit (`profile.json` `fit`): development tracks that don't transfer from your profile are dropped. The shipped example drops embedded/firmware and CRM/low-code platform roles (Salesforce, ServiceNow, Guidewire configuration, SAP ABAP…). A track drops a role when the title names it, when the job description names the role ("As a QA Engineer…"), or when the track's terms outnumber application-stack terms (`fit.app_terms`); a title saying backend / full stack / web / Java overrides it. The shipped example also drops QA and pre-sales work, and SRE or server administration when the description names that role under a development title (the `ops` track). Remove a track from `exclude_tracks` to keep those roles. Job descriptions for titles with no role word must show at least one term that means building software, not just Python or C.
4. Contract, contract-to-hire, intern or campus wording, a post for graduate students, or a dated hiring drive.
   A role someone read in full and recorded in `reviewed.json` as not development work is dropped here too, with its reason.
5. Company pay below the bar, including per-level floors (`below_title`).
6. Experience asked: the years a Bachelor's holder must have. Inside a "Basic / Minimum / Required qualifications" section every requirement applies, so its largest figure counts, while preferred / good-to-have clauses don't; for alternative paths ("Option 1 / Option 2", "… OR …") the cheapest Bachelor's or no-degree path counts, and Master's/PhD-only paths are ignored. Elsewhere the smallest required "N+ years" or "N–M years" counts. Figures are read however they are written ("Five or more years", "4 or more years", "experience of 2 years"); a ceiling ("up to 4 years") or a span starting in months asks for no minimum; a figure that is only a preference ("5–7 years preferred", or under a "Preferred experience" heading) is not a minimum. Years in the title override it, and so do years recorded in `reviewed.json` for a posting read by hand. The years shown and scored are the ones the role is pitched at, which can be higher than this gate: such a role stays listed, scores nothing on level fit, and is hidden on the dashboard unless you tick *Show 4+ yr asks*.
7. A posted INR pay range below the floor.
8. Pay confidence: **Posted** (stated in the JD) › **Strong** (levels.fyi evidence in `tiers.json`) › **Likely** (tier judgement) › **Unverified** (goes to leads, not the shortlist).

### Score (0–100)
| Part | Points | How |
|---|---|---|
| Pay | 35 | by amount: the 20 LPA bar earns half, 50 LPA or more all; posted pay slightly above the same figure from salary data; salary data with no usable figure half; a tier judgement 0.45–0.7 (more when its note quotes a figure); unverified 0. "Strong" needs real salary figures in the note, not just a mention of levels.fyi |
| Level fit | 30 | 1 year asked scores best, then 2, then 0; 3 years is a stretch and more scores nothing; title signals when years aren't stated |
| Company quality | 15 | from the bank, 0–15 |
| Stack match | 10 | weighted keywords; reduced if the JD centres on a language you don't list |
| Freshness and link | 10 | newer is better, and a posting open for more than 180 days earns nothing for freshness; the company's own careers link beats LinkedIn |

Pay and years asked are prerequisites, while a stack can be learned, so stack weighs less than company quality and pay is scored by how much it is. A *sweet spot* role asks at most 1 year, has no level-3/4 title, and has pay backed by salary data. Change the weights in `profile.json` → `score_weights`.

### The company bank
`tiers.json` (~600) and `companies.json` (~90) form the bank. Companies are **never dropped for not hiring right now**. Each run writes `company-bank-<date>.csv` and appends to `bank-history.json`, so a quiet company that starts hiring shows up as "hiring now (new since last run)".

**Pay evidence** comes from levels.fyi India pages: `https://www.levels.fyi/companies/<slug>/salaries/software-engineer/locations/india.md`. levels.fyi blocks scripts, so look these up yourself or have an agent do it with a web-fetch tool. Record the result in `tiers.json` (`pay: likely|below`, `pay_note: "Levels.fyi India SE1 median TC 22.1 LPA"`) and run `python3 crawl.py --rescore`, which re-filters the cached crawl in seconds. These are **total comp** figures (base + stock + bonus), not fixed CTC.

## Dashboard
`dashboard.html` is one static file; just open it in Chrome, Safari or Firefox.

- **Tabs:**
  - Shortlist;
  - Leads (pay unverified);
  - Company bank.
- **Filters:**
  - search (it also searches your comments), city, pay confidence, status, **experience asked** (≤1 / ≤2 / ≤3 yrs / not stated), minimum score;
  - hide applied/skipped, sweet spot only, new only, show no-longer-listed, show 4+ yr asks (hidden by default), and **top 1 / 3 / 5 per company** to keep one employer's long list short;
  - filters, sort and tab are remembered in the browser; *Reset filters* clears them, and the bar always says how many rows are shown.
- **Per role:** the title links to the posting; a status (Not applied → Applied → Interviewing → Offer / Rejected / Skipped), a notes box, and an expandable details row with the pay evidence, the experience sentence, the score breakdown and how the listing is known to be open. Hover the pay or the score for the short version. Companies get a notes box.
- **One row per requisition:** postings with the same description, title and place are one row with its other links in the details; different jobs that share a title stay separate rows.
- **Phones:** one card per role.
- **Your marks live in the browser's localStorage, keyed by job link.** Rebuilding the page after a new crawl keeps them:
  - **Closed roles you marked** stay visible, tagged "no longer listed".
  - **Reposts** (same company, title and exact location under a new link) inherit your mark, labelled "carried over", when the old link is gone and only one open role matches; marking one of several same-titled roles never marks the others.
  - **Back up** with *Export marks* / *Import marks* (JSON); importing keeps the more recent mark per role. Clearing browser data or switching browsers otherwise loses them.

## Limits and etiquette
- **Read-only.** Public endpoints only; no logins, no applications, no personal data sent anywhere.
- **LinkedIn limits unsigned clients** (HTTP 429), which is why it runs separately and slowly:
  - All LinkedIn calls share one throttle (`seconds_between_requests`).
  - The run stops LinkedIn after four 429s in a row.
  - Light mode is the default because it's where nearly all LinkedIn value comes from. In a measured run, LinkedIn supplied 6 of the top 10 roles and 22 companies with no readable board, almost all of it from the India-wide role searches; the deep extras added a handful of roles for hours of crawling.
  - The company sweep searches a slice of the bank each run; postings from companies not searched this time are kept while they're inside the freshness window.
  - Job descriptions are cached (`output/linkedin-details.json`), so later runs are faster.

  Don't lower the throttle or run LinkedIn crawls back to back.
- **Not covered:**
  - Naukri (reCAPTCHA);
  - Instahyre, Hirist and Cutshort (login required);
  - some Darwinbox careers sites (Unacademy, BharatPe…), JioStar's Workday and Revolut (403 or a bot challenge to scripts);
  - TurboHire's own boards (Flipkart, Ola: robots.txt allows only Googlebot, and the list needs a token) and IBM BrassRing (UBS; needs a session);
  - sites behind bot protection (Wayfair, Citadel…) and job portals listing other employers' jobs (Apna, GoodSpace);
  - these companies are searched on LinkedIn on every run instead;
- **Expiry:** company-board roles count as open while the board lists them, at any age. LinkedIn roles not seen again are checked on LinkedIn: closed ones are dropped, open ones kept at any age, and unchecked ones are kept only while younger than `max_age_days`.
- **Snapshot age:** the shipped data is from the crawl date shown in the dashboard header. Job data belongs to the respective employers; check every role on the employer's site before applying.

## Files
| File | Purpose |
|---|---|
| `profile.json` | Your requirements and scoring weights |
| `companies.json` | Boards crawled directly (+ the two LinkedIn sources) |
| `tiers.json` | Company bank: type, quality, pay status and evidence (`alias_of` links an employer's second name to its main entry); services/staffing exclusion list |
| `reviewed.json` | Postings read by hand that no rule can judge: the years really asked, or why the role isn't development work, each with the sentence it rests on |
| `crawl.py` | The pipeline (`--sources fast\|linkedin\|all`, `--rescore`, `--only "A,B"`, `--max-age 30`) |
| `discover_ats.py` | Find a company's Greenhouse/Lever/Ashby/SmartRecruiters/Workday board |
| `find_careers.py` | Find each company's careers site (Clearbit domains, `--linkedin-companies`) and the job platform behind it; `--more` and `--lists` second and third passes ([CAREERS_DISCOVERY.md](CAREERS_DISCOVERY.md)) |
| `coverage.py` | Per-company coverage status: source with/without fitting roles, nothing to read, blocked, dead/retryable, pending (`output/coverage-<date>.csv`) |
| `portals/` | Readers for companies' own careers portals (one module per site + a configurable job-links reader) |
| `report.py` | Markdown shortlist table (max 3 per company) |
| `build_dashboard.py`, `dashboard_template.html` | Build the dashboard |
| `refresh.sh` | Fast crawl + dashboard now, then LinkedIn in the background |
| `import_lists.py` | Grow the company bank from public company lists |
| `DESIGN.md` | Design decisions, what was rejected and why, improvement backlog |
| `tests/` | Fixture tests (`python3 tests/<file>.py .`, and `node tests/test_dashboard.js .` for the dashboard's marks); they never touch real data |
| `.claude/skills/job-search/SKILL.md` | Agent instructions |
