# Implementation Plan: Quality search

<!-- markdownlint-disable MD024 -->

- Created: 2026-12-06
- Completed: 2026-12-06

## Overview

Replace the V1/V2/V3 search lineage in `pyqenc/quality.py` with the single
`QualitySearch` class this folder specifies, port the encoding and merge phases
to it, replace the search tests, and update the documentation.

The port follows the reference implementation named in `design.md`; the
benchmark trajectories recorded with it are the oracle of the replay under
Verification.

## Tasks

- [x] 1. Implement `QualitySearch` in `pyqenc/quality.py`
  - [x] 1.1 Add the grid, the attempt class and the state
    - Integer depths from `_lower_endpoint`, `_granularity`, `_worse_depth`, `_better_index` and `_depth_sign`; conversions `_depth_of`, `_quality_at`
    - `_Attempt(metrics, score)` with both fields required
    - Constructor `(quality_better, quality_worse, quality_targets, granularity, quality_max_step=None)`; `ValueError` on `granularity <= 0`
    - _Requirements: 1.1, 1.3, 1.8_
  - [x] 1.2 Implement `record()` and the reported state
    - Record the attempt, early acceptance, `None` for good once done, assertions for a repeated, an off-grid and an out-of-range quality
    - `attempts`, `best_quality`, `best_metrics`, `best_targets_met`
    - _Requirements: 1.4, 2.1–2.6, 10.1–10.4_
  - [x] 1.3 Implement the steps
    - Dispatch by decision mode: opening / same-side step, bracket step, back-step, 3-point step; selection with the max-step window
    - One debug line per decision
    - _Requirements: 3.1–3.5, 4.1–4.5, 5.1–5.5, 6.1–6.6, 7.1–7.4, 8.1–8.5, 9.1, 11.1_
  - [x] 1.4 Carry over the verdict helpers and remove the lineage
    - `find_worst_target` and `failed_targets` as static methods of `QualitySearch`
    - Delete `QualitySearchBase`, the V1, V2 and V3 classes, `QualityPoint`, `_clamp_to_range` and `_compute_proportional_candidate`; `_score_attempt` stays
    - _Requirements: 1.5–1.7_

- [x] 2. Checkpoint — the module imports and the static gates pass on it

- [x] 3. Port the call sites
  - `pyqenc/phases/encoding.py`: the import, the construction of the search, three `find_worst_target` calls and one `failed_targets` call
  - `pyqenc/phases/merge.py`: the import and one `failed_targets` call
  - _Requirements: 1.2, 1.5_

- [x] 4. Tests
  - [x] 4.1 `tests/unit/test_quality.py`: the V1, V2 and V3 classes and the drop-in tests go; the scorer tests stay; happy paths and error handling for `QualitySearch` are added
  - [x] 4.2 `tests/test_quality_search_properties.py`: the V1 and V2 convergence classes and the multi-implementation classes go; the scorer property stays; Hypothesis properties over generated curves are added
  - [x] 4.3 `tests/integration/test_encoding_quality.py`: the encode-chunk integration test names `QualitySearch`
  - _Requirements: 13.1–13.5_

- [x] 5. Checkpoint — the three gates are green

- [x] 6. Verify against the benchmark
  - Replay every benchmark trajectory of the reference rule (x265 ultrafast under four target sets, NVENC, SVT-AV1, x265 slow) through the production class; every proposed sequence must be identical
  - One live run of the pipeline on a measured source, in the research work directory so every recorded attempt is reused

- [x] 7. Documentation
  - `docs/architecture.md`: the search section describes `QualitySearch` and links the research logbook
  - `docs/glossary.md`: *bracket*, *crossing* and *back-step* are added; the quality search entry names `QualitySearch`
  - `TODO.md`: the search rework item and the point-record split item go
  - _Requirements: 12.1–12.3_

- [x] 8. Spec record
  - Successor note in the Cross-Spec Notes of `2026-05-02 quality-search-v3`; the folder moves to `_archive/`
  - Notes in the archived `crf-search-refactor` and in `2026-10-27 metric-stat-identity`

- [x] 9. Finish — completion date in the three spec files, version bump, one pull request
