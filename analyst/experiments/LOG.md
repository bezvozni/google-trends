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
