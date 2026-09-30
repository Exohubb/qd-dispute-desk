# AI session logs

I built this with Kiro (an AI IDE, running Claude) in one long session. Kiro's chat export wasn't available in the version I used, so there's no raw export here. The session was also compacted automatically partway through when the context filled up, so parts of the earliest history only survive in condensed form.

How I used the AI:
- **Planning:** had it read the whole brief, policy, data and sandbox docs and propose a plan. I reviewed it and made the open decisions: Gemini as the LLM provider, reply language, ops page, unit tests.
- **Investigation before code:** had it profile the exports (UTC vs IST days, metre distances, malformed rider IDs, duplicate rows, half-up rounding) and probe the PaySwift sandbox as a black box (503s, 504s that had actually paid, slow 201s, 409 on key reuse, account-wide 429 blocks). It also measured Gemini model latency, which is why `gemini-3.5-flash-lite` was chosen.
- **Design choice I held it to:** the LLM only extracts structured facts from the message; deterministic code decides outcomes and amounts.
- **Implementation and verification:** directed the build and had every step verified by running it: unit tests, offline eval, end-to-end eval on a clean `docker compose up`, concurrent replay of every message, a PaySwift fault/stress test, and 16 extra unseen messages (which found two bugs, both fixed).
- **Review:** asked for a pre-push audit (secrets, `.env.example` completeness, README against the brief) and a study guide so I can explain every part myself.
