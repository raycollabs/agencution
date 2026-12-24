"""Sample: Read 5 invented CVs in /in. Write roles, degrees and one date conflict with file and line."""
import json
import re
from pathlib import Path

ROLE = re.compile(r"^Role: (?P<title>.+?) at (?P<company>.+?), (?P<start>\d{4}) to (?P<end>\d{4}|present)$")
DEGREE = re.compile(r"^Degree: (?P<degree>.+?), (?P<school>.+?), (?P<year>\d{4})$")


def main(source=Path("/in"), target=Path("/out")):
    # Sample: two.txt says 2019 and four.txt says 2020 for one role. Write one QUESTION with both sources.
    held = {}
    for path in sorted(source.glob("*.txt")):
        (target / path.name).write_bytes(path.read_bytes())
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for kind, pattern in (("role", ROLE), ("degree", DEGREE)):
                if match := pattern.match(line.strip()):
                    data = match.groupdict()
                    key = (kind, *(data[n].casefold() for n in (
                        ("title", "company") if kind == "role" else ("degree", "school"))))
                    held.setdefault(key, []).append(
                        (data, {"file": path.name, "locator": {"line": number}}))
    findings = []
    for number, (key, items) in enumerate(sorted(held.items()), 1):
        versions = [item[0] for item in items]
        plain = [{k: v.casefold() for k, v in version.items()} for version in versions]
        same = all(v == plain[0] for v in plain)
        name = versions[0].get("title") or versions[0]["degree"]
        findings.append({
            "key": str(number), "kind": "FACT" if same else "QUESTION",
            "title": name if same else "Conflict: " + name,
            "statement": "; ".join(sorted({", ".join(v.values()) for v in versions})),
            "data": versions[0] if same else {"versions": versions},
            "data_schema": f"career.{key[0]}/v1", "tags": ["career", key[0]],
            "sensitivity": "RESTRICTED", "evidence": [item[1] for item in items]})
    with open(target / "manifest.json", "w", encoding="utf-8") as handle:
        json.dump({"findings": findings}, handle)
    print(len(findings), "findings")


if __name__ == "__main__":
    main()
