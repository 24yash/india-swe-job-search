"""Experience focus: campus hiring excluded, experience bands, sweet spot, level scores.

Usage: python3 tests/test_experience.py <path to the job-search folder>
"""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import crawl  # noqa: E402

failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(name)


campus_titles = ["Software Engineer, New Grad", "Graduate Software Engineer", "Software Engineer - Early Career 2026",
                 "Campus Hire - SDE 1", "SDE 1 (Freshers)", "University Grad Software Engineer"]
junior_titles = ["Software Engineer I", "Associate Software Engineer", "SDE-1 Backend", "Software Engineer II", "Junior Backend Developer"]
check("campus / new-grad / fresher titles are excluded", not [t for t in campus_titles if crawl.title_ok(t)],
      [t for t in campus_titles if crawl.title_ok(t)])
check("junior (non-campus) titles are kept", all(crawl.title_ok(t) for t in junior_titles),
      [t for t in junior_titles if not crawl.title_ok(t)])

company = {"name": "Acme", "type": "Product", "quality": 12, "pay": "likely", "pay_note": "Levels.fyi India SE1 25 LPA"}
now = datetime.now(timezone.utc)
job = lambda title, text: crawl.Job("Acme", title, "Bengaluru, India", "u", now, text)  # noqa: E731
row, why = crawl.evaluate(job("Software Engineer I", "This is a campus hiring drive for the 2026 batch."), company, 30)
check("campus hiring in the description is excluded", row is None and "contract" in why, why)
row, _ = crawl.evaluate(job("Software Engineer (C++)", "Growing the team through the regular hiring process and occasional campus recruitments. 2+ years of C++ experience"), company, 30)
check("a duty like 'campus recruitments' doesn't make the role campus hiring", row is not None)
for text in ["B.Tech graduating in 2027 in Computer Science", "Open to the class of 2026", "2026 pass-outs only",
             "Expected graduation: June 2026", "B.Tech 2026 / M.Tech 2026"]:
    r, _ = crawl.evaluate(job("Software Engineer I", text + ". 0-1 years of experience"), company, 30)
    check(f"campus wording excluded: {text!r}", r is None)
r, _ = crawl.evaluate(job("Software Engineer I", "B.Tech in Computer Science (graduated 2025), 1+ years of experience"), company, 30)
check("a 2025 graduate with 1 year of experience is not treated as campus hiring", r is not None)
row, _ = crawl.evaluate(job("Software Engineer I", "1-2 years of experience with Java and Spring"), company, 30)
check("1-year role: band 0-1 yrs and sweet spot", row and row["exp_band"] == "0–1 yrs" and row["sweet_spot"] == "yes", row and (row["exp_band"], row["sweet_spot"]))
row, _ = crawl.evaluate(job("Software Engineer II", "2+ years of software engineering experience"), company, 30)
check("2-year role: band 2 yrs, kept, but not the sweet spot (a 1-year ask is the best fit)",
      row and row["exp_band"] == "2 yrs" and row["sweet_spot"] == "")
row, _ = crawl.evaluate(job("Software Engineer II", "3+ years of software engineering experience"), company, 30)
check("3-year role: kept, band 3 yrs, not sweet spot", row and row["exp_band"] == "3 yrs" and row["sweet_spot"] == "")
row, why = crawl.evaluate(job("Software Engineer II", "4+ years of software engineering experience"), company, 30)
check("4-year role: rejected", row is None and "4+" in why, why)
row, _ = crawl.evaluate(job("Software Engineer I", "1+ years of experience"), company | {"pay_note": "tier judgement"}, 30)
check("sweet spot needs salary evidence, not a tier judgement", row and row["pay_conf"] == "Likely" and row["sweet_spot"] == "")
for text, want in [("Years of Experience: Minimum 6-8 years", 6), ("Experience: 2+ yrs", 2), ("Experience required - 3 to 5 years", 3),
                   ("Founded 25 years ago", None), ("Experience: Java, Spring", None),
                   # a bullet after "experience" is not a label: the next bullet's 2 years belong to no requirement here
                   ("- 3+ years of non-internship professional software development experience\n- 2+ years in a fast-moving team", 3)]:
    check(f"labelled experience parsed: {text!r} -> {want}", crawl.min_experience(text)[0] == want, crawl.min_experience(text))
check("'Mgr' titles are senior; Web3 and level-2 titles are not",
      not crawl.title_ok("Mgr, Software Engineering") and crawl.title_ok("Web3 Backend Engineer") and crawl.title_ok("SDE 2 - Data Platform"))
# Level-3 numerals only sometimes mean senior (Google 'Software Engineer III' is L4 and asks 1-2 yrs): the stated years decide.
row, why = crawl.evaluate(job("Software Engineer III, Full Stack", "Bachelor's degree. 1 year of experience with software development."), company, 30)
check("level III with 1-2 yrs stated: kept", row is not None, why)
row, why = crawl.evaluate(job("Software Engineer Apps 3", "Build services."), company, 30)
check("level 3 with no years stated: dropped", row is None and "title level" in why, why)
row, why = crawl.evaluate(job("Software Engineer III", "5+ years of experience"), company, 30)
check("level III asking 5+ yrs: dropped by years", row is None and "5+" in why, why)
check("level score favours 1-2 years over 3", crawl.level_score("x", 1) > crawl.level_score("x", 3) and crawl.level_score("x", 2) > crawl.level_score("x", 3))

# Score weights: pay and level first, stack never above company quality (a stack can be learned).
W = crawl.WEIGHTS
check("score weights sum to 100, pay is the largest part, stack weighs no more than company quality",
      sum(W.values()) == 100 and W["pay"] == max(W.values()) and W["stack"] <= W["company"], W)
best = crawl.score_parts(stack=35, level=20, pay_frac=1.0, quality=15, fresh=10)
check("a perfect role scores 100, each part capped at its weight", round(sum(best.values())) == 100 and all(best[k] == W[k] for k in W), best)
pay_first = sum(crawl.score_parts(stack=5, level=20, pay_frac=0.8, quality=12, fresh=8).values())   # evidenced pay, little stack overlap
stack_first = sum(crawl.score_parts(stack=35, level=20, pay_frac=0.5, quality=12, fresh=8).values())  # full stack match, pay only a guess
check("evidenced pay with a weak stack match outranks a full stack match with pay only judged likely", pay_first > stack_first,
      (pay_first, stack_first))

# Years a Bachelor's holder must have (29 Nov 2026: roles ranked high on a smaller figure the JD doesn't require
# (Cisco, Amazon, Google, Microsoft); a degree path must not be read as the no-degree path (Walmart, Visa); the
# review's misreads: 'be' read as a B.E., preferred/benefit text inside the section, lowercase ', or' paths,
# 'Scrum Master' / 'MS SQL' as degrees, a bare 'OR' line, '2 - 3 years', 'or 1 year with an advanced degree')
for text, want in [
("Minimum Qualifications... Option 1: Bachelor's degree in computer science and 2 years’ experience in software engineering. Option 2: 4 years’ experience in software engineering or related area. Preferred Qualifications... Master’s degree", 2),
("Minimum Qualifications Bachelors 4+ years related experience or Masters 2+ years of related experience. Proficiency in Go", 4),
("BASIC QUALIFICATIONS - 3+ years of non-internship professional software development experience - 2+ years of non-internship design or architecture experience PREFERRED QUALIFICATIONS - 1+ years of experience with AWS", 3),
("Minimum qualifications: Bachelor's degree. 5 years of experience programming in C++. 3 years of experience testing software products, and 1 year of experience with software design. Preferred qualifications: 4 years of experience with databases", 5),
("We want someone with 2+ years of Java experience; 5+ years of experience in fintech is a plus", 2),
("BASIC QUALIFICATIONS Master or PhD in CS and 2 years of Software Engineering work experience, or 4 years Software Engineering work experience. PREFERRED", 4),
("Basic Qualifications: Bachelor's degree in a technical discipline and 1+ years of software experience, OR 3+ years of relevant work experience. Preferred Qualifications", 1),
("Basic Qualifications: Bachelor's degree in a technical discipline, OR 3+ years of relevant work experience. Preferred Qualifications: 1+ years of experience with React", 1),
("Education and experience: Bachelors/Masters in Computer Science or a related field with 2-4 years of experience in backend development", 2),
("B.S., M.S., or PhD. in Computer Science or equivalent 3+ years of industry experience working with backend systems", 3),
("Basic Qualifications: Master’s degree OR Bachelor’s degree and 0 to 3 years of Computer Science experience OR Diploma and 4 to 7 years of experience in software. Preferred Qualifications", 0),
("Minimum Qualifications: Bachelor's degree in CS and 2+ years of Software Engineering experience. OR Master's degree and 1+ year of Software Engineering experience. OR PhD in CS", 2),
("Required Qualifications: Bachelor's Degree in CS AND 4+ years technical engineering experience with coding. OR equivalent experience. 1+ years of experience in systems analysis", 4),
("B.Tech or equivalent with 4+ years of experience, or M.Tech. with 2+ years of experience in system software", 4),
("Minimum qualifications: 2+ years of software development experience. Good to have: 5+ years of experience in distributed systems", 2),
("Minimum qualifications: 2+ years of software development experience. Nice to haves: 5+ years of software engineering experience", 2),
("Minimum qualifications: 2+ years of software development experience. Desirable: 5+ years of software engineering experience", 2),
("Basic Qualifications: 2+ years of software development experience; 5+ years of software development experience preferred.", 2),
("Minimum Qualification: B.Tech/B.E in CS\nExperience: 2-4 years of backend development experience\nWhy join us: our founders have 12 years of software industry experience", 2),
("Minimum Qualifications: 2+ years of software development experience. What we offer: mentoring by engineers with 10+ years of software experience", 2),
("Basic Qualifications: Bachelor's degree in Computer Science and 2 years of software engineering experience, or 4 years of software engineering experience in lieu of a degree.", 2),
("Minimum Qualifications: Option 1: Bachelor's degree and 4 years of software engineering experience. Option 2: 3 years of software engineering experience.", 3),
("Required Qualifications: 2+ years of software development experience with MS SQL OR 5+ years of experience in IT software support.", 2),
("Required Qualifications: Bachelor's degree in Computer Science OR equivalent experience. 5+ years of professional software engineering experience. 1+ year of experience with Kubernetes", 5),
("Required Qualifications: Proficiency in Java OR Python. 4+ years of experience building distributed software systems", 4),
("REQUIRED QUALIFICATIONS: BACHELOR'S DEGREE IN CS OR EQUIVALENT EXPERIENCE. 4+ YEARS OF SOFTWARE DEVELOPMENT EXPERIENCE", 4),
("Applicants must meet the minimum qualifications below to be considered. 1+ years of software development experience is great.\nMinimum Qualifications:\n- 4+ years of software engineering experience", 4),
("Required Qualifications:\nBachelor's Degree in Computer Science or related technical field AND 4+ years technical engineering experience with coding in languages including C, C#, Java, JavaScript, or Python. OR equivalent experience.\n1+ years of experience in systems analysis, debugging, performance engineering.\nWe are an equal opportunity employer; candidates must be able to work with teams of 10+ years experience", 4),
("Minimum Qualifications:\n• Bachelor's degree in Engineering, Information Systems, Computer Science, or related field and 3+ years of Systems Engineering or related work experience.\nOR\nMaster's degree in Engineering, Computer Science, or related field and 2+ years of Systems Engineering or related work experience.\nOR\nPhD in Engineering, Computer Science, or related field and 1+ year of Systems Engineering or related work experience.\nApplicants: Qualcomm is an equal opportunity employer. To be able to apply", 3),
("Basic Qualifications and Experience:\nBachelor’s degree with 2 - 3 years of experience in Computer Science, IT or related field OR\nDiploma with 3 - 4 years of experience in Computer Science, IT or related field\nMust-Have Skills:\n2+ years of hands on experience developing applications", 2),
("Minimum qualifications: Bachelor's degree or equivalent practical experience. 2 years of experience with software development in one or more programming languages, or 1 year of experience with an advanced degree.", 2),
("Educational qualification & Experience Level: Bachelor’s degree with 8+ years of relevant experience or Master’s degree with 6+ years of relevant experience or PhD and 3+ years of related experience", 8),
("Required Qualifications: Scrum Master certification. 2+ years of software development experience. Latency under 10 ms", 2),
]:
    check(f"years a Bachelor's holder needs: {text[:70]!r}… -> {want}", crawl.min_experience(text)[0] == want, crawl.min_experience(text))

# --- 29 Nov 2026 review: ranking by typical years, level fit, pay by amount, rupee figures that are not pay
typ = crawl.typical_experience
for text, want in [
    # no required-qualifications section: the figure about experience overall wins over a tool/duty figure
    ("Lead design reviews. 1+ year of experience using AI tooling across the lifecycle. 7+ years of professional software development experience.", 7),
    ("1+ years of solving low-level design problems in mobile apps. B.Tech with 2-4 years of professional experience as an Android developer", 2),
    ("Having 3+ years of software development experience, including at least 2 years in AWS cloud-native application development", 3),
    ("3+ years of Java development. 1+ years of service oriented architecture development", 3),
    ("4+ years of production experience with React JS and Next. 1+ year with GraphQL experience", 4),  # no overall figure: the first one
    ("1-2 years of software development experience. Good understanding of data structures", 1),
    ("Experience: 4-6 years\nAbout us: we have 3 years of experience building payments", 4),
    ("Build services.", None),
    # a required-qualifications section was read: same answer as the gate
    ("BASIC QUALIFICATIONS - 3+ years of non-internship professional software development experience - 2+ years of non-internship "
     "design or architecture experience PREFERRED QUALIFICATIONS - 1+ years of experience with AWS", 3),
]:
    check(f"typical years: {text[:60]!r}… -> {want}", typ(text)[0] == want, typ(text))
gate_text = "Lead design reviews. 1+ year of experience using AI tooling. 7+ years of professional software development experience."
row, why = crawl.evaluate(job("Software Developer 4", gate_text), company, 30)
check("typical years never drop a role the lenient gate keeps; they rank and label it", row is not None and row["exp_asked"] == "7+ yrs"
      and row["sweet_spot"] == "" and crawl.min_experience(gate_text)[0] == 1, (row and row["exp_asked"], why))
row, _ = crawl.evaluate(job("Full Stack Dev (Angular + C#) 3-6 Y", "at least 2 years of experience in AWS"), company, 30)
check("'3-6 Y' in the title is read as 3 years", row and row["exp_asked"] == "3+ yrs", row and row["exp_asked"])
L = crawl.level_score
check("level fit: 1 year asked is best, then 2, then 0, then 3 well behind; above 3 scores nothing",
      L("x", 1) == 20 > L("x", 2) > L("x", 0) > L("x", 3) > L("x", 5) == 0 and L("x", 2) - L("x", 3) > 5, [L("x", y) for y in (0, 1, 2, 3, 5)])
check("stated years decide the level score even under a level-3 title (Google 'Software Engineer III' asking 2 years)",
      L("Software Engineer III", 2) == L("x", 2) and L("Software Developer 4", 5) == 0)
check("a level-3/4 title with no years stated is scored as a stretch", L("Software Developer 4", None) == L("x", 3) and L("SDE 1", None) > L("x", None))
check("a title that also names level 2 is not a stretch title; nor is a stray trailing 4",
      not crawl.stretch_title("Java Springboot Backend SDE 2 / SDE 3") and not crawl.stretch_title("Software Engineer - Pod 4")
      and crawl.stretch_title("SDE-3 Backend") and crawl.stretch_title("Software Developer 4") and not crawl.stretch_title("Web3 Engineer"))
check("an 'Experience:' label beats a smaller figure in the body",
      typ("Experience: 5-8 years\nYou have 1-5 years of dedicated experience in application security")[0] == 5)
row, why = crawl.evaluate(job("Software Engineer 2 - Y Combinator startup", "1+ years of experience in Java"), company, 30)
check("a lone number before 'Y' in a title is not years ('Y Combinator')", row is not None and row["exp_asked"] == "1+ yrs", (row and row["exp_asked"], why))
row, _ = crawl.evaluate(job("Software Engineer III", "1 year of experience with software development."), company, 30)
check("a level-III title asking 1 year is kept but is not a sweet spot", row and row["sweet_spot"] == "", row and row["sweet_spot"])

P = crawl.posted_pay
for text in ["Wellbeing that works: INR 10 Lakh medical insurance fully covered by the company",
             "Group Mediclaim insurance coverage of INR 500,000 for employee + spouse",
             "has empowered 5 lakhs+ businesses, including India's leading enterprises",
             "Professional Development: We fund up to INR 1L annually, for your personal growth. What is your expected CTC (in LPA)?"]:
    check(f"a rupee figure that is not pay is ignored in a description: {text[:45]!r}", P(text, free_text=True) == (None, None), P(text, free_text=True))
    r, why = crawl.evaluate(job("Software Engineer", text + ". 1+ years of experience in Java"), company, 30)
    check(f"…and the role is kept: {text[:30]!r}", r is not None and r["pay_conf"] == "Strong evidence", why)
# (a range written "5.5 - 6.5 LPA" reads as its top, as before: reading the low end would drop "15-25 LPA" roles)
for text, want in [("Salary Range  5.5 - 6.5 LPA", 6.5), ("CTC / Compensation : ₹3.4 LPA", 3.4), ("Pay is ₹10 lakh to ₹18 lakh a year", 18),
                   ("Salary Scale   INR 5,00,000 – 16,00,000 per year", 16), ("Full-time · ₹4–6 LPA · 1–2 years", 6), ("CTC: 28 LPA fixed", 28)]:
    check(f"pay stated in a description is still read: {text!r} -> {want}", P(text, free_text=True)[0] == want, P(text, free_text=True))
check("a pay field is read as before, with no context needed", P("INR 700000 - INR 1000000 per year") == (10, 7) and P("₹25L - ₹40L") == (40, 25))

N = crawl.note_pay_lpa
for note, want in [("Levels.fyi India L3 44.8, L4 71.8 LPA median TC", 44.8), ("Levels.fyi India L1 18.6, L2 32.3 LPA — benchmark", 32.3),
                   ("India L2 14.0 (below), L3 28.9 LPA; median 22.0 (levels.fyi, Nov 2026)", 28.9),
                   ("Levels.fyi India 601 median TC 27.5, 602 42.4 LPA (502 is 18.2, below bar)", 27.5),
                   ("Levels.fyi Grade 6 median TC 24.7 LPA", 24.7), ("Levels.fyi India IC-2 median TC 26.5 LPA", 26.5),
                   ("Levels.fyi India overall median TC 80.2 LPA (all levels)", 48.1), ("Levels.fyi India SE median TC 21.7 LPA", 20),
                   ("Levels.fyi India SE median TC 67.0 LPA; Grade 2 (entry) 21.9, Grade 3 32.0 LPA (Nov 2026)", 21.9),
                   ("Global bands", None), ("tier judgement", None)]:
    check(f"entry pay from a pay note: {note[:50]!r} -> {want}", N(note) == want, N(note))
F = crawl.pay_fraction
check("pay points grow with the amount; the bar earns half, 50 LPA all; posted beats the same figure from salary data",
      F("Strong evidence", 20) == 0.5 and F("Strong evidence", 50) == 1 and F("Strong evidence", 44.8) > F("Strong evidence", 26.5)
      and F("Posted", 25) > F("Strong evidence", 25) and F("Likely", None) < F("Strong evidence", 20) and F("Unverified", None) == 0)
g, o = ({"name": "G", "type": "MNC", "quality": 12, "pay": "likely", "pay_note": n} for n in
        ("Levels.fyi India L3 44.8, L4 71.8 LPA median TC", "Levels.fyi India IC-2 median TC 22.0 LPA"))
jd = "1-2 years of software development experience with Java"
a, b = crawl.evaluate(job("Software Engineer", jd), g, 30)[0], crawl.evaluate(job("Software Engineer", jd), o, 30)[0]
check("same role, same evidence class: the company that pays more ranks higher and shows its estimate",
      a["score"] > b["score"] and a["pay_lpa"] == 44.8 and b["pay_lpa"] == 22.0, (a["score"], b["score"], a["pay_lpa"], b["pay_lpa"]))

# --- 29 Nov 2026, independent review of the PR: pay parts and units, first overall figure, notes without salary data
PP = crawl.posted_pay
for text, free, want in [
    ("₹1.5 Lakh per month", False, (18.0, None)), ("₹10 Lakh per month", False, (120.0, None)), ("₹3 Lakh Crore", False, (None, None)),
    ("₹1,50,000 - ₹2,50,000 per month", False, (30.0, 18.0)), ("CTC: INR 2,00,000 per month", True, (24.0, None)),
    ("CTC 25 LPA (22 fixed + 3 variable)", True, (25.0, None)), ("CTC 25 LPA (22 LPA fixed + 3 LPA variable)", True, (22.0, None)),
    ("Salary 30 LPA plus 5 lakh joining bonus and ₹10L ESOPs", True, (30.0, None)),
    ("Salary: 28 LPA. We also give 5 lakh family health insurance", True, (28.0, None)),
    ("CTC ₹ 28 LPA + joining bonus", True, (28.0, None)),
    ("Referral bonus\nGreat Place to Work\n\n₹22,00,000 - ₹29,00,000 a year", True, (29, 22)),
    ("18-24 LPA", False, (24.0, 18.0)), ("₹ 18-24 LPA", False, (24.0, 18.0)), ("₹25L - ₹40L", False, (40.0, 25.0)),
    ("INR 12,00,000.", False, (12.0, None)), ("inr 25 lakh", False, (25.0, None)), ("has empowered 5 lakhs+ businesses", True, (None, None)),
]:
    check(f"posted pay: {text!r} -> {want}", PP(text, free_text=free) == want, PP(text, free_text=free))
jd1 = "1-2 years of software development experience with Java. "
for amount in ("₹15L – ₹30L • Offers Bonus", "₹15–30L", "INR 15,00,000–30,00,000",
               "15 lakh to 30 lakh", "₹1.5M — ₹3M", "₹125K–₹250K per month"):
    role = job("Software Engineer I", jd1)
    role.pay_posted = amount
    r, why = crawl.evaluate(role, company, 30)
    check(f"overlap preserved for {amount}", r and r["pay_conf"] == "Overlap" and r["pay_lpa"] == 15
          and not r["sweet_spot"] and r["pay"].startswith("15–30"), (PP(amount), why))
for amount, expected in [("₹20L – ₹30L", "Posted"), ("₹12L – ₹19L", None), ("₹15L–₹20L", "Overlap")]:
    r, why = crawl.evaluate(job("Software Engineer", jd1 + "Salary " + amount), company, 30)
    check(f"range boundary for {amount}", (r and r["pay_conf"]) == expected, why)
for amount in ("Salary ₹15L – ₹30L joining bonus", "Health insurance ₹15L – ₹30L per year"):
    check("a benefit range is ignored", PP(amount, free_text=True) == (None, None), PP(amount, free_text=True))
row, why = crawl.evaluate(job("Software Engineer", jd1 + "Salary: 18-24 LPA"), company, 30)
check("a posted range that reaches the bar is kept, shown as a range and scored on its low end",
      row is not None and row["pay_conf"] == "Overlap" and not row["sweet_spot"] and row["pay"].startswith("18–24") and row["pay_lpa"] == 18.0, (row and (row["pay"], row["pay_lpa"]), why))
row, why = crawl.evaluate(job("Software Engineer", jd1 + "Salary: 12-16 LPA"), company, 30)
check("a posted range wholly below the bar is still dropped", row is None and "below bar" in why, why)
row, why = crawl.evaluate(job("Software Engineer", jd1 + "CTC 25 LPA (22 fixed + 3 variable)"), company, 30)
check("the variable part of a package is not the package", row is not None and row["pay_lpa"] == 25.0, (row and row["pay_lpa"], why))

for text, want in [
    ("- 3+ years of non-internship professional software development experience\n- 1+ years of professional experience in design", 3),
    ("1+ years of solving low-level design problems. B.Tech with 2-4 years of professional experience as an Android developer", 2),
    ("2+ years of relevant experience. 5+ years of professional experience is a plus", 2),
]:
    check(f"typical years take the first overall figure: {text[:50]!r}… -> {want}", typ(text)[0] == want, typ(text))
check("typical years are never below the gate's figure, on any text",
      all(typ(t)[0] is None or typ(t)[0] >= crawl.min_experience(t)[0] for t in
          ("Experience: 1-2 years. Minimum Qualifications: Bachelor's degree and 4+ years of experience.", "", "Build things.",
           "Bachelor's OR equivalent experience. 5+ years of software development experience. 1+ year of Go")))

check("an all-level 'median' after level figures is not a level figure",
      N("Levels.fyi India MTS3 TC 50.6 LPA, MTS4 80.1 LPA, median ~48.8 LPA (no entry-level row)") == 50.6
      and N("India L2 14.0 (below), L3 28.9 LPA; median 22.0 LPA (levels.fyi)") == 28.9)
strong = {"name": "S", "type": "Startup", "quality": 10, "pay": "likely"}
for note, conf in [("LeetCode SDE-2 Bangalore offer TC 53 LPA (1 report, Nov 2023); no Levels.fyi India data", "Likely"),
                   ("Weekday (thin, 6 salaries): SDE-2 median 21.3 LPA. No levels.fyi data (checked 10 Nov 2026)", "Likely"),
                   ("India SE median TC 40.9 LPA, no level split (levels.fyi, Nov 2026)", "Strong evidence"),
                   ("Levels.fyi India L3 44.8, L4 71.8 LPA median TC", "Strong evidence")]:
    r, _ = crawl.evaluate(job("Software Engineer", jd1), strong | {"pay_note": note}, 30)
    check(f"salary data means levels.fyi figures, not a note saying there are none: {note[:45]!r} -> {conf}", r and r["pay_conf"] == conf, r and r["pay_conf"])

check("a tier judgement that quotes a figure scores above one that doesn't, and below the same figure from salary data",
      F("Likely", None) == 0.45 < F("Likely", 53) <= 0.7 < F("Strong evidence", 53) and F("Likely", 20) == 0.45)

# --- 30 Nov 2026 audits of 197 shortlist rows and 3,417 rejected rows: (JD text, gate years, years the role is pitched at)
for text, gate, pitched in [
    # ways of writing a figure the reader used to miss, so senior roles ranked as "years not stated"
    ("At least three years of experience in a quantitative, engineering, or data-driven financial-services environment", 3, 3),
    ("Five or more years of experience designing, developing, and managing feature-rich UI applications", 5, 5),
    ("Experience :\nTwo years of software development experience.", 2, 2),
    ("4 or more years’ experience with Python, C++, or KDB+/q", 4, 4),
    ("WHAT YOU BRING 8+ years strong expertise in using C++, Java, Go", 8, 8),
    ("3+ years of big data technologies such as AWS, Hadoop, Spark, Pig, Hive, Lucene/SOLR or Storm/Samza experience", 3, 3),
    ("4 ~10 years of product development", 4, 4),
    ("Minimum Qualifications\nMaster's Level Degree and 0 years of related work experience\nBachelor's Level Degree and related work experience of 2 years", 2, 2),
    # a ceiling, or a span that starts in months, asks for no minimum
    ("Minimum Qualifications\n\nBachelor's degree in computer science.\nUp to 4 years of experience in UI development.\nStrong skills in HTML.", 0, 0),
    ("Approximately 6 months to 2 years of software development or related engineering experience", 0, 0),
    # a preference is not a minimum (gate: not stated), but it is what the role is pitched at
    ("Qualifications:\nJava microservices architecture SME. Full stack exposure preferred\n5-7 years of experience preferred\nExpert in using AI", None, 5),
    ("Shell scripting.\n\nPREFERRED EXPERIENCE\n8+ years of software development experience.\n", None, 8),
    ("Recommended: 4-6 years' experience", None, 4),
    ("Nice to have:\n- 5+ years of Go experience\n\nRequirements:\n- 2+ years of software development experience", 2, 2),
    ("5+ years preferred, 2+ years of experience required", 2, 2),
    ("Requirements\n3+ years of Java experience. Kubernetes experience is a plus.", 3, 3),
    # a requirements list with no heading: the gate stays lenient, the pitch is the overall figure (Amazon)
    ("- 3+ years of full software development life cycle, including coding standards, code reviews, source control management, build processes, testing, and operations experience\n"
     "- 2+ years of non-internship design or architecture (design patterns, reliability and scaling) of new and existing systems experience\n- 2+ years of full stack development experience", 2, 3),
    # the role's own ask above a company-wide minimum-qualifications block (Walmart)
    ("What you'll bring:\n5 - 7 years of experience across software engineering, IT service management.\n\nMinimum Qualifications...\nOutlined below are the required minimum qualifications "
     "for this position.\nOption 1: Bachelor's degree in computer science and 2 years' experience in software engineering or related area. Option 2: 4 years' experience in software engineering.", 2, 5),
    ("What you'll bring:\n5.5+ years of object-oriented programming experience in Java or Python.\n\nMinimum Qualifications:\nOption 1: Bachelor's degree in computer science and 2 years' "
     "experience in software engineering or related area. Option 2: 4 years' experience in software engineering or related area.", 2, 5),
    # unchanged: a preferred figure after the section never raises the pitch
    ("Minimum qualifications:\nBachelor's degree or equivalent practical experience.\n1 year of experience with software development in one or more programming languages.\n\n"
     "Preferred qualifications:\nMaster's degree. 2 years of experience with data structures or algorithms.", 1, 1),
]:
    got = (crawl.min_experience(text)[0], typ(text)[0])
    check(f"audit: gate {gate}, pitched at {pitched}: {text[:60]!r}…", got == (gate, pitched), got)
check("years_text is idempotent and leaves ordinary figures alone",
      crawl.years_text(crawl.years_text("Two (2) years or 3+ years, up to 4 years")) == crawl.years_text("Two (2) years or 3+ years, up to 4 years")
      and crawl.years_text("2+ years of experience in one team") == "2+ years of experience in one team")
level3 = lambda title, text: crawl.evaluate(job(title, text), company, 30)  # noqa: E731
check("'Software Engineer II–III' with no years stated is also a level-II opening (Dexcom)", level3("Software Engineer II–III, DevX & Platform", "Build developer platforms in Java.")[0] is not None)
check("a plain level-III title with no years stated is still dropped", level3("Software Engineer III", "Build developer platforms in Java.")[1].startswith("title level"))
check("a level-III title whose JD states years in words is read (Experity)", (level3("Software Engineer III, EMR Platform", "Experience : Two years of software development experience. Java services.")[0] or {}).get("exp_asked") == "2+ yrs")
row, _ = crawl.evaluate(job("Java Developer", "Java microservices. 5-7 years of experience preferred."), company, 30)
check("a preferred-only figure keeps the role and shows what it is pitched at", row is not None and row["exp_asked"] == "5+ yrs" and "level 0/" in row["breakdown"], row and (row["exp_asked"], row["breakdown"]))

check("level fit: 'Associate' as a bank rank is not a junior title; 'Associate Software Engineer' is",
      (crawl.level_score("The Core Engineering-L2-Bengaluru-Associate-Software Engineering", None), crawl.level_score("Associate Software Engineer", None),
       crawl.level_score("Associate SDE", None), crawl.level_score("Software Engineer I", None)) == (12, 17, 17, 17))
for text, want in [("Minimum expected industry experience is around 5-7 years.", 5), ("1-2 yrs of experinece is required.", 1)]:
    check(f"audit: years read: {text!r} -> {want}", crawl.min_experience(text)[0] == want, crawl.min_experience(text))
# --- freshness: an aggregator link earns no link points; a posting open for years earns nothing for freshness
from datetime import timedelta  # noqa: E402
old = crawl.NOW - timedelta(days=400)
check("freshness: own link +3, stale listing 0", (crawl.fresh_score(crawl.NOW), crawl.fresh_score(crawl.NOW, own_link=False), crawl.fresh_score(old), crawl.fresh_score(None, own_link=False)) == (10, 7, 3, 3))
li = crawl.Job("Acme", "Software Engineer I", "Bengaluru, India", "u", now, "1+ years of Java experience", meta={"source": "LinkedIn (aggregator)"})
row, _ = crawl.evaluate(li, company, 30)
check("a LinkedIn row's breakdown adds up to its score", row and abs(sum(int(x.split()[1].split("/")[0]) for x in row["breakdown"].split(", ")) - row["score"]) <= 2 and "fresh 7/" in row["breakdown"], row and (row["score"], row["breakdown"]))

print(f"\n{'ALL PASSED' if not failures else str(len(failures)) + ' FAILED: ' + ', '.join(failures)}")
sys.exit(1 if failures else 0)
