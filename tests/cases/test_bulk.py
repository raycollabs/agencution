from __future__ import annotations

import csv
import io
import json
import random
import time
from decimal import Decimal
from pathlib import Path

import pytest

from agencution.boxes import Actor, BoxSpec
from agencution.boxes import controller as controller_module
from agencution.stores import StoreConflictError

SCRIPT = (Path(__file__).parents[2] / "examples/cases/trades.py").read_text(encoding="utf-8")
SPEC = BoxSpec(image="python:3.13.7-slim-bookworm", command=("python", "-c", SCRIPT))
NAMES = ("CL", "NG", "HO", "RB")


def partitions(root, total=100_000, parts=20, bad=25):
    # Sample: Write 100,000 trades in 20 folders. 25 trades have instrument ZZZ. Return the expected totals.
    rng = random.Random(7)
    wrong = set(rng.sample(range(total), bad))
    want = {"rows": total, "accepted": total - bad, "rejected": bad, "quantity": 0, "amount": Decimal(0)}
    folders, size = [], total // parts
    for part in range(parts):
        folder = root / f"p{part + 1:02d}"
        folder.mkdir(parents=True)
        (folder / "instruments.txt").write_text("\n".join(NAMES))
        (folder / "partition.json").write_text(json.dumps({"number": part + 1, "of": parts}))
        with open(folder / "trades.csv", "w", newline="") as handle:
            rows = csv.writer(handle)
            rows.writerow(["id", "instrument", "quantity", "price"])
            for n in range(part * size, (part + 1) * size):
                lots, price = rng.randint(1, 500), Decimal(rng.randint(100, 9999)) / 100
                rows.writerow([f"T-{n}", "ZZZ" if n in wrong else rng.choice(NAMES), lots, price])
                if n not in wrong:
                    want["quantity"] += lots
                    want["amount"] += lots * price
        folders.append(folder)
    return folders, want


def totals(store):
    rows = [f.data for f in store.rows("finding", "desk", data_schema="trading.totals/v1")]
    return {**{k: sum(r[k] for r in rows) for k in ("rows", "accepted", "rejected", "quantity")},
            "amount": sum(Decimal(r["amount"]) for r in rows)}


def ask(c, folder, kind="work"):
    return c.request(tenant="desk", kind=kind, goal="Load " + folder.name, source=folder,
                     actor=Actor("loader"), spec=SPEC, workflow_id="W-LOAD", request_key=folder.name)


class TestBulk:
    def test_control_totals_and_rejects(self, build, make, tmp_path):
        # Sample: Load 100,000 trades in 20 boxes. Check count, quantity, amount, 99,975 files rows and 25 rejects.
        folders, want = partitions(tmp_path / "parts")
        c = build(make("postgres"))
        for folder in folders:
            ask(c, folder)
        assert list(c.run_all(6).values()) == ["DESTROYED"] * 20
        assert totals(c.store) == want
        ids = {"accepted.csv": [], "rejects.csv": []}
        for a in c.store.rows("artifact", "desk"):
            if a.path in ids:
                text = c.artifacts.get("desk", a.digest).decode()
                ids[a.path] += [row[0] for row in csv.reader(io.StringIO(text))]
        assert len(ids["accepted.csv"]) == len(set(ids["accepted.csv"])) == 99_975
        assert len(ids["rejects.csv"]) == 25 and c.runtime.names() == []

    def test_crash_no_duplicate(self, build, make, tmp_path):
        # Sample: Stop after the commit of box 1. Recover, then submit again. Check one receipt and equal totals.
        (folder,), want = partitions(tmp_path / "parts", 1000, 1, 5)
        c = build(make("postgres"), lease_seconds=0.2)
        row, real = ask(c, folder), controller_module.submit
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(controller_module, "submit",
                          lambda *a: (real(*a), (_ for _ in ()).throw(SystemExit()))[0])
            with pytest.raises(SystemExit):
                c.execute(c.claim())
        real(c.store, c.artifacts, row, c._folder("desk", row.id) / "out")
        time.sleep(0.3)
        assert c.recover() == {row.id: "DESTROYED"}
        assert len(c.store.rows("submission", "desk")) == 1 and totals(c.store) == want

    def test_next_partition(self, build, tmp_path):
        # Sample: Load partitions 1 to 3 of 5 and stop. A new controller reads next action 4. Equal totals at the end.
        folders, want = partitions(tmp_path / "parts", 500, 5, 5)
        c = build()
        for folder in folders[:3]:
            ask(c, folder)
            c.run_all(1)
        two = build(c.store)
        last = c.store.rows("continuation", "desk", workflow_id="W-LOAD", newest=True, limit=1)[0]
        assert last.next_action == "4"
        for folder in folders[int(last.next_action) - 1:]:
            ask(two, folder)
        two.run_all(2)
        assert totals(c.store) == want

    def test_large_batch_needs_approval(self, build, tmp_path):
        # Sample: Kind large.batch is not automatic. Check no totals before approval of the exact digest.
        (folder,), want = partitions(tmp_path / "parts", 100, 1, 5)
        c = build()
        row = ask(c, folder, "large.batch")
        assert c.run_all() == {} and c.store.rows("finding", "desk") == []
        priya = Actor("priya", frozenset({"operator"}), person=True)
        with pytest.raises(StoreConflictError):
            c.approve("desk", row.id, "1" * 64, priya, "Yes")
        c.approve("desk", row.id, c.request_digest(row), priya, "Totals agree")
        c.run_all()
        assert totals(c.store) == want
