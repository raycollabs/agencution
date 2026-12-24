"""Sample: Join positions.parquet, prices.parquet and notes.pdf of one desk. Write one report with sources."""
import json
from decimal import Decimal
from pathlib import Path

import pyarrow.parquet as parquet
from pypdf import PdfReader


def main(source=Path("/in"), target=Path("/out")):
    # Sample: CL has 100 lots at 70.50 USD. NG has no price. Report INCOMPLETE and 7050.00 USD for CL only.
    positions = parquet.read_table(source / "positions.parquet").to_pylist()
    prices = {r["instrument"]: Decimal(r["price"]) for r in parquet.read_table(source / "prices.parquet").to_pylist()}
    held = {}
    for row in positions:
        held[row["instrument"]] = held.get(row["instrument"], 0) + row["quantity"]
    lines, missing, findings = [], [], []
    for name, quantity in sorted(held.items()):
        value = prices[name] * quantity if name in prices else None
        lines.append({"instrument": name, "quantity": quantity, "value_usd": None if value is None else str(value)})
        if value is None:
            missing.append(name)
    state = "INCOMPLETE" if missing else "COMPLETE"
    known = sum((Decimal(x["value_usd"]) for x in lines if x["value_usd"] is not None), Decimal(0))
    report = {"state": state, "missing_prices": missing, "lines": lines,
              "total_usd": None if missing else str(known)}
    for name in ("positions.parquet", "prices.parquet", "notes.pdf"):
        (target / name).write_bytes((source / name).read_bytes())
    (target / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    findings.append({"key": "report", "kind": "METRIC", "title": "Desk value " + state,
                     "statement": f"{len(lines)} instruments. Missing prices: {', '.join(missing) or 'none'}.",
                     "data": report, "data_schema": "lake.report/v1", "tags": ["report", state.lower()],
                     "evidence": [{"file": "positions.parquet"}, {"file": "prices.parquet"}, {"file": "report.json"}]})
    for number, page in enumerate(PdfReader(source / "notes.pdf").pages, 1):
        for line, text in enumerate(filter(str.strip, (page.extract_text() or "").splitlines()), 1):
            findings.append({"key": f"note-{number}-{line}", "kind": "FACT", "title": "Desk note",
                             "statement": text.strip()[:4000], "data": {}, "data_schema": "lake.note/v1",
                             "tags": ["note"], "evidence": [{"file": "notes.pdf", "locator": {"page": number, "line": line}}]})
    with open(target / "manifest.json", "w", encoding="utf-8") as handle:
        json.dump({"findings": findings}, handle)


if __name__ == "__main__":
    main()
