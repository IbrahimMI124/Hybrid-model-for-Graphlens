# Full-test Hybrid Experiment A — 2026-12-01

This is a newly executed, validation-locked candidate-fusion comparison, distinct from the master notebook's embedded DEMO/SMOKE output.

## Protocol

- Dataset: official CoDEx-S, 1,828 test facts and 3,656 head/tail directional queries.
- Implementation: `https://github.com/Md-Maroof-Hasan/Hybrid-model-for-Graphlens.git` at revision `91f99c6dfb9fb43fa2aad6614e922e9c73934131`.
- ComplEx: validation-selected seed-2 checkpoint, SHA-256 `a5fddbf3862448b649dce7207805dd9e34cd0e8c33bf355e98b592dd122be694`.
- AnyBURL: original 60-second catalog, SHA-256 `073ef276d54f185f2c9001cc4c4c368616f86d9d0f7b7d8edac07f2d27bff362`.
- Hybrid selection: grouped validation over 1,984 distinct masked query inputs, with no test outcomes used in selection. Weighted fusion and the learned reranker tied at 853/1,984 (42.99%) validation top accuracy; the predefined tie rule chose weighted fusion. Its alpha is 0.75 for per-query normalized ComplEx scores and 0.25 for normalized AnyBURL scores.
- Only Experiment A was requested from the hybrid workflow. No base-model retraining was performed.
- The checkpoint and rule catalog are large local assets excluded from this repository. Their hashes identify the exact inputs used.

## Filtered full-test ranking

| Model | Hits@1 | Correct at rank 1 | Hits@10 | Exact MRR |
| --- | ---: | ---: | ---: | ---: |
| ComplEx seed 2 | 35.56% | 1,300/3,656 | 64.06% | 0.4528 |
| AnyBURL all rules | 34.08% | 1,246/3,656 | 62.47% | unavailable |
| Selected Hybrid, weighted | 36.49% | 1,334/3,656 | 65.43% | 0.4635 |

The selected Hybrid exceeds ComplEx by 34 net Hits@1 successes (+0.93 percentage points; paired 95% fact-bootstrap interval +0.11 to +1.78 points). It gains 132 queries and loses 98 relative to ComplEx. It exceeds AnyBURL by 88 net successes (+2.41 points; interval +1.48 to +3.37 points), gaining 211 and losing 123.

Unselected test alternatives: reciprocal rank fusion 36.57% (1,337/3,656); learned reranker 36.43% (1,332/3,656). Their test scores must not replace the validation-selected method.

## Experiment A evidence groups

Here `strong` means at least one returned candidate has rule evidence with raw confidence >= 0.5 and support >= 5. It is not necessarily direct support for the correct answer.

| Group | Queries | ComplEx Hits@1 | AnyBURL Hits@1 | Selected Hybrid Hits@1 |
| --- | ---: | ---: | ---: | ---: |
| No candidates | 4 | 0/4 | 0/4 | 0/4 |
| Weak | 459 | 102/459 (22.22%) | 98/459 (21.35%) | 103/459 (22.44%) |
| Strong | 3,193 | 1,198/3,193 (37.52%) | 1,148/3,193 (35.95%) | 1,231/3,193 (38.55%) |

AnyBURL coverage is 3,652/3,656; correct-answer generation is 3,648/3,656. Group differences are descriptive and do not isolate a causal effect of rule strength.

## Answer-blind first suggestions

With only training positives filtered, first-answer accuracy is ComplEx 829/3,656 (22.68%), AnyBURL 782/3,656 (21.39%), and selected Hybrid 818/3,656 (22.37%). The Hybrid is 11 net successes below ComplEx on this different endpoint (-0.30 points; paired interval -1.01 to +0.36 points). The filtered Hits@1 improvement therefore does not establish an improvement in deployment-style first suggestions.

## Scope and files

This is one ComplEx seed and one fixed rule catalog on the repeatedly studied CoDEx-S benchmark. It is exploratory. AnyBURL's exact full-vocabulary MRR remains unavailable. The results are tied to `config.json`, `hybrid-lock.json`, `hybrid-results.json`, and `hybrid-queries.json.gz` in this folder. `hybrid-results.json` records artifact hashes and split provenance; the stored artifact and lock hashes were verified after completion.
