"""Draft lifecycle: start tailoring in the background, apply your edits, approve into files."""
import json
import logging
import re
import threading
from datetime import datetime, timezone

from . import db
from .config import load_config
from .documents import write_all
from .profile import load_profile
from .tailor import TailorError, score, tailor

log = logging.getLogger(__name__)
NEEDS = re.compile(r"\[NEEDS:[^\]]*\]")


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def latest(job_id: int) -> dict | None:
    with db.session() as c:
        r = c.execute("SELECT * FROM drafts WHERE job_id=? ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    for k in ("draft", "scores", "meta", "files", "ats"):
        d[k] = json.loads(d[k]) if d[k] else None
    return d


def start(job_id: int) -> int:
    with db.session() as c:
        job = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not job:
            raise ValueError("job not found")
        running = c.execute("SELECT id FROM drafts WHERE job_id=? AND status='running'", (job_id,)).fetchone()
        if running:
            return running["id"]
        did = c.execute("INSERT INTO drafts (job_id, status, created_at) VALUES (?, 'running', ?)",
                        (job_id, _now())).lastrowid
    threading.Thread(target=_run, args=(did, dict(job)), daemon=True).start()
    return did


def _run(did: int, job: dict):
    try:
        r = tailor(job)
        with db.session() as c:
            c.execute("UPDATE drafts SET status='ready', draft=?, scores=?, meta=?, updated_at=? WHERE id=?",
                      (json.dumps(r["draft"]), json.dumps(r["scores"]), json.dumps(r["meta"]), _now(), did))
    except Exception as e:
        msg = str(e) if isinstance(e, TailorError) else f"{type(e).__name__}: {e}"
        log.exception("Tailoring failed") if not isinstance(e, TailorError) else log.warning(msg)
        with db.session() as c:
            c.execute("UPDATE drafts SET status='error', error=?, updated_at=? WHERE id=?", (msg[:1000], _now(), did))


def apply_edits(did: int, form: dict) -> dict:
    """form: summary, skills ("Category: a, b" per line), sec_<entry_id> (one bullet per line), cover_letter."""
    with db.session() as c:
        row = c.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
    draft = json.loads(row["draft"])
    draft["summary"] = form.get("summary", draft["summary"]).strip()
    draft["cover_letter"] = form.get("cover_letter", draft["cover_letter"]).replace("\r\n", "\n").strip()
    if "skills" in form:
        skills = []
        for line in form["skills"].splitlines():
            if ":" in line:
                cat, items = line.split(":", 1)
                items = [i.strip() for i in items.split(",") if i.strip()]
                if items:
                    skills.append({"category": cat.strip(), "items": items})
        draft["skills"] = skills
    for sec in draft["sections"]:
        key = f"sec_{sec['entry_id']}"
        if key not in form:
            continue
        lines = [l.strip().lstrip("•*- ").strip() for l in form[key].splitlines() if l.strip()]
        old = sec["bullets"]
        sec["bullets"] = [
            {"text": t,
             "source": old[i].get("source", ["you"]) if i < len(old) else ["you"],
             "unconfirmed": old[i].get("unconfirmed", False) if i < len(old) else False}
            for i, t in enumerate(lines)]
    scores = score(draft, load_profile())
    with db.session() as c:
        c.execute("UPDATE drafts SET draft=?, scores=?, updated_at=?, status='ready' WHERE id=?",
                  (json.dumps(draft), json.dumps(scores), _now(), did))
    return draft


def _skill_category_for(draft: dict) -> dict:
    """The resume skills line a new keyword should join: a data/analytics line if there is one,
    otherwise the first line (or a new "Skills" line on an empty resume)."""
    cats = draft.setdefault("skills", [])
    for cat in cats:
        if any(word in cat["category"].lower() for word in ("data", "analytic")):
            return cat
    if not cats:
        cats.append({"category": "Skills", "items": []})
    return cats[0]


def add_keyword(did: int, keyword: str, where: str = "") -> str:
    """'I have this': add a posting keyword to this resume's skills (and to your profile first if
    it isn't there yet, noting where you used it). Returns a message for the page."""
    from .profile import add_skill
    from .tailor import is_soft_skill

    keyword = keyword.strip()
    if is_soft_skill(keyword):
        raise ValueError(f"\"{keyword}\" is a soft skill or buzz phrase, so it reads as padding in a Skills "
                         "list. Show it in a bullet instead (e.g. what you explained, to whom).")
    profile = load_profile()
    added_to_profile = False
    if keyword.lower() not in profile.all_skills:
        if not where:
            raise ValueError(f"Pick where you used {keyword} first.")
        added_to_profile = add_skill(keyword, where)
        profile = load_profile()

    with db.session() as c:
        row = c.execute("SELECT draft FROM drafts WHERE id=?", (did,)).fetchone()
    draft = json.loads(row["draft"])
    on_resume = {s.lower() for cat in draft.get("skills", []) for s in cat["items"]}
    if keyword.lower() not in on_resume:
        cat = _skill_category_for(draft)
        cat["items"].append(keyword)
    scores = score(draft, profile)
    with db.session() as c:
        c.execute("UPDATE drafts SET draft=?, scores=?, updated_at=?, status='ready' WHERE id=?",
                  (json.dumps(draft), json.dumps(scores), _now(), did))
    where_note = f" (used in {where})" if added_to_profile else ""
    return (f"Added {keyword} to your profile{where_note} and to this resume's skills."
            if added_to_profile else f"Added {keyword} to this resume's skills.")


def open_needs(draft: dict) -> list[str]:
    texts = [draft.get("summary", ""), draft.get("cover_letter", "")]
    texts += [b["text"] for s in draft.get("sections", []) for b in s["bullets"]]
    return [m for t in texts for m in NEEDS.findall(t)]


def located_needs(draft: dict, entries: dict) -> list[dict]:
    """Every [NEEDS: …] placeholder still in the text, with where it is.

    Each item has:
      where: a readable label, e.g. "Cover letter" or "Data Analyst Intern | Example Nonprofit, bullet 2"
      field: the name of the text box on the draft page that holds it (used to jump there)
      text:  the placeholder itself
    """
    places = [("Cover letter", "cover_letter", draft.get("cover_letter", "")),
              ("Summary", "summary", draft.get("summary", ""))]
    for section in draft.get("sections", []):
        entry = entries.get(section["entry_id"])
        heading = entry.heading if entry else section["entry_id"]
        for number, bullet in enumerate(section["bullets"], start=1):
            places.append((f"{heading}, bullet {number}", f"sec_{section['entry_id']}", bullet["text"]))

    found = []
    for where, field, text in places:
        for placeholder in NEEDS.findall(text):
            found.append({"where": where, "field": field, "text": placeholder})
    return found


def _drop_weakest(bullets: list[dict]) -> None:
    """Remove the bullet with the fewest numbers (results matter most); on a tie, the last one."""
    counts = [len(re.findall(r"\d[\d,.%]*", b.get("text", ""))) for b in bullets]
    weakest = max(i for i, n in enumerate(counts) if n == min(counts))
    bullets.pop(weakest)


def trim_once(draft: dict, profile) -> str | None:
    """Cut the least important thing from a resume that runs over one page. Returns what was cut,
    or None when there's nothing sensible left to cut. The best (first) project and the
    always-include project keep at least 2 bullets; weaker content goes first:
    summary, extra coursework, a fourth project, long skills lines, bullets on lower-ranked projects,
    then extra bullets on roles and top projects."""
    if draft.get("summary"):
        draft["summary"] = ""
        return "Removed the summary"
    if len(draft.get("coursework") or []) > 3:
        dropped = draft["coursework"].pop()
        return f"Removed coursework: {dropped}"
    entries = profile.entries
    projects = [s for s in draft.get("sections", []) if entries[s["entry_id"]].kind == "project"]
    optional = [s for s in projects if not entries[s["entry_id"]].always]
    if len(projects) > 3 and optional:                   # projects are ranked, so drop the last optional one
        draft["sections"].remove(optional[-1])
        return f"Removed project: {entries[optional[-1]['entry_id']].heading}"
    longest = max(draft.get("skills") or [{"items": []}], key=lambda c: len(c["items"]))
    if len(longest["items"]) > 8:                        # a skills line that wraps onto a second line
        dropped = longest["items"].pop()
        return f"Removed skill from {longest.get('category', 'Skills')}: {dropped}"
    top = projects[0]["entry_id"] if projects else None
    for sec in reversed(projects):                       # lower-ranked projects down to 1 bullet
        e = entries[sec["entry_id"]]
        if not e.always and e.id != top and len(sec["bullets"]) > 1:
            _drop_weakest(sec["bullets"])
            return f"Removed a bullet from {e.heading}"
    jobs = [s for s in draft.get("sections", []) if entries[s["entry_id"]].kind == "experience"]
    newest = jobs[0]["entry_id"] if jobs else None       # the most recent role keeps at least 3 bullets
    for sec in reversed(draft.get("sections", [])):      # then roles and top projects down to 2
        floor = 3 if sec["entry_id"] == newest else 2
        if len(sec["bullets"]) > floor:
            _drop_weakest(sec["bullets"])
            return f"Removed a bullet from {entries[sec['entry_id']].heading}"
    return None


def _fit_to_one_page(job: dict, draft: dict, profile, out: dict, export_pdf: bool) -> tuple[dict, list[str]]:
    """Re-export with the lowest-priority content trimmed until the resume PDF is one page
    (at most 10 rounds). Needs PDF export; returns the final files and what was cut."""
    from . import ats_check

    cuts = []
    for _ in range(10):
        pdf = next((f for f in out["files"] if f.endswith("Resume.pdf")), None)
        if not (export_pdf and pdf):
            break
        _, pages = ats_check.extract_text(pdf)
        if pages <= 1:
            break
        cut = trim_once(draft, profile)
        if not cut:
            break
        cuts.append(cut)
        out = write_all(job, draft, profile, pdf=True)
    return out, cuts


def approve(did: int) -> dict:
    with db.session() as c:
        row = c.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
        job = dict(c.execute("SELECT * FROM jobs WHERE id=?", (row["job_id"],)).fetchone())
    draft = json.loads(row["draft"])
    left = open_needs(draft)
    if left:
        raise ValueError(f"{len(left)} [NEEDS: …] placeholder(s) still in the text. Fill them in or delete them first.")
    profile = load_profile()
    export_pdf = load_config().get("tailor", {}).get("export_pdf", True)
    out = write_all(job, draft, profile, pdf=export_pdf)
    out, cuts = _fit_to_one_page(job, draft, profile, out, export_pdf)
    from . import ats_check
    pdf = next((f for f in out["files"] if f.endswith("Resume.pdf")), None)
    try:
        ats = ats_check.check(pdf, profile.raw["contact"], draft.get("keywords", []))
    except Exception as e:
        ats = {"ok": False, "checks": [("ATS read-back", False, str(e)[:200])], "keyword_coverage": 0}
    if cuts:   # passes, so it doesn't fail the read-back; it's there so you can see what was cut
        ats["checks"].append(("Trimmed to fit one page", True, "; ".join(cuts)))
    with db.session() as c:
        c.execute("UPDATE drafts SET status='approved', approved_at=?, out_dir=?, files=?, ats=?, draft=? WHERE id=?",
                  (_now(), out["dir"], json.dumps(out["files"]), json.dumps(ats), json.dumps(draft), did))
        c.execute("UPDATE jobs SET status='ready' WHERE id=? AND status IN ('new','saved')", (row["job_id"],))
        st = c.execute("SELECT status FROM jobs WHERE id=?", (row["job_id"],)).fetchone()[0]
        db.record_status(c, row["job_id"], st)
    from . import tracker
    tracker.enqueue(row["job_id"])
    return out
