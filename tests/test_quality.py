"""Checks for the resume-quality rules: always-include projects, no buzzword skills, picking
coursework per posting, trimming to one page, and spotting one- or two-word lines."""
import copy

import pytest

from app import ats_check
from app.drafting import trim_once
from app.profile import load_profile
from app.tailor import is_soft_skill, validate

P = load_profile()
EXP = [e.id for e in P.entries.values() if e.kind == "experience"]
PROJ = [e.id for e in P.entries.values() if e.kind == "project"]


def _profile_with_always(pid):
    p = copy.deepcopy(P)
    p.entries[pid].always = True
    return p


def test_soft_skills_are_recognized():
    for s in ["Actionable Insights", "Complex Datasets", "Communication", "Generative AI", "LLM Tools"]:
        assert is_soft_skill(s), s
    for s in ["Python", "SQL", "Scikit-learn", "OpenCV", "Data Quality"]:
        assert not is_soft_skill(s), s


def test_validate_removes_buzzwords_and_unknown_coursework():
    draft = {"keywords": [], "summary": "", "cover_letter": "", "needs": [], "sections": [],
             "skills": [{"category": "Data", "items": ["Python", "Actionable Insights"]}],
             "coursework": ["Statistics", "Underwater Basket Weaving"]}
    known = P.raw["education"][0].get("coursework", [])
    if known:
        draft["coursework"] = [known[0], "Underwater Basket Weaving"]
    d = validate(draft, P)
    assert d["skills"] == [{"category": "Data", "items": ["Python"]}]
    assert any("Actionable Insights" in w for w in d["warnings"])
    assert "Underwater Basket Weaving" not in d["coursework"]


def test_always_include_project_is_put_back_first():
    pid = PROJ[-1]
    prof = _profile_with_always(pid)
    other = PROJ[0]
    draft = {"keywords": [], "summary": "", "cover_letter": "", "needs": [], "skills": [],
             "sections": [{"entry_id": other, "bullets": [{"text": "x", "source": [f"{other}.b0"]}]}]}
    d = validate(draft, prof)
    project_ids = [s["entry_id"] for s in d["sections"] if prof.entries[s["entry_id"]].kind == "project"]
    assert project_ids[0] == pid
    assert any("always-include" in w for w in d["warnings"])


def _draft(sections, summary="Two lines.", coursework=("A", "B", "C", "D")):
    return {"summary": summary, "coursework": list(coursework), "sections": sections}


def test_trim_order_summary_then_coursework_then_lower_project_bullets():
    top, second = PROJ[0], PROJ[1]
    d = _draft([{"entry_id": EXP[0], "bullets": [{"text": "a"}, {"text": "b"}]},
                {"entry_id": top, "bullets": [{"text": "t1"}, {"text": "t2"}]},
                {"entry_id": second, "bullets": [{"text": "s1"}, {"text": "s2"}]}])
    assert trim_once(d, P) == "Removed the summary" and d["summary"] == ""
    assert trim_once(d, P).startswith("Removed coursework") and len(d["coursework"]) == 3
    # the lower-ranked project loses a bullet; the best project keeps both
    assert trim_once(d, P).startswith("Removed a bullet") and len(d["sections"][2]["bullets"]) == 1
    assert len(d["sections"][1]["bullets"]) == 2


def test_trim_shortens_a_wrapping_skills_line_before_cutting_bullets():
    d = _draft([{"entry_id": PROJ[0], "bullets": [{"text": "t1"}, {"text": "t2"}, {"text": "t3"}]}],
               summary="", coursework=())
    d["skills"] = [{"category": "Data", "items": [f"s{i}" for i in range(10)]}]
    assert trim_once(d, P).startswith("Removed skill") and len(d["skills"][0]["items"]) == 9
    assert len(d["sections"][0]["bullets"]) == 3


def test_trim_never_drops_the_always_project_and_stops_when_nothing_left():
    pid = PROJ[0]
    prof = _profile_with_always(pid)
    d = _draft([{"entry_id": EXP[0], "bullets": [{"text": "a"}]},
                {"entry_id": pid, "bullets": [{"text": "p1"}, {"text": "p2"}]}], summary="", coursework=())
    assert trim_once(d, prof) is None          # always-project keeps its 2 bullets; nothing else to cut
    assert [s["entry_id"] for s in d["sections"]] == [EXP[0], pid]


@pytest.mark.skipif(len(PROJ) < 4, reason="needs 4 projects in the example profile")
def test_trim_drops_a_fourth_project_once_bullets_are_minimal():
    secs = [{"entry_id": p, "bullets": [{"text": "x"}]} for p in PROJ[:4]]
    d = _draft(secs, summary="", coursework=())
    assert trim_once(d, P).startswith("Removed project")
    assert len(d["sections"]) == 3


def test_short_lines_are_flagged_but_headings_and_name_are_not():
    text = "MICHAEL LAU\nTECHNICAL SKILLS\n• Built a tool that checks every value against\nits source.\nCodex\n"
    found = ats_check.short_lines(text, {"name": "Michael Lau", "title": "Student"})
    assert found == ["its source.", "Codex"]


def test_trim_keeps_the_bullet_with_results():
    top, second = PROJ[0], PROJ[1]
    d = _draft([{"entry_id": top, "bullets": [{"text": "t1"}, {"text": "t2"}]},
                {"entry_id": second, "bullets": [{"text": "Reached 86.8% accuracy on 13,611 records."},
                                                 {"text": "Tuned the model with cross-validation."}]}],
               summary="", coursework=())
    trim_once(d, P)
    assert [b["text"] for b in d["sections"][1]["bullets"]] == ["Reached 86.8% accuracy on 13,611 records."]
