from __future__ import annotations

from pathlib import Path

import pytest

from agencution.boxes import Actor, BoxSpec

SCRIPT = (Path(__file__).parents[2] / "examples/cases/career.py").read_text(encoding="utf-8")
PHONE = "+1 555 010 4477"
CVS = {
    "one.txt": f"Alex Sample\nPhone: {PHONE}\nRole: Data Engineer at Northwind, 2015 to 2018",
    "two.txt": "Role: Platform Architect at Contoso, 2019 to present",
    "three.txt": "Role: data engineer at NORTHWIND, 2015 to 2018\nDegree: BSc Physics, Lake University, 2011",
    "four.txt": "Summary\nRole: Platform Architect at Contoso, 2020 to present",
    "five.txt": "Degree: BSc Physics, Lake University, 2011",
}


@pytest.fixture(params=["filesystem", "sqlite", "postgres"])
def career(request, build, make, tmp_path):
    # Sample: Run the career box on 5 invented CVs in each store.
    folder = tmp_path / "cvs"
    folder.mkdir()
    for name, text in CVS.items():
        (folder / name).write_text(text, encoding="utf-8")
    c = build(make(request.param))
    row = c.request(tenant="me", kind="work", goal="Build my profile", source=folder,
                    actor=Actor("me"), spec=BoxSpec(
                        image="python:3.13.7-slim-bookworm", command=("python", "-c", SCRIPT)))
    assert c.run_all() == {row.id: "DESTROYED"}
    return c


class TestCareer:
    def test_cited_profile(self, career):
        # Sample: Read the degree. Check two sources and that each cited line holds the text.
        store = career.store
        files = {a.id: a for a in store.rows("artifact", "me")}
        degree = next(f for f in store.rows("finding", "me") if f.data_schema == "career.degree/v1")
        sources = store.rows("evidence", "me", finding_id=degree.id)
        assert degree.kind == "FACT" and {files[s.artifact_id].path for s in sources} == {"three.txt", "five.txt"}
        for f in store.rows("finding", "me"):
            held = store.rows("evidence", "me", finding_id=f.id)
            assert held
            for s in held:
                text = career.artifacts.get("me", files[s.artifact_id].digest).decode()
                assert f.title.removeprefix("Conflict: ").casefold() in \
                    text.splitlines()[s.locator["line"] - 1].casefold()

    def test_conflicting_dates(self, career):
        # Sample: Two CVs give 2019 and 2020. Check one PROPOSED question with both versions.
        found = [f for f in career.store.rows("finding", "me") if f.kind == "QUESTION"]
        assert len(found) == 1 and found[0].status == "PROPOSED"
        assert {v["start"] for v in found[0].data["versions"]} == {"2019", "2020"}

    def test_private_data_stays_local(self, career):
        # Sample: Look for the phone number in findings and events. Check none. A normal search hides the profile.
        store = career.store
        text = repr(store.rows("finding", "me")) + repr(store.rows("execution_event", "me"))
        assert "555 010" not in text and store.search("me", "Physics") == []
        assert len(store.search("me", "Physics", sensitivities=("RESTRICTED",))) == 1

    def test_box_is_gone(self, career):
        # Sample: Check no container and no staging folder. The profile stays readable.
        assert career.runtime.names() == [] and list(career.staging.iterdir()) == []
        assert career.store.rows("finding", "me")
