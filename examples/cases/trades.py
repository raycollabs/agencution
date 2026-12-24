"""Sample: Read partition 7 with 5,000 trades. Write accepted.csv, rejects.csv and the control totals."""
import csv
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path


def main(source=Path("/in"), target=Path("/out")):
    # Sample: Trade T-9 has instrument ZZZ. Write it to rejects.csv with reason UNKNOWN_INSTRUMENT.
    known = set((source / "instruments.txt").read_text(encoding="utf-8").split())
    partition = json.loads((source / "partition.json").read_text(encoding="utf-8"))
    seen, count, rejects, quantity, amount = set(), 0, 0, 0, Decimal(0)
    with (open(source / "trades.csv", newline="", encoding="utf-8") as rows,
          open(target / "accepted.csv", "w", newline="", encoding="utf-8") as good,
          open(target / "rejects.csv", "w", newline="", encoding="utf-8") as bad):
        accepted, refused = csv.writer(good), csv.writer(bad)
        for row in csv.DictReader(rows):
            count += 1
            reason = None
            try:
                lots, price = int(row["quantity"]), Decimal(row["price"])
                if lots <= 0 or not price.is_finite() or price < 0:
                    reason = "BAD_NUMBER"
            except (ValueError, InvalidOperation):
                reason = "BAD_NUMBER"
            if row["instrument"] not in known:
                reason = "UNKNOWN_INSTRUMENT"
            elif row["id"] in seen:
                reason = "REPEATED_ID"
            seen.add(row["id"])
            if reason:
                rejects += 1
                refused.writerow([row["id"], reason])
            else:
                quantity += lots
                amount += lots * price
                accepted.writerow([row["id"], row["instrument"], lots, price])
    data = {"partition": partition["number"], "rows": count, "accepted": count - rejects,
            "rejected": rejects, "quantity": quantity, "amount": str(amount)}
    findings = [{"key": "totals", "kind": "METRIC", "title": f"Totals of partition {partition['number']}",
                 "statement": f"{count - rejects} accepted and {rejects} rejected of {count} trades.",
                 "data": data, "data_schema": "trading.totals/v1", "tags": ["trading", "totals"],
                 "evidence": [{"file": "accepted.csv"}, {"file": "rejects.csv"}]}]
    if rejects:
        findings.append({"key": "rejects", "kind": "DEFECT", "title": "Trades were rejected",
                         "statement": f"{rejects} trades need a correction.", "data": {"count": rejects},
                         "data_schema": "trading.reject/v1", "tags": ["trading", "reject"],
                         "evidence": [{"file": "rejects.csv"}]})
    done = list(range(1, partition["number"] + 1))
    rest = list(range(partition["number"] + 1, partition["of"] + 1))
    plan = {"done": [str(n) for n in done], "remaining": [str(n) for n in rest],
            "next_action": str(rest[0]) if rest else None}
    with open(target / "manifest.json", "w", encoding="utf-8") as handle:
        json.dump({"findings": findings, "continuation": plan}, handle)


if __name__ == "__main__":
    main()
