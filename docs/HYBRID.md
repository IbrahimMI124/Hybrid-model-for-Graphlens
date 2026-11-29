# Candidate-level ComplEx and AnyBURL fusion

GraphLens compares a dense embedding model and a sparse rule model on the same
masked knowledge-graph queries. In the original CoDEx-S study, AnyBURL
generated the correct candidate on 99.78% of queries and reached 34.08%
filtered Hits@1. The validation-trained selectors selected one backend per
query. Both recorded 22.98% train-only top accuracy, with paired intervals
against the selected ComplEx checkpoint that included zero. Candidate fusion
can change the order of every entity and promote a candidate below both
original leaders. The original selector methods and historical results are
preserved. [Baseline report](../artifacts/next-phase/report.md) ·
[Answer-blind closeout](../artifacts/answer-blind-closeout/report.md)

## Scores and training

Each scorer accepts a masked `ModelQuery`. It uses exactly the original
training vocabulary as its candidate universe. PyKEEN supplies every ComplEx
score. PyClause supplies its native maxplus order, adjusted leading rule
scores, and candidate-to-rule links. The adapter checks that the leading rule
matches the native scalar, preserves the native entity order, disables pruning,
and compares the declared limit with a larger limit on masked validation
probes. Duplicate, unknown, or nonfinite scores fail alignment. Uncertified
symbolic inputs are excluded from benchmark mode. Optional development runs
with these inputs carry a censored metric status.

- **Weighted scores.** `alpha * neural + (1 - alpha) * rule`. ComplEx uses
  per-query min–max scaling. AnyBURL uses its native nonnegative score divided
  by the query maximum, anchored at zero for unsupported candidates. Constant
  neural vectors have zero scaled spread. A query with zero symbolic support
  retains the neural score order.
- **Reciprocal rank fusion.** `alpha / (k + neural_rank) + (1 - alpha) / (k + native_rank)`.
  The symbolic term is zero when a candidate has no native rank. ComplEx ranks
  use average-score ties, while AnyBURL retains native maxplus order. A query
  with no symbolic candidates uses the neural term alone.
- **Linear reranking.** The score is `w · (x / scale)` with feature scales and
  coefficients fitted on validation. It minimizes an L2-regularized
  pairwise logistic loss `log(1 + exp(-(s_positive - s_other)))`. Each masked
  query contributes equal total weight. Candidate pools combine the two
  masked top lists and reproducibly sampled vocabulary entities. All
  validation positives for that query and known training answers are excluded
  from the comparison pool after scoring features. Other entities are
  unobserved competitors. The model scores the full vocabulary at inference.

The learned features include neural raw and normalized scores, reciprocal
rank and margin, symbolic scalar, rank, margin and support, and per-family rule
counts and leading-rule confidence, support and body length. General rules,
conditional constant-bearing rules, and priors have separate features.
Candidate degree and directional relation-side frequency are computed on the
active training graph. Query-level symmetry, inversion, subsumption,
composition, direction, degree, frequency, cardinality, training answer
multiplicity, and competition interact with candidate scores or ranks. An
indicator records composition availability. Witnesses are requested after
scoring for selected cases and checked against the active training graph.

Validation folds are connected components of masked head and tail queries
linked by their source facts. Repeated masks and both directions of a fact
stay in one fold. Verified validation negatives also link groups when E is
enabled. One grouped fold with both classes is reserved for calibration.
The remaining folds select alpha, rank offset and L2 strength by grouped
out-of-fold train-only top accuracy against the set of validation positives.
The winning method and the best model of each method are locked. Ties across
methods favor the predeclared order weighted, rank, then learned. Both
historical selector specifications are refitted on matching validation
predictions for new cohorts, using the ranking folds and the same estimator
and features as the original study.

Raw fusion scores are uncalibrated. The evaluator applies held-out filtering
after scoring and uses average-score ties for dense rankings. Displayed
answers use lexical entity-ID order for equal scores. Train-only accuracy
excludes active training positives only and records the actual top answer.
Report the full test set and the subset absent from validation. CoDEx-S test
results remain exploratory because the earlier study examined this split
extensively.

## Reuse and execution

Use the Python, PyKEEN, Java, and PyClause environment in
[INSTALL.md](INSTALL.md). Run from the repository root.

```bash
python -m kgc hybrid plan --config configs/hybrid_reference.json
python -m kgc hybrid fit --config configs/hybrid_reference.json --output runs/hybrid/original
python -m kgc hybrid evaluate --config configs/hybrid_reference.json --output runs/hybrid/original
python -m kgc hybrid predict --config configs/hybrid_reference.json --output runs/hybrid/original \
  --known Q142 --relation P27 --direction head --top 5
```

The reference configuration records the validation-selected seed-2 checkpoint
and original 60-second catalog hashes. A successful run needs the actual
`best.pt`, accompanying `curve.json`, `rules-60`, and its `training.json`.
The source contains checkpoint and catalog manifests, top predictions,
query outcomes and historical selector choices. Exact full candidate vectors
and complete uniform attribution require the original model artifacts. The
private Hugging Face output volumes documented in
[HUGGINGFACE_JOBS.md](HUGGINGFACE_JOBS.md) and the original local run directories
are potential recovery sources. Match bytes, graph ID maps and split
provenance before reusing them. The model loaders also accept legacy
`model.pt` with `training.json` via `complex.format: "legacy"`.

If the exact assets are unavailable, keep the historical replay blocked. The
existing [next-phase commands](NEXT_PHASE.md) document regeneration under
explicit compute authorization. A new mining run is a new realization.
Evaluate its standalone models, selectors and hybrid together with new
checksums. Apply the same principle to missing Phase 5 and replication cells.

`fit` commits only validation choices to `hybrid-lock.json` and groups all
calibration data before evaluation. `evaluate` requires the existing lock,
verifies official data provenance and artifact hashes, and checks graph
hygiene before requesting test scores. SQLite stores raw predictions keyed by
masked query and base-model identity. Interrupted inference can resume with
those entries. A completed evaluation verifies hashes before reusing saved
results. Raw scores and calibrated probabilities occupy separate fields.
Development mode permits an explicit fact prefix and is labeled separately.

## A–F

| Experiment | Hybrid outputs |
| --- | --- |
| A · Rule coverage and evidence | Paired outcomes by coverage, strong/weak evidence, rule family, and correct-answer generation. Truth-dependent evidence appears in the evaluated reports. |
| B · Graph sparsity and connectivity | An active-graph ComplEx checkpoint, fresh or frozen rule application, and either active-graph validation fitting or original frozen hybrid parameters. |
| C · Relation patterns | Counts, conditional effects, and empirical graph patterns using the existing train-only diagnostics. Composition skips remain visible. |
| D · Rule complexity | General caps 1–3, constants alone, general alone, and their combinations. Physical subsets preserve the same constant-bearing lines across caps. The neural checkpoint and hybrid parameters stay fixed within a length contrast. |
| E · Hard negatives and graph noise | Mean head/tail fusion score per triple, validation-fitted logistic calibration and balanced-accuracy threshold, and paired-cohort hard-negative metrics. Native AnyBURL uses its existing tail-query scoring and abstention rule. The historical noise audit remains in force. |
| F · Error complementarity | Eight three-model success patterns for filtered and train-only Hits@1, recoveries, overrides, net gains/losses, diagnostic oracle coverage, and case contributions. |

For B, clone the configuration **file** for each cohort cell. Set
`experiments` to `"B"`, use the cell's compatible checkpoint and catalog,
and set `intervention` to the saved removal declaration and condition. For
the first 90% matrix use
[`configs/phase5_sparsity_plan.json`](../configs/phase5_sparsity_plan.json)
and its `original`, `random_global`, `random_relation_stratified`,
`targeted_local`, and `targeted_relation_matched_control` masks. For the
independent draws use their `replication-protocol.json` files under
[removal-replication](../artifacts/removal-replication). The masks are hash
checked and the official benchmark filters retain original training positives.
Use `anyburl.policy: "frozen"` with an original-graph catalog or `"fresh"`
with an active-graph catalog and matching mining metadata. Creating a
`frozen_hybrid` object with `lock` and `sha256` reuses the locked fusion
parameters. Leaving that key absent fits the specified cell on validation.

For D, use `experiments: "D"`, the matching original graph and ComplEx
checkpoint, and each recovered original or independently mined source
catalog. Set `anyburl.subset` to `general_le1` through `general_le3`,
`fixed_constants_general_le1` through `fixed_constants_general_le3`,
`general`, `constants`, `constants_general`, or `all`. Point each variant
at the same preselected `frozen_hybrid` lock within its contrast. Only the
symbolic subset changes within that contrast.

The report command accepts a JSON manifest listing `cells` with `name`,
`output`, optional `config`, and optional `draw` and `miner` identifiers.
A B or D contrast lists its `experiment`, `name`, and cell names under
`treatment` and `control`. Set `mining` to `"independent"` for independently
mined graph arms or `"fixed"` for shared catalogs. Use one row per
draw/ComplEx-seed/miner cell. The report verifies query identities, an
appropriate cohort grid and matching B/D inputs, clusters head/tail by fact,
and resamples the declared sources of variability. B also reports differences
in degradation relative to each standalone. Individual D catalog effects and
their combined interval can be retained by declaring the independent catalogs
as draws with shared within-catalog subsets.

```bash
python -m kgc hybrid report --manifest runs/hybrid/study.json --output runs/hybrid/report
```

## Verification and scope

A bounded smoke can verify local dependencies, score alignment, serialization,
and the complete workflow. It uses one CPU thread, one ComplEx epoch, two
seconds of AnyBURL mining, and 24 validation and 24 test facts.

```bash
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 JAVA_TOOL_OPTIONS=-XX:ActiveProcessorCount=1 \
  python -m scripts.smoke_hybrid --jar vendor/AnyBURL-23-1x.jar --output runs/hybrid-smoke
```

The historical A–F results remain in the existing artifacts. The [hybrid verification record](../artifacts/hybrid/verification.json) documents
117 passing tests, 38 passing subtests, an end-to-end development run,
and bounded B and D checks. Full hybrid
benchmark results require matching checkpoints, catalogs and an appropriate
compute budget. The older 70% and 50% retention sweeps remain pending. The
noise audit rejected 17 of 18 CoDEx-S proposals for held-out collisions, and
all proposed noise variants remain untrained. [Status](STATUS.md) ·
[Noise audit](../artifacts/closeout/noise-design-audit.csv)
