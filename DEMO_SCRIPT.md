# RelayMesh — 3-Minute Winning Demo Video Script (180s)

> **Recording Setup**: Open `http://127.0.0.1:8765` in 1920×1080 dark browser window.  
> **Optional Pro Move**: Connect your free Meko Cloud key in `⚙ Connect Meko / LLM` first so the top-right pill glows cyan **`Meko Cloud Live`**.

---

## [0:00 – 0:25] Hook & The Pain (Hero Screen)
* **On Screen**: Show the RelayMesh header & Hero banner: *"One Agent Learns. Every Agent Remembers."*
* **Narration**:
  > "Modern engineering teams run Claude Code, Cursor, Gemini, and Codex side by side — yet every time you switch tools, your AI starts completely amnesiac. Yesterday Claude fixed a YugabyteDB serialization conflict that caused duplicate debits. Today, Cursor opens a fresh window, stuffs 14,000 tokens of docs into its prompt, and still ships the exact same bug. Meet **RelayMesh** — a governed cross-agent shared memory studio built natively on **YugabyteDB Meko**."

## [0:25 – 0:55] Moment #1: 15-Second Split-Screen Battle
* **Action**: Click **`⚡ Watch 15s Amnesia vs Meko Battle`**. Let left screen shake red (`16,800 tok · 💥 REPEAT PRODUCTION BUG`) while right screen executes live Meko MCP calls (`context_search` → `memory_promote` → `artifact_put`).
* **Narration**:
  > "Watch this live split-screen battle. On the left, siloed agents burn over 16,000 tokens and still repeat our INC-412 duplicate debit outage. On the right, Claude promotes the verified fix into our shared Meko Datapack. Cursor, Gemini Reviewer, and Codex pull only the exact invariant via Meko hybrid search — cutting tokens by over 90% with zero repeat bugs."

## [0:55 – 1:30] Moment #2: Meko PR Guard (Production Value)
* **Action**: Click **`🛡 Meko PR Guard [2]`** → Click **`🔥 PR #419: YSQL 40001 Bug`**. Point to `⛔ MERGE BLOCKED BY MEKO GUARD`, the line-level Meko memory citation, and the auto-generated Safe Patch.
* **Narration**:
  > "RelayMesh isn't just a dashboard — it guards real code before merge. When Cursor submits PR #419, Meko PR Guard queries our shared Datapack and immediately blocks the merge: catching `yb_read_from_followers = on` on a wallet balance check, missing `idempotency_key`, and leaked `Authorization` headers — citing the exact memory Claude wrote yesterday and generating a compliant Safe Patch. Teams can drop this straight into GitHub Actions with `relaymesh_cli.py guard`."

## [1:30 – 2:00] Moment #3: Interactive Memory Brain & Context Gap Self-Healing
* **Action**: Press **`1`**, scroll to **Interactive Collective Memory Brain**. Click a pulsing red **`! GAP`** node → click **`✨ Heal Gap Live & Turn Node Emerald`**!
* **Narration**:
  > "Here is our live Collective Memory Brain. Green nodes are promoted shared knowledge; purple nodes are private agent memories; and pulsing red nodes are Meko Context Gaps — questions where an agent scored below 0.75. Watch what happens when an engineer teaches this gRPC mTLS gap once: RelayMesh writes `memory_add`, runs `memory_promote`, re-verifies retrieval live, and turns the pulsing red alert into glowing emerald shared knowledge for every agent."

## [2:00 – 2:30] Moment #4: 12-Task A/B Benchmark & Multi-Model ROI
* **Action**: Press **`3`** → click **`▶ Run Live 12-Task Benchmark`**. Show the SVG grouped bar chart and the 3-model monthly ROI cards.
* **Narration**:
  > "For Theme #8 — Do More with Fewer Tokens — we built a live 12-task cross-agent benchmark across 8 engineering domains. Compared to naive context stuffing, RelayMesh + Meko cuts prompt tokens by **95%** (81% under Meko's official efficiency formula), hits **100% Recall@3** in ~60 milliseconds, drops repeat-error rate from **75% to 0%**, and saves an engineering team **$1,700 to $5,100 per month**."

## [2:30 – 3:00] Moment #5: 2-Min Trace, Conflict Supersede & Live MCP Wire
* **Action**: Press **`5`** to flash the **2-Min Decision Trace** + **Live MCP Wire Inspector** raw JSON-RPC 2.0 frames. Press **`6`** → click **`Try Contradictory Policy`** to flash **Conflict Detection & Supersede**. End on **`🎬 Pitch Deck`** or Hero.
* **Narration**:
  > "Every decision is auditable in under two minutes with full step timings, evidence snippets, and live JSON-RPC 2.0 MCP wire frames. And in Governance, if an agent proposes a contradictory policy like enabling HS256, RelayMesh catches the conflict before it poisons shared memory and lets reviewers cleanly supersede outdated rules. One Agent Learns. Every Agent Remembers. Built on YugabyteDB Meko."
