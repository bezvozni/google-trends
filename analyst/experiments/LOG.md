# Experiments log

Short entries: date, question, how it was measured, result in 2–3 lines, Ars's decision.
Numbers of bench runs are in `RESULTS.csv`. Keep = Jev `yes` or `adjacent`.
Two «grey» numbers: `grey_share` in `RESULTS.csv` is the share between the cuts that lose at most one
needed and keep at most one unneeded node (fitted per run); «grey zone at 0.55/0.70» below and
`cascade_grey_share` use the fixed analyst thresholds.

## 2026-12-07 — cascade B and the root cloud (study copy, backup 2026-12-07)

- **Question.** Which cloud and thresholds for the embedding cut before Jev.
- **How.** 1000 nodes of 7 old roots labelled by Jev (`eval/old_roots_v1`), bge cosine to the cloud centroid.
- **Result.** Depth-1 cloud: AUC 0.969 vs 0.965 for depth 1-2, grey zone 238 vs 374. Top-related-only
  clouds fail for roots without related edges. Per-root thresholds shrink the grey zone (294 at 1% errors),
  fitted on old roots only. With the depth-1 cloud and 0.55/0.70, Jev in the grey zone (24% of nodes),
  14 of 348 needed nodes are lost below 0.55 — a lower `lo` costs more Jev questions but loses less.
- **Decision.** Cloud = depth 1 (#52, ADR-0014). Thresholds unchanged for now.

## 2026-12-07 — topic description in the Jev question

- **Question.** Does a short description of what the root means fix ambiguous roots?
- **How.** Same Jev question with and without a description; 300 nodes of buy proxy / ugc creator / ugc ads;
  734 queries for «ai video» with description v4 (`eval/ai_video_v1`), $0.014.
- **Result.** «buy proxy»: 60 MTG/Pokémon proxy-card nodes left, real proxy servers stayed. «ugc»: University
  Grants Commission and Roblox left. «ai video» v4: of 335 queries with «ai video» only 2 detectors went to `no`.
- **Decision (Ars).** Descriptions stay general, no word lists: «лучше больше воды, чем потерять младенца».
  v4 approved for «ai video». Implemented in #52.

## 2026-12-07 — local judges instead of Jev

- **Question.** Can a local model on the RTX 4050 (6 GB) + RAM replace Jev?
- **How.** The 300 Jev request bodies of `bench300` sent to a local System One server; GPU+RAM offload.
  Kev-4B/9B: `kev.serve` with layers split by accelerate (`KEV_GPU_GIB`); SemIf on CPU torch.
  Candidate `systemone_http` runs any such server on this bench; weights are not kept.
- **Result.** Kev-4B: 26 of 46 needed found, 1 extra, 4.8 s/query. Kev-9B (111 answered): 8 of 20,
  14 s/query. SemIf: 26 of 46, 5 extra, 7.7 s/query. Jev: about $1.5 for 70k grey nodes.
- **Decision (Ars).** «если долго — не надо»: stopped, weights deleted.

## 2026-12-07 — embedding models

- **Question.** Are newer embedders better than bge-base (2023) for the cut, and for fresh brand names?
- **How.** `bench` candidates `bge`, `qwen3` (0.6B, 4B), `gemma` on both eval sets; fresh names (Sora, Veo,
  Higgsfield, Kling, HeyGen, Runway) placed against the «ai video» centroid.
- **Result.** Old roots: bge AUC 0.969 (grey share 49%), EmbeddingGemma 0.964 (52%), Qwen3-0.6B 0.958,
  Qwen3-4B 0.956 at 30 ms/query. On `ai_video_v1` (no cloud, root text only) Qwen3/Gemma are ahead
  (0.94 vs 0.92). Newer models rank fresh brands higher but also «runway fashion week»; Gemma least so.
- **Decision.** Start «ai video» with bge; re-run `gemma` and `bge` on the first «ai video» eval with a real cloud.

## 2026-12-07 — reuse Jev answers of near neighbours (kNN)

- **Question.** How many Jev questions can a near-identical, already judged query answer?
- **How.** `bench knn` leave-one-out within each root, bge, direct neighbour only.
- **Result.** 0.95: 6% of old-root nodes, 0 errors; 32% of «ai video», 1 error (Jev itself inconsistent on
  two queries at 0.985). 0.90: 21% / 53% but 3 lost. Chaining neighbours into groups drifts (one group of
  466 different queries), so no chains. 111k vectors in float16 ≈ 170 MB: numpy is enough, no sqlite-vec.
- **Decision (Ars).** Do it (#54), threshold 0.95.

## 2026-12-07 — grey-zone lower bound and false «no» (#67)

- **Question.** The first «ai video» run dropped capcut (0.545) and dreamina (0.517) below the lower
  bound 0.55, and Jev said «no» to google flow, nano banana and perchance. Which bound stops losing
  needed queries, and what helps Jev with fresh product names without word lists?
- **How.** bge cosine of `ai_video_v1` (734, Jev v4 labels) to the live «ai video» cloud (root + 44
  depth-1 queries, copy of the base at 16:42). Jev asked 14 nodes with and without the node's place
  (parent and up to 10 sibling queries). Then the whole cascade with both changes on a copy of the live
  base (570 nodes). Paid: $0.0074 in all.
- **Result.**
  - Lower bound on `ai_video_v1`: 0.55 loses 11 of 467 kept, 0.50 loses 5, 0.45 loses 1
    («ugc creator salary in india»), 0.40 loses 0 and sends 18% more nodes to Jev
    (≈ $0.004 per 1000 nodes). On the live copy all 17 `embed_low` nodes were ≥ 0.45.
  - Place in the question, 14 nodes: google flow no→adjacent, perchance no→adjacent, capcut
    adjacent→yes, dreamina yes (0.45→0.83); nano banana stayed no; 9 off-topic nodes stayed no,
    viral tiktok trends went no→adjacent (0.50).
  - Whole cascade on the live copy: capcut, dreamina, perchance back in main; the 0.40–0.55 band
    gave 45 Jev questions, 18 kept (hailuo, what is higgsfield, pika meaning, capcut, dreamina, but
    also «american pika», «pika pika pikachu»). Jev also moved claude ai, google cloud, bytedance,
    gemini/google neon to adjacent. google flow (no, p 0.48) and nano banana (no, 0.82) stayed lower:
    Jev answers them inconsistently. They come back when tier 2 opens.
- **Decision.** Lower bound 0.40; the node's place in the question; answers to the old question are
  asked again; neighbours (#54) pass on only yes/adjacent, a near-duplicate of a «no» is asked (#67). More water, fewer lost queries, as Ars set for «ai video».

## 2026-12-09 — does Google say «pay a person» or «tool»? SERP and CPC (#1, was #79)

- **Question.** Jev with the «ai video» description v6 keeps generators as on-topic. Is there an objective
  signal that a query wants a person (freelancer, editor, agency) rather than a tool?
- **How.** `serp/sample_v1.csv`: 60 queries labelled by hand (22 person, 20 tool, 8 unclear, 10 info;
  17 person queries written for the test, the live tree has few). DataForSEO, US/en/desktop: Google
  organic top 10 (live advanced) for each, Google Ads volume/CPC for all in one task. Each result is
  classed by domain lists and title words (`signals.kind`). Paid: $0.208 of the $1 trial credit.
- **Result.**
  - Share of organic top 10 that sells a person (agencies, studios, Upwork/Fiverr/Clutch):
    AUC 0.95 person > tool. Above 0.2: 16 of 22 person queries, 0 of 20 tools.
  - CPC: AUC 0.96 (person $9–34, tools $0.6–10). Volume is the reverse: tools are 10–1000× bigger.
    Competition index does not separate (0.23).
  - The 6 person queries Google answers with tools or blogs: «ai video editing services», «ai product
    video service», «ai video ads service», «ai ugc ads agency», «ai animation studio», «ai music
    video production». Google has decided these are tool demand; Jev cannot see that.
  - All 8 unclear queries lean to tools («ai ugc ads», «ai video content creator» → generators).
  - No ads at all in 60 pages: DataForSEO's organic endpoint returned no `paid` items, so «number of
    ads» is unusable from it; CPC and top-of-page bid carry that signal.
  - Google hides result domains behind `google.com/goto` redirects; the breadcrumb or site name gives
    the domain back (`signals.site`).
- **Decision.** Pending (Ars).
