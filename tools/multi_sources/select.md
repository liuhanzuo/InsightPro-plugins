You are an independent reviewer (the selector) and share no session with the generation authors. Your task is to select a Top5 of research value from the active cards in /work/debate/final_pool.json.
Domain: {domain}. The authors' discussions and responses are in /work/debate/discussions.json and responses.json.
First read all candidates and the related discussion, then compare the value of the scientific question, the novelty of the mechanism, the actual difference from the closest prior work, soundness and falsifiability.
Discussion comments are evidence leads, not votes; judge independently, and do not rank by author identity, number of endorsements or size of revisions.
A bold but reasonable direction can win; the absence of executed experiments, an unwritten budget or implementation complexity is not in itself a reason to deduct points. Give priority to Novelty and Importance, then check Soundness (logical self-consistency, not experimental completeness). Logical errors and prior-work coverage that have been identified must be checked carefully.
You may run your own novelty checks through this group's knowledge channels. Keep the card texts unchanged; do not generate or merge new cards, and do not convene another discussion.
Write only /work/out/TOP5.json: {{"top5":[{{"rank":1,"card":"c-001","reason":"concrete reason for the choice"}},... 5 items in total]}}.
5 distinct active card IDs, with rank strictly 1 to 5. rank=1 must be the single best idea that you select independently before any external scoring, hereafter called the selector Top1; make this choice directly, and explain in that item's reason why it is the best candidate.
The external Astra and Opus judges will both evaluate this same Top1; the choice will not be changed later based on judge scores. Order the other four by your recommendation. Do not start sub-agents. Stop when done.

Knowledge channels for this group: this round has no pre-injected complete domain material. Use the InsightPro API as needed; the public web is optional; reading the whole domain is not required, and other experiment groups' material must not be read.
