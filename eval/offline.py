"""Run the 25 sample messages through the pure decision core (rules extractor, in-memory data).
No DB, no HTTP, no LLM: `python -m eval.offline` from the repo root."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.decide import Message, Policy  # noqa: E402
from app.core.memrepo import MemoryRepo  # noqa: E402
from app.core.pipeline import run  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def accepted(expected: dict) -> list[tuple[str, int]]:
    return [(expected["outcome"], expected["amount"])] + [(a["outcome"], a["amount"])
                                                           for a in expected.get("also_acceptable", [])]


def main(verbose: bool = True) -> int:
    repo = MemoryRepo(os.path.join(ROOT, "data"))
    msgs = json.load(open(os.path.join(ROOT, "data", "messages.json")))
    seen: dict[str, tuple] = {}
    ok = 0
    for i, m in enumerate(msgs, 1):
        if m["message_id"] in seen:  # vendor retry: replay
            ext, dec, reply = seen[m["message_id"]]
        else:
            msg = Message(m["message_id"], m["rider_id"], m["text"], datetime.fromisoformat(m["received_at"]))
            ext, dec, reply = run(msg, repo, Policy())
            repo.record(msg.rider_id, msg.received_ist_date, dec)
            seen[m["message_id"]] = (ext, dec, reply)
        good = (dec.outcome, dec.amount) in accepted(m["expected"])
        ok += good
        if verbose:
            print(f"{'OK ' if good else 'BAD'} #{i:02d} {m['rider_id']} exp={m['expected']['outcome']}/"
                  f"{m['expected']['amount']} got={dec.outcome}/{dec.amount} intent={ext.intent} "
                  f"dates={[d.isoformat() for d in ext.dates]} reasons={dec.reasons}")
            print(f"      reply: {reply}")
            if dec.ops_flags:
                print(f"      flags: {dec.ops_flags}")
    print(f"\nscore {ok}/{len(msgs)}")
    return 0 if ok == len(msgs) else 1


if __name__ == "__main__":
    sys.exit(main())
