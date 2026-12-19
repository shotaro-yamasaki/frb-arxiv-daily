#!/usr/bin/env python3
"""Collect job openings, conferences and grants for the personal opportunities page.

Output: docs/data/opportunities.json (read by docs/jobs.html).

Sources
  Jobs (Taiwan):   TPS 徵才訊息 RSS, 大專教師人才網 (tjn.moe.edu.tw), department pages
  Jobs (global):   AcademicJobsOnline, AAS Job Register, INSPIRE jobs API
  Conferences:     HEASARC meeting list, AAS calendar, nbody6ppgpu conference-calendar, INSPIRE
  Grants:          NSTC 計畫徵求專區, NCHU / NTU research-office call lists, curated recurring list

Each item is scored against the research profile in opportunities_config.json.
If ANTHROPIC_API_KEY is set, Claude judges eligibility and fit and writes a Japanese summary
(cached, so only new items cost anything).

Standard library only, except PyYAML for the conference calendar (skipped if missing).
Set CONTACT (e.g. the repository variable ARXIV_CONTACT) to add a contact to the User-Agent.
"""
import datetime as dt
import html as htmlmod
import json
import os
import re
import sys
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "opportunities_config.json").read_text())
OUT = ROOT / "docs" / "data" / "opportunities.json"          # what the page loads (no full texts)
STATE = ROOT / "data" / "opportunities_state.json"           # full texts, LLM results: the cache
RECURRING = ROOT / "data" / "grants_recurring.json"
TODAY = dt.date.today()
NOW = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
_contact = os.environ.get("CONTACT", "").strip()
UA = "Mozilla/5.0 (personal job/conference digest" + (f"; contact {_contact}" if _contact else "") + ")"
LIMITS = CONFIG["limits"]
SOURCES = []  # status of each source for the page


# ---------------------------------------------------------------- helpers

def fetch(url, timeout=40, data=None, headers=None, tries=2):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                cs = r.headers.get_content_charset() or "utf-8"
            if raw[:2] == b"\x1f\x8b":  # some servers gzip even when not asked
                import gzip  # noqa: PLC0415
                raw = gzip.decompress(raw)
            try:
                return raw.decode(cs, errors="replace")
            except LookupError:
                return raw.decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 + 3 * i)
    raise last


def dump(name, text):
    """With DEBUG_DUMP=1, keep a raw copy of a fetched page for parser debugging."""
    if os.environ.get("DEBUG_DUMP"):
        d = ROOT / "debug"
        d.mkdir(exist_ok=True)
        (d / (re.sub(r"\W+", "_", name) + ".html")).write_text(text or "")


def to_text(fragment):
    s = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", fragment or "")
    s = re.sub(r"(?i)<br\s*/?>|</(p|li|tr|h\d|div|dt|dd|td|th)>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = htmlmod.unescape(s).replace("\xa0", " ")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def one_line(s, n=None):
    s = re.sub(r"\s+", " ", s or "").strip()
    return s[:n] if n else s


def absurl(base, href):
    return urllib.parse.urljoin(base, htmlmod.unescape(href))


def iso(d):
    return d.isoformat() if d else None


def parse_iso(s):
    try:
        return dt.date.fromisoformat(str(s)[:10]) if s else None
    except ValueError:
        return None


MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def _mk(y, m, d):
    try:
        if y < 200:  # 民國年
            y += 1911
        return dt.date(y, m, d)
    except (ValueError, TypeError):
        return None


def _mon(name):
    return MONTHS.get((name or "")[:3].lower())


DATE_RES = [
    (re.compile(r"(?<!\d)(20\d\d)\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{1,2})(?!\d)"),
     lambda m: _mk(int(m[1]), int(m[2]), int(m[3]))),
    (re.compile(r"(?<!\d)(20\d\d|1\d\d)\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"),
     lambda m: _mk(int(m[1]), int(m[2]), int(m[3]))),
    (re.compile(r"(?<!\d)(1[01]\d)\s*/\s*(\d{1,2})\s*/\s*(\d{1,2})(?!\d)"),
     lambda m: _mk(int(m[1]), int(m[2]), int(m[3]))),
    (re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d\d)"),
     lambda m: _mk(int(m[3]), _mon(m[1]), int(m[2])) if _mon(m[1]) else None),
    (re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(20\d\d)"),
     lambda m: _mk(int(m[3]), _mon(m[2]), int(m[1])) if _mon(m[2]) else None),
    (re.compile(r"\b(20\d\d),?\s+([A-Za-z]{3,9})\.?\s+(\d{1,2})\b"),
     lambda m: _mk(int(m[1]), _mon(m[2]), int(m[3])) if _mon(m[2]) else None),
]


def find_dates(text):
    """All dates in text, as (position, date)."""
    out = []
    for rx, fn in DATE_RES:
        for m in rx.finditer(text or ""):
            d = fn(m)
            if d and 2015 <= d.year <= 2035:
                out.append((m.start(), d))
    return sorted(out)


DEADLINE_KW = re.compile(
    r"(?i)(deadline|due|closing date|apply by|applications? (should|must) be (received|submitted)|"
    r"before|no later than|review (of applications )?(will )?begins?|截止|收件|申請期限|前寄達|為止|期限)")


def find_deadline(text):
    """Best guess at an application deadline in free text."""
    if not text:
        return None
    dates = find_dates(text)
    if not dates:
        return None
    best = None
    for m in DEADLINE_KW.finditer(text):
        for pos, d in dates:
            dist = abs(pos - m.start())
            if dist <= 90 and (best is None or dist < best[0]):
                best = (dist, d)
    return best[1] if best else None


def latest_date(text):
    ds = [d for _, d in find_dates(text)]
    return max(ds) if ds else None


# ---------------------------------------------------------------- scoring

def _compile(group):
    out = []
    for p in CONFIG["relevance"][group]["patterns"]:
        case_sensitive = bool(re.search(r"\\b[A-Z]", p))
        out.append(re.compile(p) if case_sensitive else re.compile(p, re.I))
    return out


GROUPS = {g: _compile(g) for g in ("core", "astro", "broad", "open")}


OFFTOPIC = re.compile(r"(?i)condensed matter|quantum (materials|science|information|computing|technolog)|\bAMO\b|"
                      r"atomic,? molecular|optic|photonic|semiconductor|biophys|soft matter|materials|nano|"
                      r"earth science|geophys|atmospher|ocean|climate|nuclear (structure|experiment)|accelerator|"
                      r"CMP|凝態|材料|光電|生物物理|奈米|半導體")


def score_text(text, title=None):
    """Score text against the profile. Words in the 'broad' group (astronomy, astrophysics) only set the
    tier when they appear in `title` (title + subject), since many department names contain them."""
    head = text if title is None else title
    matched, score, tier = [], 0, None
    for g in ("core", "astro", "broad", "open"):
        w = CONFIG["relevance"][g]["weight"]
        for rx in GROUPS[g]:
            m = rx.search(text)
            if m:
                matched.append(m.group(0))
                score += w
                if tier is None and (g != "broad" or rx.search(head)):
                    tier = "astro" if g == "broad" else g
    if tier in ("astro", "open", None) and OFFTOPIC.search(head) and not any(rx.search(head) for rx in GROUPS["astro"] + GROUPS["broad"]):
        tier = "offtopic"
    seen, uniq = set(), []
    for x in matched:
        if x.lower() not in seen:
            seen.add(x.lower())
            uniq.append(x)
    return min(score, 20), (tier or "none"), uniq[:8]


FIELD_RX = re.compile(r"(?i)astro|cosmo|physic|gravit|space science|radio|天文|物理|太空|宇宙")

RANK_RULES = [
    ("student", re.compile(r"(?i)ph\.?\s?d\.?\s*(student|position|candidate|studentship|scholarship|program)|graduate (student|research assistant)|(?<!post)(?<!post-)doctoral (student|candidate|position)|master'?s?\b|undergrad|intern(ship)?\b|summer (student|school)|碩士|博士生|博士班|大學部")),
    ("staff", re.compile(r"(?i)\bengineers?\b|technician|software|developer|administrat|manager|coordinator|operator|secretary|support staff|IT (staff|specialist)|研究助理|行政|技術員|工程師|助教")),
    ("research", re.compile(r"(?i)(assistant|associate|full)[^,;]{0,12}research fellow|研究員")),
    ("fellowship", re.compile(r"(?i)fellow(ship)?s?\b|prize|載物|學者計畫")),
    ("postdoc", re.compile(r"(?i)post-?doc|postdoctoral|博士後|research associate")),
    ("faculty", re.compile(r"(?i)assistant prof|associate prof|lecturer|tenure|faculty|open[- ]rank|all ranks|any rank|professor|reader|助理教授|副教授|專任教師|教師|師資")),
    ("research", re.compile(r"(?i)research scientist|staff scientist|scientist|astronomer|researcher|研究員")),
]
SENIOR_ONLY = re.compile(r"(?i)\b(full professor|chair(ed)? professor|head of|director|dean|division head)\b|講座教授|主任")
JUNIORISH = re.compile(r"(?i)assistant|associate|open[- ]rank|all ranks|any rank|junior|early[- ]career|lecturer|助理|副教授|以上")


def rank_of(title, body=""):
    if SENIOR_ONLY.search(title) and not JUNIORISH.search(title):
        return "senior"
    for text in (title, (body or "")[:600]):
        for name, rx in RANK_RULES:
            if rx.search(text or ""):
                if name == "faculty" and SENIOR_ONLY.search(title) and not JUNIORISH.search(title + " " + (body or "")[:600]):
                    return "senior"
                return name
    return "other"


# ---------------------------------------------------------------- LLM

def llm(prompt, max_tokens=500):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    model = os.environ.get("ANTHROPIC_MODEL") or "claude-haiku-5-5"
    body = json.dumps({"model": model, "max_tokens": max_tokens,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    try:
        text = fetch("https://api.anthropic.com/v1/messages", timeout=90, data=body, tries=2, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        text = json.loads(text)["content"][0]["text"]
        return json.loads(re.search(r"\{.*\}", text, re.S).group(0))
    except Exception as e:  # noqa: BLE001
        print(f"  LLM failed: {e}", file=sys.stderr)
        return None


def profile_text():
    p = CONFIG["profile"]
    extra = (f" PhD year: {p['phd_year']}." if p.get("phd_year")
             else " PhD year: unknown (assume a recent PhD, within about 5 years).")
    return p["summary"] + extra


def llm_job(j):
    prompt = (
        "You screen academic job ads for one researcher.\n"
        f"Researcher: {profile_text()}\n\n"
        f"Ad title: {j['title']}\nInstitution: {j['institution']} {j.get('dept', '')}\n"
        f"Location: {j.get('location', '')}\nListed deadline: {j.get('deadline') or 'unknown'}\n"
        f"Text (may be Chinese or English, truncated):\n{(j.get('desc') or '')[:3500]}\n\n"
        "Reply with JSON only:\n"
        '{"eligible": "yes|maybe|no", "why_ja": "<応募資格の判断理由を日本語で1文>", '
        '"fit": <0-5 integer, how well the research field matches>, '
        '"rank": "postdoc|fellowship|faculty|research|student|staff|senior|other", '
        '"summary_ja": "<職種・分野・任期や開始時期を日本語で1文、70字以内>", '
        '"deadline": "<YYYY-MM-DD or null>"}\n'
        "eligible=no only for clear mismatches: student or staff jobs, senior-only (full professor/chair) posts, "
        "fields outside physics/astronomy, or explicit nationality/degree-year limits the researcher fails."
    )
    return llm(prompt)


def llm_conf(c):
    prompt = (
        "You screen astronomy conferences for one researcher.\n"
        f"Researcher: {profile_text()}\n\n"
        f"Conference: {c['title']}\nDates: {c.get('start')} to {c.get('end')}\nLocation: {c.get('location', '')}\n"
        f"Text (truncated): {(c.get('desc') or '')[:2000]}\n\n"
        'Reply with JSON only: {"fit": <0-5 integer>, "summary_ja": "<テーマを日本語で1文、60字以内>", '
        '"open": "yes|maybe|no (can a postdoc register and submit an abstract, i.e. not invitation-only)"}'
    )
    return llm(prompt, 300)


def llm_grant(g):
    prompt = (
        "You screen research funding calls for one researcher.\n"
        f"Researcher: {profile_text()} Holds no permanent position; NSTC project PI eligibility is uncertain.\n\n"
        f"Call: {g['title']}\nFunder: {g.get('funder', '')}\nPeriod/deadline: {g.get('deadline') or ''}\n"
        f"Text (truncated): {(g.get('desc') or '')[:2500]}\n\n"
        'Reply with JSON only: {"eligible": "yes|maybe|no", "why_ja": "<資格の判断を日本語で1文>", '
        '"fit": <0-5 integer, relevance to astrophysics research or international collaboration/travel>, '
        '"summary_ja": "<何を支援する公募か日本語で1文、60字以内>", "deadline": "<YYYY-MM-DD or null>"}'
    )
    return llm(prompt, 400)


# ---------------------------------------------------------------- state

def load_state():
    for f in (STATE, OUT):
        if f.exists():
            try:
                return json.loads(f.read_text())
            except json.JSONDecodeError:
                pass
    return {"jobs": [], "conferences": [], "grants": []}


def run_source(name, fn, *args):
    t0 = time.time()
    try:
        items = fn(*args)
        SOURCES.append({"name": name, "ok": True, "n": len(items), "sec": round(time.time() - t0, 1)})
        print(f"[ok] {name}: {len(items)}")
        return items
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        SOURCES.append({"name": name, "ok": False, "n": 0, "error": f"{type(e).__name__}: {e}"[:300]})
        print(f"[FAIL] {name}: {e}")
        return []


# ================================================================ JOBS: Taiwan

TW_FIELD = re.compile(r"物理|天文|太空|宇宙|Physics|physics|Astro|astro")
TW_OFF = re.compile(r"物理治療|航空|航太|太空(系統)?工程|工程學系|工程研究所|材料|醫|護理|運動")
RECRUIT_RX = re.compile(r"(?i)徵|聘|招募|博士後|faculty|position|postdoc|fellow|hiring|recruit|opening")
CARRY = ("id", "source", "title", "institution", "dept", "location", "region", "url", "posted", "desc",
         "deadline", "_latest")


def jobs_tps(old):
    xml = fetch("https://www.ps-taiwan.org/tw/modules/news/backendt.php?topicid=3")
    items = []
    for it in re.findall(r"(?s)<item>(.*?)</item>", xml):
        def g(tag):
            m = re.search(rf"(?s)<{tag}>(.*?)</{tag}>", it)
            v = m.group(1) if m else ""
            return re.sub(r"(?s)<!\[CDATA\[(.*?)\]\]>", r"\1", v).strip()
        title, link, desc, pub = to_text(g("title")), htmlmod.unescape(g("link")), to_text(g("description")), g("pubDate")
        if not TW_FIELD.search(title + desc[:1500]):
            continue
        posted = None
        try:
            posted = dt.datetime.strptime(pub[5:16], "%d %b %Y").date()
        except ValueError:
            pass
        inst = re.split(r"誠徵|徵求|徵聘|招聘|招募|徵才", title)[0].strip() or "TPS"
        sid = re.search(r"storyid=(\d+)", link)
        items.append({"id": "tps-" + (sid.group(1) if sid else re.sub(r"\W+", "", link)[-30:]),
                      "source": "TPS 徵才訊息", "title": title, "institution": inst, "dept": "",
                      "location": "Taiwan", "region": "Taiwan", "url": link, "posted": iso(posted),
                      "desc": desc[:6000], "deadline": iso(find_deadline(desc)), "_latest": iso(latest_date(desc))})
    return items


def _tjn_rows(page):
    rows = []
    for row in re.findall(r"(?is)<tr[^>]*>(.*?)</tr>", page):
        m = re.search(r'href="[^"]*Opening/Detail\?num=(\d+)"', row) or re.search(r'name="num"[^>]*>\s*(\d+)\s*<', row)
        if m:
            cells = [one_line(to_text(c)) for c in re.findall(r"(?is)<td[^>]*>(.*?)</td>", row)]
            rows.append(("tjn-" + m.group(1), "Detail?num=" + m.group(1), one_line(to_text(row)), cells))
    return rows


def jobs_tjn(old):
    """大專教師人才網: the list is an ASP.NET form, so search by keyword with a cookie session."""
    import http.cookiejar  # noqa: PLC0415
    oldmap = {j["id"]: j for j in old}
    base = "https://tjn.moe.edu.tw/EduJin/Opening/"
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def get(url, data=None):
        req = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
        with opener.open(req, timeout=60) as r:
            raw = r.read()
        if raw[:2] == b"\x1f\x8b":
            import gzip  # noqa: PLC0415
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", errors="replace")

    first = get(base + "Index")
    tok = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', first)
    tok = tok.group(1) if tok else ""
    rows = {r[0]: r for r in _tjn_rows(first)}
    errors = []
    # 1) the whole list in one page through the search form
    for page_no in range(1, 25):
        try:
            body = urllib.parse.urlencode({"PageSize": "200", "Page": str(page_no), "SortDirection": "", "SortName": "",
                                           "PostDateStart": "", "PostDateEnd": "", "Academic_expertise": "",
                                           "lack_type_num": "", "__RequestVerificationToken": tok}).encode()
            page = get(base + "Search", body)
            if page_no == 1:
                dump("tjn_search", page)
            got = _tjn_rows(page)
            new = [r for r in got if r[0] not in rows]
            for r in got:
                rows[r[0]] = r
            if not got or (page_no > 1 and not new):
                break
        except Exception as e:  # noqa: BLE001
            errors.append(f"search: {e}")
            break
        time.sleep(1)
    # 2) keyword searches as a backstop
    for kw in ("物理", "天文", "Physics"):
        try:
            page = get(base + "KeyWordSearch", urllib.parse.urlencode(
                {"keyWord": kw, "__RequestVerificationToken": tok}).encode())
            dump("tjn_kw_" + kw, page)
            for r in _tjn_rows(page):
                rows[r[0]] = r
        except Exception as e:  # noqa: BLE001
            errors.append(f"kw {kw}: {e}")
        time.sleep(1)
    cand = [r for r in rows.values() if TW_FIELD.search(r[2])]
    print(f"  tjn: {len(rows)} rows, {len(cand)} physics/astro; errors: {errors[:2]}")
    out, budget = [], LIMITS["detail_fetch_per_source"]
    for jid, href, row, cells in cand:
        cells = cells + [""] * 6
        url = absurl(base, href)
        prev = oldmap.get(jid)
        if prev and prev.get("desc") and not prev.get("title", "").startswith("跳到"):
            out.append({k: prev[k] for k in CARRY if k in prev})
            continue
        if budget <= 0:
            continue
        budget -= 1
        try:
            d = to_text(get(url))
        except Exception:  # noqa: BLE001
            continue
        time.sleep(0.8)

        def field(label):
            m = re.search(label + r"\s*[:：]\s*([^\n]+)", d)
            return one_line(m.group(1)) if m else ""
        title = cells[1] or row[:120]
        unit = cells[0] or field("公告單位")
        body = d.split("公告內容", 1)[-1].split("相關連結", 1)[0][:6000]
        out.append({"id": jid, "source": "大專教師人才網", "title": title,
                    "institution": unit, "dept": field("徵才單位"),
                    "location": cells[2] or "Taiwan", "region": "Taiwan", "url": url,
                    "posted": iso(parse_iso(cells[3].replace("/", "-"))),
                    "deadline": iso(parse_iso(cells[4].replace("/", "-"))) or iso(find_deadline(body)),
                    "desc": body})
    if not rows and errors:
        raise RuntimeError("; ".join(errors[:3]))
    return out


def jobs_dept_pages(old):
    oldmap = {j["id"]: j for j in old}
    out = []
    for page in CONFIG["taiwan_dept_pages"]:
        try:
            html = fetch(page["url"])
            dump("dept_" + page["name"], html)
        except Exception as e:  # noqa: BLE001
            SOURCES.append({"name": page["name"], "ok": False, "n": 0, "error": f"{type(e).__name__}: {e}"[:200]})
            continue
        n, budget = 0, 30
        for href, inner in re.findall(r'(?is)<a[^>]+href="([^"#]+)"[^>]*>(.*?)</a>', html):
            title = one_line(to_text(inner))
            if len(title) < 4 or not RECRUIT_RX.search(title):
                continue
            if re.search(r"(?i)助教|\bTA\b|研究助理|工讀|招生|admission|學生|獎學金", title):
                continue
            url = absurl(page["url"], href)
            jid = "dept-" + re.sub(r"\W+", "", url)[-60:]
            if any(j["id"] == jid for j in out):
                continue
            prev = oldmap.get(jid)
            if prev:
                out.append({k: prev[k] for k in CARRY if k in prev})
                n += 1
                continue
            body = ""
            if budget > 0 and not url.lower().endswith(".pdf"):
                budget -= 1
                try:
                    body = to_text(fetch(url))[:6000]
                except Exception:  # noqa: BLE001
                    body = ""
                time.sleep(0.8)
            out.append({"id": jid, "source": page["name"], "title": title, "institution": page["name"].rsplit(" ", 1)[0],
                        "dept": "", "location": "Taiwan", "region": "Taiwan", "url": url, "posted": None,
                        "deadline": iso(find_deadline(body)), "desc": body, "_latest": iso(latest_date(title + " " + body))})
            n += 1
        SOURCES.append({"name": page["name"], "ok": True, "n": n})
    return out


# ================================================================ JOBS: global

AJO_PREFILTER = re.compile(r"(?i)astro|cosmo|physic|space|gravit|theoretical|radio|planet|kavli|observator|"
                           r"advanced study|NCTS|sinica|telescope|particle|relativ|天文|物理")


def region_of(loc):
    l = (loc or "").lower()
    if "taiwan" in l or "taipei" in l or "hsinchu" in l or "taichung" in l or "tainan" in l:
        return "Taiwan"
    asia = ["japan", "china", "korea", "hong kong", "singapore", "india", "thailand", "macau", "vietnam",
            "indonesia", "malaysia", "philippines", "tokyo", "kyoto", "beijing", "shanghai"]
    if any(a in l for a in asia):
        return "Asia"
    eu = ["germany", "france", "italy", "spain", "netherlands", "united kingdom", " uk", "switzerland", "sweden",
          "denmark", "finland", "norway", "poland", "czech", "austria", "belgium", "portugal", "ireland", "greece",
          "estonia", "hungary", "europe", "israel", "england", "scotland"]
    if any(a in l for a in eu):
        return "Europe"
    if any(a in l for a in ["australia", "new zealand", "australasia"]):
        return "Oceania"
    if any(a in l for a in ["usa", "united states", "canada", "mexico", "north america"]) or re.search(r",\s*[A-Z]{2}\b", loc or ""):
        return "North America"
    return "Other"


def jobs_ajo(old):
    oldmap = {j["id"]: j for j in old}
    base = "https://academicjobsonline.org/ajo/jobs"
    html = fetch(base, timeout=60)
    dump("ajo_jobs", html)
    pages = [html]
    m = re.search(r'(?is)<a[^>]+href="([^"]*joblst[^"]*)"[^>]*>\s*all', html)
    if m:
        try:
            pages = [fetch(absurl(base, m.group(1)), timeout=120)]
            dump("ajo_all", pages[0])
        except Exception:  # noqa: BLE001
            pages = [html]
    if len(pages) == 1 and pages[0] is html:
        url = base
        for _ in range(80):
            nm = re.search(r'(?is)<a[^>]+href="([^"]*joblst[^"]*)"[^>]*>\s*next', pages[-1])
            if not nm:
                break
            url = absurl(url, nm.group(1))
            pages.append(fetch(url))
            time.sleep(1)
    cand = []
    for page in pages:
        for block in re.split(r"(?i)<h3", page)[1:]:
            head, _, body = block.partition("</h3>")
            anchors = [one_line(to_text(a)) for a in re.findall(r"(?is)<a[^>]*>(.*?)</a>", head)]
            inst = anchors[0] if anchors else one_line(to_text("<" + head))
            dept = anchors[1] if len(anchors) > 1 else ""
            for li in re.split(r"(?i)<li[^>]*>", body)[1:]:
                li = re.split(r"(?i)</li>|</ol>", li)[0]
                jm = re.search(r'href="([^"]*/ajo/jobs/(\d+))"', li)
                if not jm:
                    continue
                title = re.sub(r"^\[[^\]]*\]\s*", "", one_line(to_text(li)))
                title = re.sub(r"\s*(ez\s+)?Apply\s*$", "", title).strip()
                dl = None
                dm = re.search(r"\(deadline\s+([^)]*)\)", title)
                if dm:
                    ds = find_dates(dm.group(1))
                    dl = ds[0][1] if ds else None
                    title = title.replace(dm.group(0), "").strip()
                cand.append({"id": "ajo-" + jm.group(2), "url": absurl(base, jm.group(1)), "title": title,
                             "institution": inst, "dept": dept, "deadline": iso(dl)})
    out, seen, budget, errs = [], set(), LIMITS["detail_fetch_per_source"], []
    cand.sort(key=lambda c: -score_text(f"{c['title']} {c['dept']} {c['institution']}")[0])
    print(f"  ajo: {len(pages)} list page(s), {len(cand)} candidates")
    for c in cand:
        if c["id"] in seen:
            continue
        seen.add(c["id"])
        if not AJO_PREFILTER.search(f"{c['institution']} {c['dept']} {c['title']}"):
            continue
        prev = oldmap.get(c["id"])
        if prev and prev.get("desc") is not None:
            p = {k: prev[k] for k in prev if not k.startswith("_")}
            p["deadline"] = c["deadline"] or prev.get("deadline")
            out.append(p)
            continue
        if budget <= 0:
            continue
        budget -= 1
        try:
            d = to_text(fetch(c["url"]))
        except Exception as e:  # noqa: BLE001
            errs.append(f"{type(e).__name__}: {e}")
            continue
        time.sleep(1.0)

        def field(label):
            m = re.search(label + r"\s*\n?\s*([^\n]+)", d)
            return one_line(m.group(1)) if m else ""
        loc = re.sub(r"\s*\[\s*map\s*\]\s*", "", field(r"Position Location:")).strip()
        ptype = field(r"Position Type:")
        subj = field(r"Subject Areas?:")
        apdl = field(r"Appl Deadline:")
        desc = d.split("Position Description", 1)[-1].split("Application Materials Required", 1)[0][:6000]
        dl = c["deadline"]
        if not dl and apdl:
            ds = find_dates(apdl.split("posted")[0])
            dl = iso(ds[0][1]) if ds else None
        posted = re.search(r"posted\s+(20\d\d/\d\d/\d\d)", apdl)
        out.append({**c, "source": "AcademicJobsOnline", "location": loc, "region": region_of(loc),
                    "ptype": ptype, "subject": subj, "deadline": dl,
                    "posted": posted.group(1).replace("/", "-") if posted else None,
                    "desc": f"{ptype}. {subj}. {desc}"})
    if errs:
        print(f"  ajo detail errors: {len(errs)}; first: {errs[0]}")
    if not out and errs:
        raise RuntimeError(f"all detail pages failed: {errs[0]}")
    return out


AAS_CATS = ["Tenure and Tenure-track Faculty Positions", "Visiting and Non-tenure Faculty Positions",
            "Post-doctoral Positions and Fellowships", "Pre-doctoral / Graduate Positions", "Science Engineering",
            "Scientific / Technical Staff", "Other"]


def jobs_aas(old):
    oldmap = {j["id"]: j for j in old}
    base = "https://aas.org/jobregister"
    rows, errs = {}, []
    for url in (base, base + "?f%5B0%5D=category%3A511", base + "?f%5B0%5D=category%3A509"):
        try:
            html = fetch(url, timeout=60)
            dump("aas_" + url[-12:], html)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{type(e).__name__}: {e}")
            continue
        heads = sorted((m.start(), c) for c in AAS_CATS for m in re.finditer(re.escape(c), html))
        for m in re.finditer(r"(?is)<tr[^>]*>(.*?)</tr>", html):
            row = m.group(1)
            am = re.search(r'href="([^"]*/jobregister/ad/([0-9a-z]+))"', row)
            if not am:
                continue
            cells = [one_line(to_text(c)) for c in re.findall(r"(?is)<td[^>]*>(.*?)</td>", row)]
            cat = ""
            for pos, c in heads:
                if pos < m.start():
                    cat = c
            if not cat and "511" in url:
                cat = "Post-doctoral Positions and Fellowships"
            if not cat and "509" in url:
                cat = "Tenure and Tenure-track Faculty Positions"
            jid = "aas-" + am.group(2)
            if jid in rows and rows[jid]["cat"]:
                continue
            rows[jid] = {"url": absurl(base, am.group(1)), "cells": cells, "cat": cat}
        time.sleep(1)
    if not rows and errs:
        raise RuntimeError(errs[0])
    out, budget = [], LIMITS["detail_fetch_per_source"]
    for jid, r in rows.items():
        if r["cat"] in ("Pre-doctoral / Graduate Positions", "Science Engineering", "Scientific / Technical Staff"):
            continue
        c = r["cells"] + [""] * 5
        dl, po = find_dates(c[4]), find_dates(c[3])
        item = {"id": jid, "source": "AAS Job Register", "url": r["url"], "title": c[0], "institution": c[1],
                "dept": "", "location": c[2], "region": region_of(c[2]), "category": r["cat"],
                "deadline": iso(dl[0][1]) if dl else None, "posted": iso(po[0][1]) if po else None}
        prev = oldmap.get(jid)
        if prev and prev.get("desc") is not None:
            item["desc"] = prev["desc"]
        elif budget > 0:
            budget -= 1
            try:
                d = to_text(fetch(r["url"]))
                item["desc"] = d.split("Job Announcement Text", 1)[-1][:6000]
                if not item["deadline"]:
                    item["deadline"] = iso(find_deadline(d))
            except Exception:  # noqa: BLE001
                item["desc"] = ""
            time.sleep(1)
        else:
            item["desc"] = None
        out.append(item)
    return out


def jobs_inspire(old):
    q = "status:open and (arxiv_categories:astro-ph or arxiv_categories:gr-qc)"
    url = "https://inspirehep.net/api/jobs?size=250&sort=mostrecent&q=" + urllib.parse.quote(q)
    data = json.loads(fetch(url, timeout=60))
    out = []
    for h in data.get("hits", {}).get("hits", []):
        md = h["metadata"]
        ranks = md.get("ranks", [])
        if ranks and all(r in ("PHD", "MASTER", "UNDERGRADUATE") for r in ranks):
            continue
        insts = ", ".join(i.get("value", "") for i in md.get("institutions", []))
        regs = md.get("regions") or ["Other"]
        reg = {"Asia": "Asia", "Europe": "Europe", "North America": "North America",
               "Australasia": "Oceania"}.get(regs[0], "Other")
        if re.search(r"(?i)taiwan|sinica|national (taiwan|tsing|central|cheng|chung|yang)", insts):
            reg = "Taiwan"
        cn = md.get("control_number")
        urls = md.get("urls") or []
        out.append({"id": f"inspire-{cn}", "source": "INSPIRE Jobs", "title": md.get("position", ""),
                    "institution": insts, "dept": "", "location": ", ".join(regs), "region": reg,
                    "url": urls[0]["value"] if urls else f"https://inspirehep.net/jobs/{cn}",
                    "inspire_url": f"https://inspirehep.net/jobs/{cn}",
                    "deadline": md.get("deadline_date"), "posted": (h.get("created") or "")[:10],
                    "ranks": ranks, "desc": to_text(md.get("description", ""))[:6000]})
    return out


# ================================================================ JOBS: merge & classify

def finalize_jobs(new_items, old):
    oldmap = {j["id"]: j for j in old}
    keep_llm = ("llm", "eligible", "why_ja", "fit", "summary_ja", "llm_rank", "llm_deadline")
    result, ids = [], set()
    for j in new_items:
        if j["id"] in ids:
            continue
        ids.add(j["id"])
        prev = oldmap.get(j["id"], {})
        j["first_seen"] = prev.get("first_seen", TODAY.isoformat())
        j["last_seen"] = TODAY.isoformat()
        for k in keep_llm:
            if k in prev:
                j[k] = prev[k]
        text = f"{j['title']} {j.get('institution', '')} {j.get('dept', '')} {j.get('subject', '')} {j.get('desc') or ''}"
        j["score"], j["tier"], j["matched"] = score_text(text, f"{j['title']} {j.get('subject', '')}")
        field_ok = j["source"] in ("AAS Job Register", "INSPIRE Jobs") or bool(FIELD_RX.search(text))
        rank = rank_of(j["title"], f"{j.get('ptype', '')} {j.get('category', '')} {j.get('desc') or ''}")
        if j.get("ranks"):
            if "POSTDOC" in j["ranks"] and rank in ("other", "research"):
                rank = "postdoc"
            if "JUNIOR" in j["ranks"] and rank == "other":
                rank = "faculty"
        if "Post-doctoral" in j.get("category", "") and rank == "other":
            rank = "postdoc"
        if "Faculty" in j.get("category", "") and rank == "other":
            rank = "faculty"
        j["rank"] = rank
        j["field_ok"] = field_ok
        if j["tier"] == "none" and field_ok and j["region"] == "Taiwan":
            j["tier"] = "open"
        if j["region"] == "Taiwan" and TW_OFF.search(f"{j['title']} {j.get('institution', '')}") and j["tier"] != "core":
            j["tier"] = "offtopic"
        if j["tier"] == "offtopic" and j["region"] != "Taiwan":
            field_ok = False
        j["field_ok"] = field_ok
        result.append(j)
    # Items from a source that failed today are kept for up to 10 days.
    failed = {s["name"] for s in SOURCES if not s["ok"]}
    for j in old:
        if j["id"] in ids:
            continue
        last = parse_iso(j.get("last_seen")) or TODAY
        if (TODAY - last).days <= 10 and j["source"] in failed:
            result.append(j)
    return result


def expired(item, grace=3):
    d = parse_iso(item.get("llm_deadline") or item.get("deadline"))
    if d:
        return (TODAY - d).days > grace
    lat = parse_iso(item.get("_latest"))
    if lat and (TODAY - lat).days > 60:
        return True
    fs = parse_iso(item.get("first_seen")) or TODAY
    return (TODAY - fs).days > 150


def apply_llm_jobs(jobs):
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return
    todo = [j for j in jobs if "llm" not in j and j["field_ok"] and j["rank"] not in ("student", "staff")
            and not expired(j) and (j["tier"] in ("core", "astro", "open") or j["region"] == "Taiwan")]
    todo.sort(key=lambda j: (j["region"] != "Taiwan", -j["score"]))
    for j in todo[:LIMITS["llm_jobs_per_run"]]:
        r = llm_job(j)
        if not r:
            continue
        j["llm"] = True
        j["eligible"] = r.get("eligible")
        j["why_ja"] = r.get("why_ja")
        j["summary_ja"] = r.get("summary_ja")
        try:
            j["fit"] = int(r.get("fit"))
        except (TypeError, ValueError):
            pass
        j["llm_rank"] = r.get("rank")
        if r.get("deadline") and parse_iso(r["deadline"]):
            j["llm_deadline"] = r["deadline"]


# ================================================================ CONFERENCES

def parse_range(s):
    """'2027 Jan 11 - 15', '2027 Mar 30 - Apr 3', '2026 Dec 30 - 2027 Jan 2', '4 – 8 January 2027'."""
    s = one_line(s).replace("–", "-").replace("—", "-")
    m = re.match(r"(20\d\d)\s+([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})\s*(?:-\s*(?:(20\d\d)\s+)?(?:([A-Za-z]{3})[a-z]*\.?\s+)?(\d{1,2}))?", s)
    if m and _mon(m[2]):
        y1, m1, d1 = int(m[1]), _mon(m[2]), int(m[3])
        if not m[6]:
            return _mk(y1, m1, d1), _mk(y1, m1, d1)
        y2 = int(m[4]) if m[4] else y1
        m2 = _mon(m[5]) if m[5] else m1
        return _mk(y1, m1, d1), _mk(y2, m2, int(m[6]))
    m = re.search(r"\b([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})\s*-\s*(?:([A-Za-z]{3})[a-z]*\.?\s+)?(\d{1,2}),?\s+(20\d\d)", s)
    if m and _mon(m[1]):
        m2 = _mon(m[3]) if m[3] else _mon(m[1])
        return _mk(int(m[5]), _mon(m[1]), int(m[2])), _mk(int(m[5]), m2, int(m[4]))
    m = re.search(r"(\d{1,2})\s*(?:([A-Za-z]{3})[a-z]*\.?\s*)?-\s*(\d{1,2})\s+([A-Za-z]{3})[a-z]*\.?\s+(20\d\d)", s)
    if m and _mon(m[4]):
        m2 = _mon(m[4])
        m1 = _mon(m[2]) if m[2] else m2
        return _mk(int(m[5]), m1, int(m[1])), _mk(int(m[5]), m2, int(m[3]))
    ds = [d for _, d in find_dates(s)]
    if ds:
        return ds[0], ds[-1]
    return None, None


def conf_heasarc(old):
    url = "https://heasarc.gsfc.nasa.gov/docs/heasarc/meetings.html"
    html = fetch(url, timeout=60)
    out = []
    for block in re.split(r"(?i)<h4", html)[1:]:
        head, _, body = block.partition("</h4>")
        body = re.split(r"(?i)<h[1-4]", body)[0]
        am = re.search(r'(?is)href="([^"]+)"[^>]*>(.*?)</a>', head)
        title = one_line(to_text(am.group(2) if am else "<" + head))
        link = absurl(url, am.group(1)) if am else url
        txt = to_text(body[:8000])
        dm = re.search(r"Meeting Dates?:\s*([^\n]+)", txt)
        lm = re.search(r"Meeting Location:\s*([^\n]+)", txt)
        start, end = parse_range(dm.group(1)) if dm else (None, None)
        if not start:
            continue
        title = re.sub(r":\s*20\d\d\s+[A-Z][a-z]{2}.*$", "", title).strip()
        deadlines = []
        for lab, val in re.findall(r"((?:Abstract|Registration|Early[- ]bird|Financial|Grant|Travel)[^:\n]{0,30}Deadline):\s*([^\n]+)", txt, re.I):
            ds = find_dates(val.replace(",", ""))
            if ds:
                deadlines.append({"label": one_line(lab), "date": iso(ds[0][1])})
        loc = one_line(lm.group(1)) if lm else ""
        out.append({"id": "heasarc-" + re.sub(r"\W+", "", title.lower())[:50] + start.strftime("%Y%m"),
                    "source": "HEASARC meetings", "title": title, "url": link, "start": iso(start), "end": iso(end),
                    "location": loc, "region": region_of(loc), "deadlines": deadlines, "desc": txt[:2500]})
    return out


def conf_aas(old):
    out = []
    for p in range(0, 6):
        url = f"https://aas.org/calendar/upcoming-events?page={p}"
        html = fetch(url, timeout=60)
        found = 0
        for m in re.finditer(r'(?is)<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html):
            title = one_line(to_text(m.group(2)))
            if len(title) < 12 or re.search(r"(?i)^(read more|more|calendar|submit|next|previous|last|first|skip)", title):
                continue
            if re.search(r"(?i)deadline|webinar|proposal|call for|town hall|office hours", title):
                continue
            after = one_line(to_text(html[m.end():m.end() + 900]))
            s, e = parse_range(after[:120])
            if not s or (e or s) < TODAY:
                continue
            out.append({"id": "aascal-" + re.sub(r"\W+", "", title.lower())[:50] + s.strftime("%Y%m"),
                        "source": "AAS Calendar", "title": title, "url": absurl(url, m.group(1)),
                        "start": iso(s), "end": iso(e or s), "location": "", "region": "Other",
                        "deadlines": [], "desc": ""})
            found += 1
        if not found:
            break
        time.sleep(1)
    return out


def conf_iau(old):
    """IAU division meeting lists: <li><a href=...>Title</a>, dates, place</li>."""
    out = []
    for page in CONFIG.get("iau_meeting_pages", []):
        html = fetch(page["url"], timeout=60)
        dump("iau_" + page["name"], html)
        upcoming = re.split(r"(?i)past\s+(division|related)", html)[0]
        for li in re.findall(r"(?is)<li[^>]*>(.*?)</li>", upcoming):
            am = re.search(r'(?is)<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', li)
            if not am:
                continue
            title = one_line(to_text(am.group(2))).strip('"“” ')
            rest = one_line(to_text(li[am.end():])).strip(" ,;:-–")
            s, e = parse_range(rest)
            if not s or len(title) < 6 or (e or s) < TODAY:
                continue
            loc = re.sub(r"^.*?20\d\d\s*[,;:]?\s*", "", rest).strip(" ,;")
            out.append({"id": "iau-" + re.sub(r"\W+", "", title.lower())[:50] + s.strftime("%Y%m"),
                        "source": page["name"], "title": title, "url": absurl(page["url"], am.group(1)),
                        "start": iso(s), "end": iso(e or s), "location": loc, "region": region_of(loc),
                        "deadlines": [], "desc": ""})
    return out


def conf_manual(old):
    f = ROOT / "data" / "conferences_manual.json"
    out = []
    for c in json.loads(f.read_text()) if f.exists() else []:
        s, e = parse_iso(c.get("start")), parse_iso(c.get("end") or c.get("start"))
        if not s or (e or s) < TODAY:
            continue
        out.append({"id": "manual-" + re.sub(r"\W+", "", c["title"].lower())[:50] + s.strftime("%Y%m"),
                    "source": "手動リスト", "title": c["title"], "url": c.get("url", ""), "start": iso(s),
                    "end": iso(e or s), "location": c.get("location", ""), "region": region_of(c.get("location", "")),
                    "deadlines": c.get("deadlines", []), "desc": c.get("note", "")})
    return out


def conf_nbody(old):
    import yaml  # noqa: PLC0415
    raw = fetch("https://raw.githubusercontent.com/nbody6ppgpu/conference-calendar/main/data/conferences.yml")
    data = yaml.safe_load(raw) or {}
    out = []
    for c in data.get("conferences", []):
        s, e = parse_iso(c.get("start_date")), parse_iso(c.get("end_date") or c.get("start_date"))
        if not s or (e or s) < TODAY:
            continue
        dls = []
        for key, lab in (("abstract_deadlines", "Abstract"), ("registration_deadlines", "Registration")):
            for d in c.get(key) or []:
                if d.get("date"):
                    dls.append({"label": d.get("label") or lab, "date": str(d["date"])[:10]})
        loc = c.get("location", "")
        out.append({"id": "nbody-" + str(c.get("id")), "source": "conference-calendar (GitHub)",
                    "title": c.get("title", ""), "url": c.get("url", ""), "start": iso(s), "end": iso(e or s),
                    "location": loc, "region": region_of(loc), "deadlines": dls, "desc": c.get("comments") or ""})
    return out


def conf_inspire(old):
    out = []
    for q in ("inspire_categories.term:Astrophysics", "astrophysics", ""):
        url = "https://inspirehep.net/api/conferences?size=250&sort=dateasc&start_date=upcoming&q=" + urllib.parse.quote(q)
        data = json.loads(fetch(url, timeout=60))
        for h in data.get("hits", {}).get("hits", []):
            md = h["metadata"]
            title = (md.get("titles") or [{}])[0].get("title", "")
            addr = (md.get("addresses") or [{}])[0]
            loc = ", ".join(x for x in [", ".join(addr.get("cities", [])), addr.get("country", "")] if x)
            urls = md.get("urls") or []
            s, e = parse_iso(md.get("opening_date")), parse_iso(md.get("closing_date"))
            if not s or (e or s) < TODAY:
                continue
            sd = md.get("short_description")
            desc = to_text(sd.get("value", "") if isinstance(sd, dict) else str(sd or ""))
            cn = md.get("control_number")
            out.append({"id": f"inspirec-{cn}", "source": "INSPIRE Conferences", "title": title,
                        "url": urls[0]["value"] if urls else f"https://inspirehep.net/conferences/{cn}",
                        "start": iso(s), "end": iso(e or s), "location": loc, "region": region_of(loc),
                        "deadlines": [], "desc": desc[:2000]})
        if out:
            break
    return out


def norm_title(t):
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", re.sub(r"\b20\d\d\b", "", (t or "").lower()))[:40]


def finalize_confs(items, old):
    oldmap = {c["id"]: c for c in old}
    merged = {}
    for c in items:
        key = (norm_title(c["title"])[:12], (c["start"] or "")[:10])
        if key in merged:
            m = merged[key]
            m["sources"] = sorted(set(m["sources"] + [c["source"]]))
            for k in ("location", "desc"):
                if not m.get(k) and c.get(k):
                    m[k] = c[k]
            if not m.get("deadlines") and c.get("deadlines"):
                m["deadlines"] = c["deadlines"]
            if m["region"] == "Other" and c["region"] != "Other":
                m["region"] = c["region"]
            continue
        c["sources"] = [c["source"]]
        merged[key] = c
    out = []
    for c in merged.values():
        prev = oldmap.get(c["id"], {})
        c["first_seen"] = prev.get("first_seen", TODAY.isoformat())
        for k in ("llm", "fit", "summary_ja", "open"):
            if k in prev:
                c[k] = prev[k]
        c["score"], c["tier"], c["matched"] = score_text(f"{c['title']} {c.get('desc', '')}")
        out.append(c)
    if os.environ.get("ANTHROPIC_API_KEY"):
        todo = sorted((c for c in out if "llm" not in c), key=lambda c: -c["score"])
        for c in todo[:LIMITS["llm_confs_per_run"]]:
            r = llm_conf(c)
            if r:
                c["llm"] = True
                c["summary_ja"] = r.get("summary_ja")
                c["open"] = r.get("open")
                try:
                    c["fit"] = int(r.get("fit"))
                except (TypeError, ValueError):
                    pass
    return out


# ================================================================ GRANTS

GRANT_EXCLUDE = re.compile("|".join(CONFIG["grant_exclude"]), re.I)
GRANT_KW = re.compile(r"(?i)計畫|徵求|補助|獎|call for|proposal|grant|fellowship|programme|program|award|exchange|交流|雙邊|國際合作|年輕學者|青穗")


def grants_pages(old):
    oldmap = {g["id"]: g for g in old}
    out = []
    for page in CONFIG["grant_pages"]:
        try:
            html = fetch(page["url"], timeout=60)
        except Exception as e:  # noqa: BLE001
            SOURCES.append({"name": page["name"], "ok": False, "n": 0, "error": f"{type(e).__name__}: {e}"[:200]})
            continue
        n, budget = 0, 40
        for m in re.finditer(r'(?is)<a[^>]+href="([^"#]+)"[^>]*>(.*?)</a>', html):
            title = one_line(to_text(m.group(2)))
            if len(title) < 10 or not GRANT_KW.search(title) or GRANT_EXCLUDE.search(title):
                continue
            if not re.search(r"\d|徵求|徵件|受理|申請|Call|call|Application", title):  # menu links, not announcements
                continue
            url = absurl(page["url"], m.group(1))
            if url.rstrip("/") == page["url"].rstrip("/") or url.startswith("javascript"):
                continue
            gid = "grant-" + re.sub(r"\W+", "", url)[-70:]
            if any(g["id"] == gid for g in out):
                continue
            prev = oldmap.get(gid)
            if prev:
                out.append({k: v for k, v in prev.items()})
                n += 1
                continue
            near = one_line(to_text(html[m.end():m.end() + 400]))[:160]
            body = ""
            if budget > 0 and not url.lower().endswith(".pdf"):
                budget -= 1
                try:
                    body = to_text(fetch(url))[:5000]
                except Exception:  # noqa: BLE001
                    body = ""
                time.sleep(0.8)
            k = body.find(title[:12])
            if k > 0:  # drop the site navigation above the announcement
                body = body[k:]
            in_title = [d for _, d in find_dates(title)]
            ds = [d for _, d in find_dates(near)]
            dl = (max(in_title) if in_title else None) or find_deadline(body) or (max(ds) if ds else None)
            out.append({"id": gid, "source": page["name"], "title": title,
                        "funder": "NSTC" if re.search(r"國科會|NSTC", title + body[:600]) else page["name"],
                        "region": "Taiwan", "url": url, "deadline": iso(dl), "desc": body,
                        "_latest": iso(latest_date(near + " " + title + " " + body[:1500]))})
            n += 1
        SOURCES.append({"name": page["name"], "ok": True, "n": n})
    return out


def finalize_grants(items, old):
    oldmap = {g["id"]: g for g in old}
    out, seen = [], set()
    for g in items:
        key = norm_title(g["title"]) or g["id"]
        if key in seen:
            continue
        seen.add(key)
        prev = oldmap.get(g["id"], {})
        g["first_seen"] = prev.get("first_seen", TODAY.isoformat())
        for k in ("llm", "eligible", "why_ja", "fit", "summary_ja", "llm_deadline"):
            if k in prev:
                g[k] = prev[k]
        g["score"], g["tier"], g["matched"] = score_text(f"{g['title']} {g.get('desc') or ''}")
        if re.search(r"(?i)優秀年輕學者|青穗|2030|出席國際|博士後|postdoc|天文|astro",
                     g["title"]):
            g["score"] += 4
        if re.search(r"(?i)國際合作|雙邊|交流|exchange|bilateral|joint|年輕|young|出席國際|travel|自然|natural science|天文|物理|博士後|postdoc",
                     g["title"] + " " + (g.get("desc") or "")[:1500]):
            g["score"] += 2
        if expired(g):
            continue
        out.append(g)
    if os.environ.get("ANTHROPIC_API_KEY"):
        todo = sorted((g for g in out if "llm" not in g), key=lambda g: -g["score"])
        for g in todo[:LIMITS["llm_grants_per_run"]]:
            r = llm_grant(g)
            if r:
                g["llm"] = True
                for k in ("eligible", "why_ja", "summary_ja"):
                    g[k] = r.get(k)
                try:
                    g["fit"] = int(r.get("fit"))
                except (TypeError, ValueError):
                    pass
                if r.get("deadline") and parse_iso(r["deadline"]):
                    g["llm_deadline"] = r["deadline"]
    return out


# ================================================================ main

def slim(item):
    """Keep the stored record small: description up to 6000 chars, plus a short snippet for the page."""
    d = {k: v for k, v in item.items() if k != "desc"}
    desc = one_line(item.get("desc") or "")
    d["snippet"] = desc[:400]
    d["desc"] = desc[:6000] if item.get("desc") is not None else None
    return d


def main():
    state = load_state()
    old_jobs, old_confs, old_grants = state.get("jobs", []), state.get("conferences", []), state.get("grants", [])
    only = set(sys.argv[1:])

    def want(x):
        return not only or x in only

    if want("jobs"):
        jobs = []
        jobs += run_source("TPS 徵才訊息", jobs_tps, old_jobs)
        jobs += run_source("大專教師人才網", jobs_tjn, old_jobs)
        jobs += jobs_dept_pages(old_jobs)
        jobs += run_source("AcademicJobsOnline", jobs_ajo, old_jobs)
        jobs += run_source("INSPIRE Jobs", jobs_inspire, old_jobs)
        jobs = finalize_jobs(jobs, old_jobs)
        apply_llm_jobs(jobs)
        jobs = [j for j in jobs if not expired(j)]
    else:
        jobs = old_jobs

    if want("conferences"):
        confs = []
        confs += run_source("手動リスト", conf_manual, old_confs)
        confs += run_source("IAU Division meetings", conf_iau, old_confs)
        confs += run_source("HEASARC meetings", conf_heasarc, old_confs)
        confs += run_source("conference-calendar (GitHub)", conf_nbody, old_confs)
        confs += run_source("INSPIRE Conferences", conf_inspire, old_confs)
        confs = [c for c in finalize_confs(confs, old_confs) if (parse_iso(c["end"]) or TODAY) >= TODAY]
    else:
        confs = old_confs

    if want("grants"):
        grants = finalize_grants(grants_pages(old_grants), old_grants)
    else:
        grants = old_grants
    recurring = json.loads(RECURRING.read_text()) if RECURRING.exists() else []

    prev_sources = {} if not only else {s["name"]: s for s in state.get("sources", [])}
    for s in SOURCES:
        prev_sources[s["name"]] = s
    out = {
        "updated": NOW,
        "llm": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "sources": list(prev_sources.values()),
        "jobs": sorted((slim(j) for j in jobs), key=lambda j: (j.get("llm_deadline") or j.get("deadline") or "9999")),
        "conferences": sorted((slim(c) for c in confs), key=lambda c: c.get("start") or "9999"),
        "grants": sorted((slim(g) for g in grants), key=lambda g: (g.get("llm_deadline") or g.get("deadline") or "9999")),
        "recurring_grants": recurring,
    }
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    public = dict(out)
    for key in ("jobs", "conferences", "grants"):
        public[key] = [{k: v for k, v in it.items() if k != "desc"} for it in out[key]]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(public, ensure_ascii=False, separators=(",", ":")))
    print(f"jobs={len(out['jobs'])} conferences={len(out['conferences'])} grants={len(out['grants'])}")
    bad = [s["name"] for s in SOURCES if not s["ok"]]
    if bad:
        print("Failed sources:", ", ".join(bad))


if __name__ == "__main__":
    main()
