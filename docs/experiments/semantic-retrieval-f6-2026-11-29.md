# Offline semantic retrieval comparison (F6), November 29, 2026

**F4 gate: no-go under F6.** This run is valid and conclusive: lexical Recall@10
left 40.00% headroom on Loupe and 46.67% on Django (well above the 15-point
floor), and the 224-token WordPiece windows truncated 0 of 11,486 corpus windows
and 0 of 60 questions (0.00% against the 5% cap). Hybrid retrieval met four of
the five predeclared conditions — 30 questions per repository, +13.33 macro
points at Recall@10, no Recall@5 regression (+16.67 points on Loupe, +23.33 on
Django) and a positive paired stratified bootstrap 95% lower bound
([+3.33, +23.33] points) — but missed the 5-point per-repository Recall@10
threshold on Loupe (+3.33 points: 19/30 vs 18/30, gaining two answers and losing
one). F4, `sqlite-vec` and task memory therefore stay closed under the frozen
gate. Product code under `src/`, dependencies, lock files and retrieval defaults
are unchanged.

The [protocol](semantic-retrieval-f6-protocol.md),
[manifest](../../scripts/semantic_retrieval_f6.toml) and
[frozen lexical draw](semantic-retrieval-f6-lexical-2026-11-17.json) were
committed at `c6070f59419362fb56e8725376fed5ec24492ed5` (merged in PR #105 at
`90c93640584a50e9bcd6faf8be48787fae691a0c`) before any embedding ranks were
computed. Before loading the model, the script reproduced the lexical preflight
from the pinned Git revisions and verified an exact match against the frozen
lexical report (corpus manifests, AST anchors, all 78 pool ranks and all 60
selected question IDs). All 60 scored query records are retained in the
[unmodified result](semantic-retrieval-f6-2026-11-29.json). A separate
standard-library recalculation from the recorded `expected` files and per-arm
`rankings` found zero mismatches across all 360 Recall@5/@10 scores, all 60 RRF
rank lists, per-question churn lists, repository and macro averages, validity
checks, the bootstrap interval and the final `"no-go"` decision. No questions,
window settings, fusion knobs or gate thresholds were changed after ranks were
observed.

## Recall

Each question has one expected answer file. Percentages give the fraction of the
30 selected questions per repository whose reference file appeared within the
first five or ten unique files. Repository means carry equal weight in the macro
row.

| Repository | Arm | Recall@5 | Recall@10 |
| --- | --- | ---: | ---: |
| Loupe | Lexical | 36.67% (11/30) | 60.00% (18/30) |
| Loupe | Semantic | 56.67% (17/30) | 76.67% (23/30) |
| Loupe | Hybrid | 53.33% (16/30) | 63.33% (19/30) |
| Django | Lexical | 36.67% (11/30) | 53.33% (16/30) |
| Django | Semantic | 66.67% (20/30) | 83.33% (25/30) |
| Django | Hybrid | 60.00% (18/30) | 76.67% (23/30) |
| Macro | Lexical | 36.67% | 56.67% |
| Macro | Semantic | 61.67% | 80.00% |
| Macro | Hybrid | 56.67% | 70.00% |

## Gains and losses by question

The tables below compare hybrid retrieval against the product lexical baseline
at each cutoff. A gain means the expected file was absent from lexical's first
`k` unique files and present in hybrid's; a loss is the reverse.

| Repository | Cutoff | Answers gained | Answers lost | Net answers |
| --- | --- | ---: | ---: | ---: |
| Loupe | Recall@5 | 5 | 0 | +5 |
| Django | Recall@5 | 8 | 1 | +7 |
| Both (60 questions) | Recall@5 | 13 | 1 | +12 |
| Loupe | Recall@10 | 2 | 1 | +1 |
| Django | Recall@10 | 8 | 1 | +7 |
| Both (60 questions) | Recall@10 | 10 | 2 | +8 |

- **Loupe Recall@5 gained (5):** `loupe-02`, `loupe-04`, `loupe-05`, `loupe-09`,
  `loupe-20`
- **Loupe Recall@5 lost (0):** none
- **Loupe Recall@10 gained (2):** `loupe-11`, `loupe-32`
- **Loupe Recall@10 lost (1):** `loupe-23` (lexical rank 9, semantic absent,
  hybrid rank 19)
- **Django Recall@5 gained (8):** `django-04`, `django-11`, `django-23`,
  `django-28`, `django-31`, `django-33`, `django-36`, `django-39`
- **Django Recall@5 lost (1):** `django-13` (lexical rank 3, semantic rank 18,
  hybrid rank 6)
- **Django Recall@10 gained (8):** `django-02`, `django-16`, `django-17`,
  `django-23`, `django-27`, `django-31`, `django-33`, `django-36`
- **Django Recall@10 lost (1):** `django-08` (lexical rank 6, semantic absent,
  hybrid rank 14)

## Validity checks and predeclared F4 gate

| Protocol validity check | Observed | Result |
| --- | --- | --- |
| Frozen lexical preflight reproduced exactly | All 78 pool ranks, 60 IDs and corpus manifests match | Passed |
| Lexical Recall@10 headroom at least 15 points per repo | Loupe 40.00% (12 misses); Django 46.67% (14 misses) | Passed |
| Corpus token-window truncation below 5% per repo | Loupe 0/3,651 (0.00%); Django 0/7,835 (0.00%) | Passed |
| Zero truncated questions | Loupe 0/30 (max 31 tokens); Django 0/30 (max 29 tokens) | Passed |
| Independent recalculation from per-query ranks | 0 mismatches across 360 scores, 60 RRF lists, CI and gate | Passed |

| Predeclared F4 gate condition | Observed | Result |
| --- | --- | --- |
| At least 30 questions per repository | 30 each | Met |
| Macro hybrid Recall@10 gain at least 10 points | +13.33 points (70.00% vs 56.67%) | Met |
| Each repository hybrid Recall@10 gain at least 5 points | Loupe +3.33 points; Django +23.33 points | Missed (Loupe) |
| No repository hybrid Recall@5 regression | Loupe +16.67 points; Django +23.33 points | Met |
| Paired bootstrap 95% lower bound above zero | [+3.33, +23.33] points | Met |

The descriptive paired bootstrap resamples queries within each repository,
preserves paired lexical/hybrid scores, and averages repository means equally,
using 10,000 samples and random seed `20261030`. Because the question set is
curated and difficulty-stratified rather than a random sample of developer work,
the absolute recall numbers and interval are descriptive of this benchmark.

## Diagnostic observations and limits

F6 removed both confounders that made F5 inconclusive: lexical headroom rose
from 10.00% / 6.67% to 40.00% / 46.67%, and WordPiece windowing reduced corpus
truncation from 95.95% / 90.15% to 0.00% on both repositories.

A notable pattern in the unmodified data is that **semantic-only search beat
equal-weight RRF hybrid search at both cutoffs on both repositories**:

- On **Loupe**, semantic Recall@10 was **76.67% (23/30, +16.67 points over
  lexical)**, while hybrid fell to **63.33% (19/30, +3.33 points)**.
- On **Django**, semantic Recall@10 was **83.33% (25/30, +30.00 points over
  lexical)**, while hybrid was **76.67% (23/30, +23.33 points)**.

The per-query rankings show the exact mechanism. With `rrf_constant = 60` over
two 20-file lists, any file appearing in both lists receives at least
`2 / (60 + 20) = 0.0250`, which strictly beats even a rank-1 single-arm hit
(`1 / (60 + 1) = 0.0164`). Across Loupe's 139 eligible files, the 20-file
lexical and semantic lists overlapped on a mean of **8.37 files** (range 4–13),
leaving almost no top-10 slots for single-arm hits. Five Loupe answers found in
semantic's top 10 were absent from lexical and displaced past rank 10 in hybrid:
`loupe-34` (semantic rank 1, overlap 10 -> hybrid rank 11), `loupe-03` (semantic
rank 3, overlap 7 -> hybrid rank 11), `loupe-14` (semantic rank 4, overlap 8 ->
hybrid rank 14), `loupe-10` (semantic rank 6, overlap 4 -> hybrid rank 13), and
`loupe-35` (semantic rank 7, overlap 7 -> hybrid rank 17). One lexical-only hit,
`loupe-23` (lexical rank 9, overlap 5 -> hybrid rank 19), was displaced the same
way. Across Django's 883 eligible files, mean cross-arm overlap was lower
(**5.00 files**, range 0–10), so single-arm semantic rank-1 hits (`django-16`
and `django-27`, overlap 5 -> hybrid rank 6) and `django-02` (overlap 0,
semantic rank 5 -> hybrid rank 10) remained inside top 10, while four semantic
hits (`django-07`, `django-19`, `django-22`, `django-38`) and one lexical hit
(`django-08`) were still displaced.

These observations are reported purely to explain the frozen outcome. Under F6's
predeclared protocol, the fusion rule is fixed and the gate decision is
**no-go**. Any future evaluation of alternative fusion rules, candidate-list
caps, or non-RRF weighting would require a new separately frozen protocol and
must not reuse F6's observed ranks to tune thresholds.

## Inputs, configuration and local cost

| Eligible pinned corpus | Files | Bytes | Lines | Lexical chunks | WordPiece windows | Max window tokens | Truncated windows |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Loupe `6c7f72b4f31c024b3e618380681b472096acb144`, `src/llm_cli/` | 139 | 2,926,400 | 73,430 | 1,517 | 3,651 | 226 | 0 (0.00%) |
| Django `47fe39af56ecd0ad73b9c7562511015e96b91b80`, `django/` | 883 | 5,655,495 | 158,119 | 3,459 | 7,835 | 226 | 0 (0.00%) |

Only pinned regular UTF-8 Python blobs were read; zero files were excluded by
secret screening or bounds, and neither source tree was executed. Files were
processed in sorted path order and tokenized once per file with no padding,
truncation or special tokens, then cut directly in token-ID space into windows
of 224 content tokens with stride 192 (32-token overlap), wrapped with `[CLS]`
(101) and `[SEP]` (102) and right-padded in batches of 32 with `[PAD]` (0).
Queries used the same tokenizer and boundary tokens without windowing (max 31
tokens on Loupe, 29 on Django; 0 truncated). The lexical baseline used the
unchanged product line-window chunker, SQLite FTS store and live identity checks
(1,517 Loupe chunks and 3,459 Django chunks). Both arms used an 80-chunk
candidate pool, a 20-file result cap and file-level RRF with constant 60.

The local model is
[`sentence-transformers/all-MiniLM-L6-v2`](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2)
at revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41` (384 dimensions,
attention-masked mean pooling, L2 normalization):

- `tokenizer.json`: 466,247 bytes, SHA-256
  `be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037` (pinned Git
  blob `cb202bfe2e3c98645018a6d12f182a434c9d3e02`)
- `onnx/model.onnx`: 90,405,214 bytes, SHA-256
  `6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452`
- `scripts/semantic_retrieval_f6.toml` SHA-256:
  `c3ad24594488cea8f58a8d2a5814c879a627930dd33cadac3201cc9d874f8c6f`
- `docs/experiments/semantic-retrieval-f6-lexical-2026-11-17.json` SHA-256:
  `83177cc3664268564a34b68095aeee596d82a69191ceb8474c61d675b056de8d`
- `scripts/semantic_retrieval_eval.py` SHA-256:
  `1a465cd674b2ac13ffa50e748d656180d3ad4a5cc18edeabccbc82a37b5cf312`

| Local cost | Loupe | Django |
| --- | ---: | ---: |
| Corpus Git blob read | 0.100 s | 0.142 s |
| Lexical store build | 0.275 s | 0.609 s |
| Full-file WordPiece tokenization (wall / CPU) | 0.387 s / 0.386 s | 0.789 s / 0.787 s |
| Corpus embedding wall time | 44.867 s | 105.482 s |
| Corpus embedding CPU time | 42.588 s | 101.528 s |
| Query embedding wall / CPU time (30 queries) | 0.193 s / 0.043 s | 0.038 s / 0.037 s |
| Lexical queries (30 selected queries) | 1.834 s | 1.125 s |
| Exact cosine queries (30 selected queries) | 0.007 s | 0.012 s |
| Vector bytes (`float32`, 384-d) | 5,607,936 (5.35 MiB) | 12,034,560 (11.48 MiB) |

Model loading took 0.209 s. The complete evaluation took **157.093 s elapsed**
and **148.968 s CPU time** (single CPU thread). Hosted embedding requests and
model API tokens were both zero. The run used macOS (`Darwin`) `arm64`, Python
`3.12.13`, `numpy 2.5.5`, `onnxruntime 1.32.0` and `tokenizers 0.23.3` in a
private isolated environment outside `pyproject.toml` and `uv.lock`. Both ONNX
thread pools and numerical-library threads were pinned to one, tokenizer
parallelism was disabled, and idle sleep was prevented via `caffeinate -i`.
These are single-run descriptive costs, not latency guarantees.

Only questions, expected/ranked file paths, source anchors, hashes, scores and
aggregate measurements are retained in the JSON artifact; source bodies, vectors
and local machine paths are absent.

## Reproduce

With the pinned Loupe checkout, a bare clone containing Django commit
`47fe39af56ecd0ad73b9c7562511015e96b91b80`, the hash-verified MiniLM ONNX model
files and a private Python environment containing `numpy`, `onnxruntime` and
`tokenizers`:

```sh
TOKENIZERS_PARALLELISM=false OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 \
  python scripts/semantic_retrieval_eval.py \
  --queries scripts/semantic_retrieval_f6.toml \
  --repo loupe=/path/to/loupe --repo django=/path/to/django.git \
  --model-dir /path/to/pinned-model \
  --frozen-lexical docs/experiments/semantic-retrieval-f6-lexical-2026-11-17.json \
  --protocol-commit c6070f59419362fb56e8725376fed5ec24492ed5 \
  --out /new/f6-results.json
```
