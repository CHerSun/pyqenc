# Project TODO — findings needing thought

- Items here are observations or considerations. NOT DECISIONS.
- Each items needs validation and design consideration before any implementation.
- Items are to be deleted, once they go into the code (after spec is approved or after implementation if done without spec).

## 18. BALANCED metrics mode (soft matching) does not exist

- No "balanced" scoring anywhere (repo grep empty); scoring remains hard pass/fail with signed surplus/deficit (`_score_attempt`, `pyqenc/quality.py:498-571`).

**Questions to think about:** score = Σ |measured − target| / meaningful range, so metrics can balance each other; "targets met" as separate sign? How would it interact with CRF search monotonicity?

---

## 19. Optimization ranking is size-only; no success rate / score in summary

- Selection is size-based (`_apply_tolerance` band in search, tolerance-epsilon dominance in fixed) over `StrategyRow` populations. The unified comparison table shows per-statistic deltas vs the basis row — still no success-rate %, no score, and no exhausted-attempts vs targets-met distinction. Original motivation: AV1-FGS.

**Questions to think about:** rank by success % (then size)? Add average negative score for failures?

---

## 22. (low) End-user output-name template system ({fps}, {title}, …)

- Not a naming-ownership concern — the merge-output name family has a single owner (`MergedVideo`, `2026-09-28 artifact-model` spec). This item is the end-user feature: config-defined templates for final output file names that the owner consumes.

**Questions to think about:** template syntax and config shape; which parameters to expose (title, fps, year, strategy, …)?

---

## 38. Single source of truth enforced via explicitly required function arguments

One of my key mottos is - one source of truth. For config - that's default_config.yaml, which must provide all needed values.

```python
    def __init__(
        self,
        quality_evaluator: QualityEvaluator,
        work_dir:          Path,
        collector:         MetricsCollector,
        crop_params:       CropParams | None = None,
        cleanup_level:     CleanupLevel      = CleanupLevel.NONE,
        visual_hash:       bool              = True,
        metrics_sampling:  int               = 3,
        metric_prefix:     MetricKey         = MetricKey.ENCODING,
    ):
```

Defaults in functions for values, which must come from config - is the way to shoot your leg. metrics sampling - is part of config, it must never have its own default in code. Visual hash is in config - it must never have its own default in code. Metric_prefix is a persistent value, init default doesn't look like correct place, but that's ok in this paradigm - it is not in the config (giving as an example; key rule - single source of truth; default_config is the first source of truth for any value defined there).

Need to check footprints and adjust accordingly for explicitly required values (what is provided from config).

---

## 52. h264 codec private data differs between winning encoding attempts

h264 uses a single instance of codec private data. If it differs between chunks' winning attempts - h264 video cannot be merged and played later, unlike h265 or av1, which have local copies in blocks.
Need to investigate why this is happening and if we can fix this without ruining processing for other codecs.

2026-10-21 CONFIRMED LIVE (§83 e2e matrix, search + `--no-optimize`): search-mode h264 winners
at differing CRFs → mkvmerge emits "No append mapping … default mapping" warnings for EVERY
appended chunk (107×) → exit 1 → pyqenc treats any nonzero exit as fatal → merge FAILS for
the strategy ("Failed strategies: h264", phase ERROR). Fixed runs never hit it (one CRF →
identical SPS); h265 never (in-block parameter sets); searched+optimize runs normally never
reach an h264 merge (tolerance eliminates it — only `--no-optimize` exposes all strategies).
Reproduce: a self-contained 3-winner minimal repro exists (exit 1 + append-mapping
warnings; evidence pack lives outside the repo). Related bycatch: the "mkvmerge failed (exit N)" ERROR line drops mkvmerge's
stdout warnings — the actual cause never surfaces in the log.

---

## 53. (fast) Ensure mkvextract with fallback

Should be implemented already. Task to ensure that everywhere.

We are targeting MKV source and output as the key targets. Other outputs are not supported. Other inputs - well, we should try to use them.
So the policy is - we should use mkvextract first where possible. But have a fallback in-place if that fails. Prefer try-except flow semantics (i.e. if we failed to get fps - that's a failure -> try next variant).

Other acceptable tools: ffprobe, ffmpeg. Maybe something else.

This is not applicable to actual encoding/processing - both audio and video processing we aim to do with ffmpeg only.

For the outputs - we support only mkv and we prefer mkvmerge.

Need to check code. Especially metadata extraction, files materialization (extraction phase), screenshotting.

---

## 60. Logging review for debug and higher

Current logging is inconsistent.

What should be:

- every long job and every external call (ffmpeg, mkvextract, etc) should get a DEBUG level starting and finished line. Starting line should include full command (or details on what is being ran if that's not a command running). Ending line - same details (as a way to identify for parallel logging) and results of the run - success, failure, etc.
- INFO level and higher are only allowed from public footprint functions. Runner, phases basically, they control what user sees.
- if there's an error - we categorize it if this prevents further work or not. If we can continue - that's a warning (like, missing targets on quality). INFO line is not a place for warnings (like using emoji warnings).
- CRITICAL level if reserved only for catastrophic failures.
- Exceptions shouldn't be printed probably, at least to info and higher levels. Ordinary users are affraid of such walls of text. But there must be a way for us (developers/AI) to get them.
  Could be flag-walled, or debug level printed (reusing our printing level flag).
- For exceptions there must be clear concise proper-level messages logged, which include - what happened, how that will affect end-user (pipeline broken, exitting, can't continue, quality can't be reached; something end-user can understand).

Ideally, internal things shouldn't log anything but debug messages and propagate their problems via exceptions higher, where proper logging should take place. But if they already log - need to review if it should really log there or if it should be moved.

---

## 65. Cleanup 2026-09-30 — deferred findings (from cleanup-report.md)

Covered by the cleanup branch and closed: old §4 (ruff gate), §5 (metrics spy tests → metrics.yaml behavior tests), §43 (stale audio tests), §58 (comment/dead-code sprawl). Audit: `cleanup-report.md`.

Deferred as costly/structural:

- encoding⇄optimization import cycle — 2026-12-02 (imports-cleanup): STOPGAP LANDED — optimization's six deferred sites (5 function-local + 1 TYPE_CHECKING) are now one top-level `lazy from pyqenc.phases.encoding import …` (PEP 810), satisfying the top-level-imports rule. The cycle itself remains: encoding eagerly imports `OptimizationPhase`/`OptimizationPhaseResult` (dep key + typing, encoding.py), optimization lazily imports encoding's pair-mechanics (`ChunkEncoder`, `_encode_pairs`, `_recover_pairs`, `_pair_rows`, `read_winner_sidecar`, `_orphaned_strategy_dirs`) — five of them underscore-private crossing modules. PROPER FIX (user-ruled final solution): re-home the shared pair-mechanics into a third module both import (per the §57 pattern) — encoding keeps the phase shell, optimization consumes the mechanics, the underscore breach disappears with the cycle.
- Test fixture factories duplicated across files (Strategy/CodecConfig, extended-stream, encoded-chunk builders) → conftest consolidation.
- `EncodedChunk` composition duplicated (`_pair_placeholder` vs `build_encoded_chunk` shapes).
- measure→extraction private imports (`_probe_streams_json`; `_video_info` fell away) and api→measure `_parse_duration` — re-homing per §57.
- Broader test-surface rework beyond metrics (string-format pinning etc.); skipped integration tests need a real run on a media sample.

---

## 67. (research) The very first frame often gets very different measured quality from the rest of the video

I'm not sure what happens there. But many graphs look to start at nearly the same measured quality point at the first frame, as if it was fixed & controlled
by other means then the other video. I'm not sure if it is i-frame controls, or maybe measuring specifics, but ideally we need a way to affect that
or at least better understand it. It often affects min or max statistics, making them not very reliable.

Investigation needed.

Normally only vmaf is affected and vmaf-min in particular. We've added ignore of the very first vmaf reading per source (per chunk). But this ignore now affect final readings of vmaf-min in merged video (if we ignore there only the first frame - per source behavior). Need to better understand the problem. Possible variants are:

- understand how to control this first frame vmaf reading and how to treat it
- allow vmaf-min to be a soft target
- target vmaf-p10 instead
- ignore chunk breaks for vmaf in merged too (multiple readings).

---

## 76. Free-threaded Python builds (PEP 779) — needs thinking

2026-10-02; re-scoped 2026-12-02 (the lazy-imports half landed with the Python 3.15 migration, 0.41.0): free-threaded builds for CPU-bound Python sections (officially supported since 3.14) — worth an evaluation pass for the measure/limiter hot paths.

---

## 77. Major dependency upgrades review — needs thinking

2026-10-02: routine `uv lock --upgrade` is deliberately confined to within-major bumps; taking a NEW major of any dependency must be a reviewed decision, not an upgrade side-effect. First candidate: OpenCV 5 (constraint `opencv-python-headless<5` in pyproject `[tool.uv]`; scenedetect transitive; major API break — lift only deliberately). Then a scan of pydantic / matplotlib / pandas / pytest / alive-progress for new majors with relevant changelogs.

See also 76, 130.

---

## 82. Research: multi-metric quality scoring/evaluation — joint paper review for possible improvements

Born from the fixed-quality mode design discussion (2026-10-02). In fixed mode the optimization phase loses its "targets met -> compare sizes" assumption (knob pinned, strategies sit at different actual quality levels), so cross-strategy judging needs a defensible multi-metric story. Current working direction: anchor-relative deltas (size-winner strategy as reference) + Pareto dominance pruning, no composite scalar. This item collects sources for a dedicated joint research pass over the papers.

Articles:

- Multi-objective Pareto vs scalar selection (Univ. of Oviedo, PDF): https://digibuo.uniovi.es/dspace/bitstream/handle/10651/85820/1-s2.0-S0167865526002977-main.pdf
  — empirical: Pareto advantage over scalarization is real but partial and metric-specific.
- Zwei: self-play RL for perceptual video coding (IEEE TMM 2021, PDF): https://godka.github.io/tmm21-zwei.pdf
  — VMAF used as THE perceptual scalar objective; canonical example of VMAF-as-trained-fusion being the industry's composite.
- Zhang et al., "Enhancing VMAF through New Feature Integration" (arXiv, 2021) — integrates new video features / alternative metrics into VMAF; documents base-metric gaps.
- "Gain of Grain: A Film Grain Handling Toolchain for VVC" (2024, ResearchGate) — conventional metrics don't model grain perception; FGS-aware evaluation. Directly matches our av1 observation (VMAF rewards grain removal/smoothing).
- Cloudinary, "Using VMAF with other metrics" (blog) — practical multi-metric pairing (VMAF primary + PSNR/SSIM as checks).
- AWS Elemental MediaConvert — per-frame quality metrics docs (PSNR/SSIM/VMAF/QVBR interpretation thresholds; production practice).

Known context going in: VMAF is spatial-only (no temporal effects) and treats grain as distortion, so it rewards denoise/smoothing — our av1-at-same-CRF trap; VIF is the texture-retention guard (already in our measured set; all metrics normalized 0-100). Open questions for the research pass: principled scalar fusion vs per-metric constraints; grain-aware / temporal metrics worth adopting; BD-rate applicability at single operating points.

Real-data observation (2026-10-03 smoke test, `-q 18` over h264 + three h265 profiles, comparison restricted to p10+median per metric): **dominance pruning selected 4/4 strategies — zero reduction.** The three h265 variants are mutually incomparable (each wins a different mix of compared stats at near-equal sizes; the full-stat set was even more permissive), and h264 is bigger but vmaf-better, so it also survives. Pareto pruning as implemented is honest but toothless for the "pick a few for me" job — the pre-spec concern confirmed. Extra angles for the research pass beyond the papers above:

- Reduction mechanisms with an actual bite: user-supplied size/quality budget (top-K within budget), epsilon-dominance (near-equal stats count as equal), explicit trade-off sliders, or a "dominance with tolerance" per metric.
- The anchor-relative table already gives the human the trade-off picture — maybe the right v2 is interactive/filtered presentation, not stronger auto-pruning (auto-picking needs the composite opinion the spec refuses).
- Stat-subset choice interacts here: p10+median compares worst-decile + central tendency; adding min/max-style stats made pruning strictly weaker.

---

## 89. Check the code for `str` usages

**Status note (2026-10-05, post-config-resolution):** the config layer is swept — raw strings survive only as the YAML parse form; resolved state is objects (`EncodingPlan` on `ProbePhaseResult`; doctrine in coding-standards.md). The sweep remains open for the rest of the codebase.

**Status note (2026-12-11, after the metric-stat naming collapse):** the quality hierarchy is swept — pairs and targets travel as `MetricStatKey` / `QualityTarget` end to end (vouchers, limiter tallies, sidecar fields in memory); a str survives only as sidecar text, parsed at load.

**Status note (2026-12-11, after the file-name parsing cleanup):** the reverse-parsers are gone — `parse_chunk_id` and its pattern are deleted, folder names are matched by `safe_name()`; no code derives an identity from a file name. A file stem used only as a label or to name a sibling file is not parsing (user ruling): the measurer's bar and plot titles are the measured file's own name.

**Status note (2026-12-12, after the strict model base):** a field name is no longer a string literal where a model is overridden — the `model_copy(update={...})` sites use `copy.replace()`, whose keyword names the type checker verifies — and every model now validates on construction, on assignment and on replace, and rejects an unknown field (rule in `code-style.md`). No site of this family is left open: the fingerprint exclusion set, the ffprobe mapping, the CLI handlers and the config-name rules no longer name another class's fields as strings.

**Status note (2026-12-15, after the audio-chain identity):** an audio output carries the chain that produces it — `AudioOutput.chain` holds the `ResolvedChain`, and the output's name is composed from the stream and that chain; no site passes a chain's name and an extension separately to be matched up, and the audio phase resolves its chains once (for recovery) instead of again for execution. `AudioOutput` is defined in `pyqenc/audio/chain.py`: the chain module already imports `stream_model`, so the reverse import would be circular.

**Status note (2026-12-18, step 1 of the strategy/chunk identity):** a `Strategy` and a `VideoStreamChunk` can be hashed — `CropParams` and `CodecConfig` are frozen, and the four list fields are tuples (`Strategy.profile_args`; `CodecConfig.presets`, `pre_input_args`, `encoder_args`). Config and YAML still hand over lists, and the dumped identity of every bundled strategy is unchanged. The tables keyed by a display name or a chunk id (the rest of this group) follow one phase at a time.

**Status note (2026-12-18, step 2 of the strategy/chunk identity):** the encoding phase keys its pairs and its winners by the objects — the pair ledger by `(VideoStreamChunk, Strategy)`, the winners under their `Strategy` — and merge and optimization read them the same way; the maps that turned a chunk or a strategy into a name and back are gone, and log lines still print the names. Still keyed by name, for the next step: the winner scan's per-strategy tables and the presentation anchor, `quality_labels`, and merge's pending reasons.

Every non-uniformity found in that sweep comes from a consumer holding a string or a file name instead of the object — the naming sweep and this sweep are one sweep:

- Strategy names carried as strings instead of the `Strategy` object: `StrategyRow.strategy` (`summary_tables.py`), `ComparisonTable.anchor` and `.marks`, `LimiterSummary.strategy` and `quality_labels` (`encoding.py`), `_scan_winner_sidecars`'s `strategy_order` / `frames` / `tallies` keyed by display name, the `strategy: str` records in `app_metrics.py` and `models.py`.
- On-disk identity keys mix the two forms: `(chunk.safe_name(), strategy.display_name())` (`encoding.py`).
- File-name builders take the id as a string: `EncodedChunk.format_attempt_file_name(chunk_id, …)` and its siblings.

Naming accessors, reviewed 2026-12-11 (analysis only, no code changed):

- Display name: `__str__` is the Python-native form of `display_name()` — f-strings, logging and `print` get the name with nothing to remember at the call, and `__repr__` keeps the fields. `Fingerprint`, `Resolution`, `CropParams`, `ResolvedScale`, `LongPath` and the audio layout already work this way; the named elements use the method (14 definitions, 121 call sites in prod, 118 in tests) — two conventions for one idea.
- Filesystem name: `safe_name()` stays, and is one value with `__fspath__` — the method returns it as text, the protocol lets the object be joined into a path (`work_dir / "encoded" / strategy / name`; holds with `LongPath`). Sanitizing at each I/O site instead was weighed and set aside: it brings back the per-call-site decisions that Req 15.10 of the 2026-09-25 file-stream-model spec removed, and once the display form is implicit the filesystem form has to stay greppable.
- Three consumer rules, one expression each: read the identity — `f"{x}"`; join into a path — `path / x`; point the user at the on-disk artifact (a name to copy-paste from a log) — `x.safe_name()`. The doctrine files all logging under the display name today and has no third rule.
- Verified for the shared members: a plain mixin delivers them on pydantic models, dataclasses and Enums; a class decorator fails `ty` (an injected method is invisible to it); a `Protocol` cannot be the base (metaclass conflict with pydantic and Enums). A bare `Protocol` declaration is not worth the effort (user, 2026-12-11). Open: one plain mixin or written per class.
- Known costs: padded output needs `str(x)` (a format spec on the object raises); `Stream` keeps its must-implement contract through an abstract `__str__`; the call sites are a mechanical rename, no `safe_name()` site changes.
- The chunk keeps its `꞉` / `․` id as the single override of "filesystem name = sanitized display name" (user, 2026-12-11).
- Off-doctrine accessor still open: the crop `display()` accessor (`display()` instead of `__str__`; the user is unsure whether crop is in scope). Chart labels are deliberately not names: `StatisticType.display`, `MetricInfo.name`.

Name strings instead of objects in the phase path, reviewed 2026-12-11 (analysis only, no code changed):

- The encoding to-do list (`_recover_pairs`, `encoding.py`) is keyed by two name strings, `(chunk.safe_name(), strategy.display_name())`; `_pair_rows_from`, `_encode_pairs`, `EncodingPhase._execute` and `OptimizationPhase._execute` turn objects into names to look a row up, and rebuild name → object maps (`chunk_by_id`, `chunks_by_id`, `strategy_by_name`) to get them back.
- Result records carry the names while the caller holds the objects: `_ChunkEncodingResult.chunk_id` / `.strategy`, `AttemptMetadata.chunk_id` / `.strategy` (`models.py`), `_EncodingResult.encoded_chunks` (winners grouped by display name) and `.failed_chunks` (name pairs), `EncodingPhaseResult.encoded_chunks` (regrouped on every access).
- Lookups by name in merge and optimization: `_pending_reasons` and `_collect_quality_data(strategy: str)` (`merge.py`); `_selected_names` mapped back through `by_name` in `_make_result` — the "selection escaped the plan" assert exists only because names can drift —, `_wipe_strategies(names)`, `winners_by_strategy`, `winners_by_chunk` (`optimization.py`).
- Checked by running: a chunk is not hashable — `hash(chunk)` raises `TypeError: unhashable type: 'CropParams'` (the unfrozen `CropParams` nests through the stream); `CodecConfig` is unfrozen too, so `Strategy` is probably the same. An object-keyed table needs rows in a list, or those models frozen first.
- Left as is on purpose: names persisted as sidecar text and matched by equality — `OptimizationSidecar.test_chunks`, `EncodingSidecar.frames`, the winner-set fingerprint (`merge.py`); a different key invalidates existing work dirs for no gain.
- Candidates, not mandates: `quality_labels` goes (the label is `strategy.codec.quality_label`); the result records get `chunk` and `strategy` fields; the to-do list becomes rows holding both objects; then the merge and optimization maps. Four prod files, no behavior or on-disk change.

Old code used `str` directly in many places. Instead of Paths, instead of strategies, profiles, etc. We've moved to objects & classes since then. Single instanciacion where possible. strings instead of objects could be used for serialization/deserialization, but only to directly recover to objects. Legitimate usages for `str` do exist, like messages. But if it masks object usage - this must not happen.

See also 104, 122.

---

## 91. LongPath idempotence breaks for trailing-whitespace path strings — needs thinking

Found live 2026-10-05 by the Hypothesis property suite (example: `'0/ '`): `ntpath.abspath` (GetFullPathName) strips whitespace preceding a separator or end-of-string, so `LongPath('0/ ').__fspath__()` → `...\0\` while a second round-trip yields `...\0` — not idempotent. Pre-existing on main (reproduced on untouched code; the property run had simply not drawn this example before). Such paths are unrepresentable on NTFS via Win32 APIs; the property generator now excludes the domain (`\s[/\\]|\s$` filter) with a pointer here. Open question: is a LongPath-side normalization of such strings wanted at all, or is the generator exclusion the complete answer?

---

## 92. Long functions lose semantic clarity — continued cleanup: inventory + assess logic separation — needs thinking

Raised 2026-10-05 (config-resolution review): many functions are too long — for a human developer a long body loses the answer to "what exactly does this function do". Seed example: `_scan_winner_sidecars` (pyqenc/phases/encoding.py) — a flat loop that both LOADS one winner's facts (name-pattern match, sidecar read, frame count, worst-target evaluation) and SUMMARIZES into the running aggregates (limiter tallies, frames, frames_known). Natural split: a "load one" function with a clear per-item footprint (winner → sidecar facts or skip-reason), a summarize step over its result, and the aggregate owner calling them in a cycle — each function then states its own contract.

Effort shape (continuation of the 2026-09-30 cleanup lineage):

- Build an inventory first: long functions across `pyqenc/` (simple AST/line count scan; `scc` sizing per cleanup conventions) — do not eyeball.
- For each candidate: assess whether a CLEAN logic separation exists (per-item loaders vs aggregators, stages of a pipeline, decision vs mechanics). Candidates, not mandates — some long functions are honestly one thing and splitting them would only scatter their story.
- Rule of thumb to validate: the split is right when each part's footprint (inputs → outputs) can be stated in one sentence.

pyright complexity as a guidance where to check?

---

## 94. Config layer merge semantics — explicit intent markers + empty-container asymmetry — needs thinking

Raised 2026-10-05 (user, reviewing `_deep_merge`): layers can express "merge" (dicts, the default) and silent "keep" (null values), but never "drop previous and use mine wholesale"; lists are unconditional replacement with no way to ask for append.

Semantics inventory (verified in code):

- scalar → replace (the only option).
- dict + dict → recursive merge; a null section OR an empty `{}` silently keeps the base — base keys can never be REMOVED by a higher layer.
- list → replace; `[]` replaces with empty (failing later as e.g. "No strategies configured") while `{}` keeps base — an ASYMMETRY between empty containers, surprising in both directions, worth documenting or unifying regardless of the bigger question.

Assessment (updated 2026-10-05 after user review of the first take):

- Custom YAML tags (`!replace`/`!append`) REJECTED (user): end users must memorize exact nonstandard tags; a forgotten tag fails in the loader with a cryptic error before any of our messages can help; no discovery path.
- LISTS — accepted direction: the empty-first-item convention ("drop pre-existing, use only what follows"), familiar from other tools. The marker is a single list's FIRST ITEM being null — `strategies: [~, h265+slow]` (flow `~` = null; one property, one list — a duplicate `strategies:` key "first null, then list" is invalid YAML, hence the in-list marker). Prefer null over `""` — no list in the schema accepts nulls today, so collision-free by construction. Mechanics: consumed in `_deep_merge` at the boundary (strip + replace mode for that key), pydantic never sees it; failure mode is soft (a mistyped marker lands in OUR validation, whose message can teach the convention). Constraints: rule is global for all future lists (a nullable-element list would need to opt out); a marker in the BASE layer is just data (only meaningful in a higher layer). Live use case: owning `strategies`/`targets` wholesale from `pyqenc.yaml` without editing base.
- List MERGE stays never-implicit — for every current list replacement is the honest intent; append needs arbitrary order/dedup answers and must be opt-in per instance if it exists at all.
- DICTS — open, lean "no marker": (a) null-deletion per key (k8s merge-patch precedent) COLLIDES with our null-means-keep rule (`profiles:` null section = keep today, would mean delete-all → validation failure); a scoped carve-out ("deletes only at nested map level") is baroque and unteachable. (b) null-key first entry — mechanically possible (PyYAML preserves document order) but zero precedent anywhere. (c) reserved marker key — safe for schema-fixed dicts but the user-keyed maps (`codecs`, `profiles`, `filters`) are exactly where wholesale-replace would be wanted and exactly where reserved names can collide. Escape hatch weakening the whole dict case: the `pyqenc config` workflow copies the active base to home/cwd — owning the full document removes the need for layer-deletion; only "stay lean over bundled defaults" remains unserved, and that is cosmetic (unused entries are inert).
- Demand today is thin overall: the gap may still be more documentation than mechanism — the merge rules currently live only inside `_deep_merge`'s docstring; the config docs should state them (including the `{}`/`[]` asymmetry decision) whatever gets built.

---

## 98. API execution surface — small intent-based surface vs phase-mirroring wrappers

api.py exposes seven public functions: six near-identical `_drive` wrappers mirroring phases (`run_pipeline`, `extract_streams`, `chunk_video`, `process_audio`, `encode_chunks`, `merge_final` — the first and last are the same shape, both targeting Merge) plus the standalone `measure_quality`. `pyqenc/__init__.py` re-exports all seven as THE package surface (`__all__`). Consumers today: `cli.py` + three test files (a handful of call sites); zero external consumers — the surface is free to change.

With the CLI going intent-based, the phase-mirroring API becomes the odd one out. Candidate shape: intent-named entries mirroring the commands — auto / video / audio / extract (+ `measure_quality` unchanged) — or a single `run(intent=…)`. Considerations:

- Phase-level access for tests needing partial runs: through the intent set (the intents ARE the sanctioned partials now) or directly via `Runner`/`_build_registry` (the real low-level surface).
- Whether it lands inside the cli-intent-commands window (same files: api.py, `__init__.py`, cli re-pointing, the three test files) or as a follow-up.
- `plan` stays an explicit api argument, presumably (resolution is the CLI's job per config-resolution) — but video/audio/extract intents differ in needing it at all.
- `extract`'s materialize flag: public api parameter or CLI-only detail?

---

## 102. Evolutionary / anytime encoding — deficit-driven scheduler (idea)

**Status:** idea (discussed 2026-10-05; extended 2026-10-28 with the size-targeting objective — see the rider section below; NOT for right now — needs a full scheduler rework, or an alternative scheduler. Deliberately separate from §51: QualitySearchV4 stays the per-chunk next-attempt search, untouched by this)

Today the encoding phase finishes chunks one at a time — each chunk runs its whole CRF search before the pipeline moves on. The idea inverts the order: encode ALL chunks once at an initial quality (wave 1 → a complete, valid video immediately), measure, then iteratively re-encode the WORST chunks toward their targets — always improving the largest deficit — until convergence. The user can stop anytime and materialize as-is.

Why it looks good:

- Anytime-readiness: a complete video exists after one encode per chunk; every later pass only improves it. "Enough, stop there, materialize as is" becomes a product knob.
- Deficit-driven priority IS quality-floor equalization — the same semantics our p10/min targets express (water-filling / largest-deficit-first).
- Attempt savings via temporal autocorrelation: neighbors inherit initial CRF guesses from already-encoded neighbors (the "smoothing to adjacents" effect — implemented as warm-starting, not averaging measured values); a single cheap global probe could seed wave-1 initial values the same way.
- Asynchronous shape, no wave barriers: a priority pool of (chunk, next-guess) jobs pulled continuously by the concurrency workers, prioritized by deficit.

What it costs / needs first:

- The scheduler rework itself: per-chunk search unchanged — this changes attempt ORDER, parallelism shape, and the global stop condition.
- Merge-on-current-best: "materialize as is" requires merging every chunk's current winner (wave 1 guarantees one attempt per chunk — no gaps); re-merging as winners change composes with the §86/§100/§101 invalidation work.
- Total encodes do NOT shrink by themselves (a wave = one attempt for that chunk, same count as depth-first) — the count win comes from warm-starts   and probe seeding, not from the wave structure.

Research vocabulary: anytime algorithms (Zilberstein), water-filling / largest-deficit-first scheduling, racing algorithms (successive elimination); Netflix Dynamic Optimizer is the batch-mode cousin (full grid, no anytime property — the interactive stop is the novel bit).

Research links (from the 2026-10-05 discussion):

- Netflix Tech Blog, "Dynamic Optimizer — A Perceptual Video Encoding System" (2018) — the per-shot parameter-grid system; boundaries still from shot detection: https://netflixtechblog.com
- Streaming Media, "The Past, Present, and Future of Per-Title Encoding" (2021) — probe-encode→complexity→parameters lineage: https://www.streamingmedia.com/Articles/Editorial/Featured-Articles/The-Past-Present-and-Future-of-Per-Title-Encoding-152221.aspx
- "Machine-Learning-Based Method for Content-Adaptive Encoding" (IEEE, 2022) — per-segment parameter prediction from features: https://videoprocessing.github.io
- VCA — Video Complexity Analyzer (per-frame SI/TI-style complexity without encoding; aimed at shot detection + per-title encoding): https://vca.itec.aau.at - EVCA — Extended Video Complexity Analyzer (ACM MMSys 2024) — complexity features for rate control and per-segment parameter selection: https://dl.acm.org/doi/10.1145/3625468.3652171
- IVCA — Inter-relation-aware Video Complexity Analyzer: https://arxiv.org/html/2407.00280v1
- "Video Encoding Complexity Characterization" (IEEE Access) — SI/TI vs encoding complexity; scene complexity ≠ encoding complexity: https://ieeexplore.ieee.org/document/9900917

### Size-targeting objective — second rider on the same scheduler (2026-10-28 discussion)

Chunking makes global 2-pass VBR impossible — splitting the total budget across chunks IS the per-title encoding problem (Netflix Dynamic Optimizer does it as a full-grid batch). Evolution is the closed-loop, sparse-update version: encode all chunks once at a fixed knob (wave 1), measure — we then know per-chunk metrics, per-chunk sizes, and the exact total — and re-encode outliers until the total converges on the target. Best effort, no guarantee — same posture as §51's unreachable targets: converge until a stop fires, then report achieved size vs target with the gap stated.

Converged mechanics (rulings from the discussion):

- **Water level = live winner-population medians** over the same pair set fixed-mode comparison uses (p10 + median × all four metrics). Outliers are detected against it, and it recomputes after every actively-accepted winner replacement — no stable external target. Median robustness makes the level a quasi-stable reference (it doesn't chase the peaks it trims); it migrates as winner mass settles.
- **Two signals, two jobs:** the water level is only the fairness reference (who's mispriced); the exact size gap (total vs target) drives direction, stop, and the shrink→fill flip. Never mixed.
- **Direction-gated acceptance:** over budget → only size-reducing winner replacements are accepted. Structurally kills ping-pong against the moving level.
- **Priority = perceptually-adjusted worst-dimension deviation × raw size share.** Raw size is the leverage (how much the total moves); density (size per second) is the mispricing signal, frozen at wave 1 — later waves confound density with diverging knobs. Minimum-size threshold below which a chunk is never worth a re-encode. Two tolerances with different justifications: ROI (size-based — coarse steps where payoff is big) and perceptual (motion-based — deeper cuts where the eye won't notice).
- **Worst dimension governs:** harvest is bounded by the chunk's smallest surplus across the pair set (per-stat floors veto); fill is driven by the deepest deficit. Outlier thresholds are relative to the run's own spread — raw deviations are incomparable across metrics (SSIM compressed near 100, PSNR in dB). Worst-of aggregation is already house vocabulary (`MetricMap.worst_of`).
- **Motion tolerance = motion-weighted water level:** adjusted quality Q* = measured + motion bonus, water-fill on Q*. Grounded in temporal masking (VMAF carries a motion feature; ITU P.1203 models it). Grain trap: complexity ≠ motion — grain is expensive-but-static, so a density-based motion bonus sends grainy chunks to the harvest line first, exactly what VIF guards (§82); the free wave-1-density proxy conflates them, TI from the already-linked VCA/EVCA separates them, or VIF floors veto. VMAF already bakes masking in — our own factor stacked on VMAF double-counts; PSNR/SSIM/VIF are motion-blind and are where adjustment is principled.
- **Attempts are the substrate:** every attempt stays keyed by its quality-embedded filename, so the loop consumes already-existing attempts for free before encoding anything new. Sparse updates vs the manual alternative (whole-movie CRF bisection re-encodes all chunks per iteration).
- **Greedy and order-dependent:** with a live level, the priority rule IS the algorithm — different rules converge to different quality distributions at similar sizes.

Rulings still open before any spec:

- Quality floor on the shrink path — unbounded, the loop starves the easiest chunks (config-targets vocabulary exists; fixed runs currently ignore targets).
- Which stats get the motion adjustment (and the VMAF double-count); the floor becomes a per-chunk band (motion-tolerance factor in config).
- Termination set: within tolerance, best-so-far acceptance, min-expected-gain threshold (near convergence each re-encode buys little), unreachability exit (knob range/floors exhausted → stop, report).
- Scope: single-strategy or the post-optimization winner — fixed-mode strategy comparison assumes nominally equal knobs, per-chunk deviation breaks that premise. Composes with `--scale` (massive reductions are downscale territory; knob evolution handles moderate deltas).
- What "size" is: target file size − audio size (known upfront) − container overhead = the video budget the loop steers.
- Measurement is implied by the mode (flag-semantics doctrine: measure iff consumed).

---

Adjacent but separate (same discussion, NOT folded into this item): intra-chunk quality refinement via x264/x265 `--zones` (per-frame-range `q=`/`b=`; x265 `crf=` zones silently don't work; SVT-AV1 has none — our segment+concat architecture IS its standard workaround) — a per-chunk post-convergence refinement idea, also not now. Zone mechanics docs: x264 manpage (https://manpages.debian.org — frame-based `<start>,<end>,q=|b=`); x265 docs (https://x265.readthedocs.io — `q=`/`b=` only).

---

## 104. too many `str` usages as attributes with convention

We need to check class fields, which still use `str`.

Bad examples:

- fps, fps_fraction - looks like candidates for single class with 2 representations
- resolution - actually a width and height and a name (display_name / safe_name?). Probably also with support for Crop operations or resizes.

Bad examples (added 2026-10-26):

- `Strategy.profile` (`pyqenc/models.py:400`) — the profile is held by NAME; end-consumers re-resolve the name against config profiles at every use. Can the field link the proper profile class instead? Design caution: the plan/strategy is persisted, so an embedded object needs the tolerant-load treatment (class in memory, canonical name on disk), and the config-object lifecycle vs. plan construction needs an ownership answer.

Good examples:

- include/exclude patterns - regex is text. Could probably also switch to compiled regex to make it obvious, but in general this is okeish.

See also 89.

---



## 114. e2e intent tests hang: ffmpeg 9.0.2 spins encoding the sample's chunk-3 region

`tests/e2e/test_intent_commands.py` never completes: the encode of the
sample's third chunk region hangs. Reproduced STANDALONE — the exact
ffmpeg command alone, no Python involved:

```
ffmpeg -ss 14.181 -t 13.847 -i samples\sample-e2e.mkv -map 0:0 \
  -c:v libx265 -preset ultrafast -crf 18.0 -pix_fmt yuv420p10le \
  -f matroska <out>
```

ffmpeg 9.0.2 (`9.0.2-full_build-www.gyan.dev`) burns CPU indefinitely
with a 0-byte output on this region; the first two chunk regions of
the same file encode in seconds. Points at the ffmpeg build (or its
interaction with that region's HEVC 10-bit content) — not at pyqenc:
the same command shape works elsewhere, and the real-source e2e
(test.mkv) was unaffected the same day. Candidate: pin/switch the
scoop ffmpeg version or regenerate the sample; re-verify the intent
e2e suite after. Also blocks any full-suite gate run that includes
`tests/e2e/`.

Related (2026-10-09 session): e2e tests should run rather fast, on a
premeditated source (per the standing speed rule) — not on whatever
sample happens to be around.

---

## 115. Full test-suite assessment against the QA & testing rules

Sweep the entire `tests/` tree against the steering QA rules and produce
a findings report (then a fix plan, gated on user review):

- **Pinning/characterization tests** — anything asserting file cosmetics
  (yaml text, field order, key sets/presence), internal stash state, or
  serialized forms where a round-trip/tolerance test is the honest
  contract. Drop or convert to behavior tests.
- **Underscore-surface violations** — tests importing or patching
  `_private` helpers (functions or methods); the rules allow only the
  process boundary (ffmpeg/mkvmerge runners, external shells) as the
  mock seam. Includes `patch.object(..., "_method", ...)`.
- **Property coverage gaps** — features with invariants but no
  Hypothesis `@given()` tests (happy-path/error-handling are the PyTest
  layers; properties are the search layer).
- **Coverage-type gaps** — features/modifications missing the mandatory
  happy-path / properties / error-handling structure.
- **Dead tests** — tests that pass no matter what (the failure-assertion
  check) and tests guarding bugs that no longer exist.

Note: the suite is large; the sweep is an audit, not a rewrite — group
findings by file with evidence, and let the user rule on each group
before mass changes. The §114 ffmpeg hang blocks `tests/e2e/` from
running at all until the ffmpeg version question is settled.

---

## 117. Observability research — traces/metrics for a CLI-first tool; replace the app-metrics stub

The current app-metrics (`metrics.yaml`, `AppMetricsCollector`) is a temporary stub, and it shows. Industry standard observability has three pillars — **traces, metrics, logs**. We have logs. Our metrics suck. We have no traces. And nothing is collectible externally (no Prometheus/OpenTelemetry export).

Constraint: pyqenc stays **CLI-first** (potential web UI later). Full OTel/Prometheus adoption is justified only if it ever becomes a service; while CLI, it must still be observable — with a local dump like today's `metrics.yaml`.

What the observability must answer (granular, of course):

- **how long** things work (durations), and
- **how many times** (convergence counts),
- per action (phase: audio/encoding/merge/probe…), per strategy/chain, per subaction (encode, recovery, optimize…),
- with a clear distinction between **actual wall time** (top-level metrics) and **sub-time** (parallelized flows — parts of the full time, never summable against it),
- all safely dumpable, **crash-resistant with minor allowed delta loss** (see the current `metrics.yaml` implementation).

Task: research best industry practices for standalone CLI tooling — hierarchical span/task timing (inclusive vs exclusive time is exactly the wall-vs-sub-time problem), OTel SDK in offline/local-file-export modes, what a trace-shaped local dump would look like vs the current flat dotted-key metrics — and their applicability to a local `metrics.yaml` dump. §59 (concurrent dumps) rides under this umbrella and should be re-evaluated against whatever shape lands. (Former riders §2 and §12 were consumed by the 2026-10-18 concurrency spec; the wall-vs-sub-time invariant is now stated on `AppMetrics`.)

---

## 119. Table formatting is hand-aligned everywhere — unify the mechanism (mini-research)

**Status update 2026-10-12 (decision recorded):** one INTERNAL formatter (`format_table`, `pyqenc/utils/tables.py`) won the research — rich/tabulate/wcwidth rejected (the aesthetic is ours; compound cells are pre-formatted strings regardless). The comparison tables render through it. The remainder below (re-homing the winning-limiter, measure, and key-value tables) is still open — that is §119's leftover scope. Added 2026-10-26 to the same remainder: the two hand-aligned Want/Present inventory tables — extraction's `_log_stream_table` (`phases/extraction.py:1271`) and audio's `_log_track_table` (`phases/audio.py:576`) — near-identical 3-column shapes that should share one formatter.

**Status:** needs thinking (user direction 2026-10-10)

The remaining hand-aligned tables (the winning-limiter table, the measure summary, `fmt_key_value_table` call sites) each hand-roll column alignment — `%-30s %12s %8s`-style format strings, manual padding constants, per-site width tuning. The LOOK is right (neat, aligned, terminal-friendly); the repetition is the problem.

Research the options:

- **External**: `rich.table` / `tabulate` / `wcwidth`-based helpers — do they render the same aesthetic (plain text, aligned columns, no color dependency in logs), and what do they pull in as dependencies (CLI-first, minimal-deps preference)?
- **Internal**: one common formatter (e.g. a `format_table(headers, rows, aligns)` util) with the current visual conventions encoded once — probably the default answer given the aesthetic is already ours; the research should confirm an external lib buys nothing we don't have.

Constraint: the output must stay byte-identical-ish to today's tables (the user likes them); logs go through the plain logger (no ANSI color assumptions in `metrics.yaml`-adjacent output).

---

## 120. PhaseResult redesign — base artifacts field, frozen results, naming pass

Already implemented??

`PhaseResult.artifacts` is a derived property — dataclass introspection re-concatenating the subclass's declared `Artifact` fields on EVERY access (no cache), sanctioned as "the one dynamic access". Re-investigate the design:

- **At minimum**: cache the construction (results are never modified in flight — phases build them right before exiting), or back the property with a base private field.
- **Better — invert the storage**: a base `artifacts` field on ALL phase results (it is already baked into `.run`'s decision and the external contract). Explicit typing stays, but reversed: `__init__` accepts the base artifacts list and SPLITS it into the typed fields/views per phase (extraction: video/audio/subtitle rows; chunking: chunks; etc.). Typed views can be static properties over the frozen base.
- **Frozen**: consumers should not modify results; phases construct at exit. A frozen dataclass base + statically-constructed typed views; the generic `artifacts` (or `_artifacts`) lives on the base for `.run`/the runner.
- **Naming pass**: streamlining across all `*PhaseResult` classes (`chunks:` vs `outputs:` vs `winners:` vs `merged:` vs `file:` — one convention, named per-phase but shaped uniformly).

Open questions: does the "derived, never storage" doctrine (internal ledger rows can't leak into results) survive the inversion — the split must reject unwanted rows at construction; do partial-failure paths (FAILED with some rows) fit the frozen-at-exit model; interplay with `wanted`-derivation in the template.

---

## 121. Docstring audit — bring every docstring to the universal Google-style format

Rule: ALL docstrings Google-style — one-line summary, prose, then structured `Args:`/`Returns:`/`Raises:`/`Yields:`/`Attributes:` sections (the LSP parses these for hover/parameter help). The codebase is mostly there already (the house style evolved toward it), but the sweep must find and fix:

- Missing sections (functions with args but no `Args:`; classes with fields but no `Attributes:`).
- reST-style fields (`:param x:`, `:rtype:`) or NumPy-style underlined headers that predate the convention.
- **De-archaeologize**: dated reasoning ("dropped 2026-10-09"), discovery stories ("found live when…"), and tombstones of deliberately-absent fields ("X is deliberately NOT a field…") — contract only in the docstring; the history is in commits/specs. The 2026-10-10/11 sidecar-diet cycles wrote a lot of this in.
- **De-duplicate**: field inline trailing comments repeating an `Attributes:` entry — one home; the docstring section wins when the class has a docstring.
- Stale sections (parameters renamed/removed but the docstring still lists them) — the LSP surfaces mismatches; fix as found.
- Docstrings that narrate mechanics instead of contract (summary + why/constraints, not line-by-line retelling).

Mechanics: per-file pass, no behavior changes; Pylance/Pyright hover on each symbol is the verification tool.

---

---

## 122. Names and ownership audit — public/private surface, disowned functions, project vocabulary

Scope: the whole project, every module — not only what one branch touched. Three dimensions:

- **Public/private surface.** Module top-levels and class members form each module's external contract, and the project wants a MINIMAL contract (coding-standards: "only truly necessary functions should be public"). Many top-levels look internal/implementation-specific but carry no underscore (e.g. `LimiterSummaryRow` — a persisted-form row of one phase's summary table; who outside the module would ever import it?). Rule of thumb: nothing outside the module consumes it → `_`.
- **Disowned functions** (module-level functions and constants). Code style: "Disowned functions are strongly discouraged. We use OOP approach. Mechanics should be owned by the related class, not written as standalone functions operating on external state." The exceptions are narrow — a helper used across modules, or a seam that keeps logging uniform between phases. For every module-level function and constant: one consuming class → it becomes a method / `staticmethod` / class attribute of that class, private unless something else needs it; used by several modules → it may stay disowned and public.
- **Vocabulary.** The project has an established vocabulary (attempt/winner, probe facet, fingerprint, sidecar, measure vs evaluate→measure, presence/listing, encoding workspace vs encoded dir, …) — names should USE it. Drifted synonyms and generic names (record, item, result, info where a domain word exists) are the smell.

How to decide each symbol — record the evidence in the table: its consumers in the package (which classes, which modules), its consumers in the tests, and whether tests reach it directly. A private member is not a test surface (agent-testing.md): where tests call or patch a function that becomes private, they move to the public surface (`Phase.run()`, the API, the CLI) with the external boundary faked. Where a property suite needs to call a pure function directly with generated inputs, that is the one reason to keep a single member public (candidate shape: a public `@staticmethod` on the owning class).

Known instances (2026-11-28, from reviewing the chunking rework against main — the starting point, not the whole audit). The first two are DONE (2026-12-01): the scoring, the splitter and the window builder are members of `ChunkingPhase` (`split_boundaries` a public `staticmethod` — the property suite calls it with generated inputs; the rest private), the constants are private class constants, `chunking_split.py` is gone, and the tests reach the method through `ChunkingPhase.run()` with only the decode boundary faked (`tests/fixtures/scenedetect_fakes.py`).

- `phases/chunking.py`: `SCORER_ONLY_THRESHOLD` and `CONTENT_SCORE_METRIC` (one use each, inside the scoring); `content_scoring` and `build_chunks` — module-level functions whose only consumer is `ChunkingPhase`. DONE.
- `chunking_split.py`: a whole module with one consumer, `ChunkingPhase`. It was a separate file for a splitter shared by two scoring modes; one of them is gone. DONE.
- Correct as public, for calibration: `HAMPEL_LOOKBACK` (config bound, CLI, splitter); `parse_frame_timestamps` and `count_frames` in `utils/timestamps.py` (the chunking and the probe phase).

Process (explicit): produce a TABLE first — current name, proposed name (public→`_private`, move to the owner class, or unchanged), reasoning — one row per symbol, grouped by module; the user audits and approves; only then the implementation sweep. No drive-by renames.

---

## 132. Merge swallows measurement failures — dataless summaries stay green

**Status:** needs thinking (reachability census 2026-10-17, surfaced by
the ruler-less table discussion)

`MergePhase` catches `(OSError, ValueError)` around `_measure_quality` (merge.py, the "Could not measure quality" warning) and keeps the merged output with `metrics_dict = {}`. If every strategy's measurement fails this way, all summary rows persist empty, `_select_anchor` returns None, and the ruler-less comparison table renders in a green run — plus the empty summaries are baked into `merge.yaml` for replays. Asymmetric with encoding/optimization, where the same measurer's exceptions fail the phase before any table (and `_finish_measurement` also builds the plot, so even a matplotlib failure after a successful parse erases the metrics at merge while crashing encoding). Direction: fail loudly, matching encoding's semantics — recovery reuses the complete merged outputs and re-measures only, so the rerun is cheap.

---



## 134. Names and constants

```
CROP_SOURCE_MANUAL = "manual"
CROP_SOURCE_DETECTED = "detected"
```

looks like a candidate for either enum, or specific site ownership.


```
# Directory names for phase output
EXTRACTED_DIR          = "extracted"
ENCODING_WORKSPACE_DIR = "encoding"
ENCODED_OUTPUT_DIR     = "encoded"
AUDIO_OUTPUT_DIR       = "audio"
MERGED_OUTPUT_DIR      = "merged"
MEASURE_DIR            = "measure"
```

Candidates for phase classes ownership?


```
DEFAULT_SCREENSHOT_COUNT  = 20
```

single source of truth should be the default config?


```
TIMESTAMPS_FILENAME = "timestamps.txt"
"""Filename for the per-frame PTS timestamp index produced by ExtractionPhase."""
CHAPTERS_FILENAME = "chapters.xml"
"""Filename for the extracted chapter edition produced by ExtractionPhase."""
```

Extraction phase ownership?

```
CHAIN_FILENAME_SUFFIX = " chain="
```

audio phase ownership?

```
FFMPEG_ARG_INPUT    = "-i"
"""ffmpeg input-file flag."""
FFMPEG_ARG_MAP      = "-map"
"""ffmpeg stream-map flag."""
FFMPEG_ARG_SEEK     = "-ss"
...
```

FFMPEG runner class ownership? Also, doesn't look like worth the constants, just a command building, no reuse. Not a magic constant either - just syntax of the ffmpeg.
much more concise when cleanly built right inline.

```
FFMPEG_MUXER_
```

those are more interesting. It is part of pyqenc setup, not just syntax. Which muxers exactly we want to use. Need to think better. Probably, worth a dict const, to be used in ffmpeg runner.
a dict of type -> muxer, like image/png -> image2? need to check usage sites. Similarly with extensions.

```
SELECTOR_KEY_
```

need to check usage. not sure if we need those at all. Initial intention for selector was plain regex over a well-formatted stream's display name, so `lang=(rus|eng)` is not a
language selector, rather a plain regex matcher.

!!! Need to review constants and re-judge. Constants.py is a place, where we store things that we expect to tinker with, or where they are used for multiple modules
If constants are used for a single module - they should belong there. If they are not tunables (like, ffmpeg args - they are the external tool syntax, not pyqenc tunables)
- they shouldn't be constants probably.

---

## 138. (fast) Screenshotting uses legacy positioning

It looks like screenshotting uses legacy frame_num based positioning, and an approximate at that.

We've changed all project to use timestamp-based positioning (including for chunking).

Need to check if timestamp-based positioning is suitable for taking screenshots at exact locations, assuming the video metadata isn't distorted (including PTS and framerate).

---

## 135. Measure sidecars are outdated

Measure cli intent uses sidecars with wrong fields namings and excessive, unnecessary fields. Need to compare measure sidecars to other phase sidecars and artifact sidecars.

Also measure.py in general looks like using outdate names, before glossary, like `_run_metrics` feels completely wrong. We agreed on `measure` wording.

`measure` intent should really become a phase and reuse the same mechanics, like other phases - including job providing config. Not part of auto, a separate branch, but still
reusing the same mechanics all the other code uses.

Need an assesment on feasibility.

---

## 136. Encoding needs rework

We've introduced explicit contracts and non-nullability in most places.
We've introduced explicit phase dependencies
We've introduced unified phase.run runner.

All of those give explicit code contract.

But encoding.py ignores most of that. Doing nested ifs, using optional args it then fights.

Like:

```
    phase_recovery:   _PhaseRecovery | None                                  = None,
```

Recovery is a mandatory step. Not sure if in this format, but is a mandatory step. We don't need to fight for it, to re-check if its present.

Like:

```
_assert_one_winner_per_chunk
```

we must guarantee we do have a winner per chunk, but is it the proper way? Don't we already guarantee by construction? don't we already have chunks from chunking phase and winners from encoding phase?
don't they use the same ids (start/duration)? so why such a piece of ugly code?

also, encoding feels like wrapping the wrappers in wrappers, instead of directly calling what needs to be done. Probably a legacy of old implementation.

And I have questions to basically every step - winners recollection, stats recalcs, winners producing execution.

To put it simply - encoding.py needs a full review for simplification.

---

## 137. Logging strategy format ownership

```
                        logger.info(
                            "%s%s%s (%d of %d): starting merge — %d chunks",
                            BRACKET_LEFT, strategy_name, BRACKET_RIGHT,
                            pending_idx, pending_count, chunk_count,
                        )
```

Strategy display name, being logged in brackets - should be owned somewhere uniformely for all similar logging (probably already have a func in logging).

Requirements added 2026-10-26 (user): ONE function, accepting the STRATEGY ITSELF (not a bare name string — the object, so the display form is derived in one place), always formatting with the proper brackets; ALL logging facilities must use it for the strategy display name. Current state: the `fmt_chunk*` family (`utils/log_format.py:200-213`) owns the bracketed prefix for chunk lines (visual-hash emoji included), but other sites hand-roll `{BRACKET_LEFT}{name}{BRACKET_RIGHT}` directly — `merge.py:798/805/828`, `encoding.py:2011` — and plain-name log lines (e.g. optimization's `pruned: X — dominated by Y`, `optimization.py:1432`) format ad hoc. Sweep target: every strategy-mentioning log line goes through the single formatter. Open: per-site choice on the visual-hash emoji (chunk lines yes, merge/summary lines probably no) — the formatter should own the bracket form either way.

## 139. Round-trip property trips filter_too_much on low-CPU machines

2026-10-19, surfaced while gating the §79 refactor (unrelated to it — reproduced
identically on unmodified code): `tests/test_app_config_properties.py::TestAppConfigRoundTrip::test_scalar_fields_survive_round_trip`
fails deterministically under seed 21356150877959716566173950146632100797 on
this 4-CPU machine. The strategy draws `concurrency` uniform in 1..16 and the
test `assume`s `concurrency <= os.cpu_count()` — a 75% discard rate that trips
Hypothesis's `HealthCheck.filter_too_much`. Generation-side fix candidate: draw
`concurrency` from `1..cpu_count` directly (no assume), or suppress the health
check for this test. Same statistics-based health-check family as the
load-dependent DeadlineExceeded flakes the suite used to have, but deterministic
per-seed.

---

## 141. No CLI way to discover available strategies (profiles/presets)

The user must name strategies as `profile[+preset]` patterns (`--strategies`, `cli.py:299-304`; format and wildcard rules documented only inside `default_config.yaml:28-31`), yet the CLI offers no way to SEE what can be named — available profiles, per-codec presets, default presets, or what the default `strategies:` selection (`default_config.yaml:30-31`) actually expands to. The only in-CLI listing is error-driven: a wrong profile name raises "Available profiles: …" (`app_config.py:764-774` — names only, no presets, no defaults). Otherwise the user has to open the config yaml — not user-friendly.

**Questions to think about:** a listing subcommand — `pyqenc config show`? (`config` today is only the copy workflow, `cli.py:675-715`.) What to show per profile: codec, presets, default preset, plus the resolved default strategy selection? Teach the pattern syntax (wildcards `h265*`, `*+*`) there too?

---

## 142. Flag-transition adaptation semantics per phase — winner-wipe on unmeasured→measured fixed rerun, and a change-adaptation matrix doc

Observed live 2026-10-21 (§83 rework e2e):
rerunning an UNMEASURED fixed work dir with measurement on triggers the optimization
phase's winner-wipe — sidecar-less winners are unverifiable, so they are deleted and
rebuilt from the attempt substrate (attempt pick-up re-measures in place, never
re-encodes — 108/108 healed, zero encodes). For search runs that wipe is clearly right
(no info to validate; reproducing from attempts is cheap). For the fixed
unmeasured→measured transition (same everything else) it is plausibly fine as a
safe-guard — we have no winner-remeasure, only attempt-remeasure — but it deserves a
conscious ruling. The reverse transition (measured→unmeasured) deletes NOTHING:
attempt-aware completeness accepts the sidecar superset, all phases reused (verified
live, `fixed-both-downgrade.log`).

**Questions to think about:** is the wipe the right call for the fixed transition, or
should sidecar-less winners survive until the encoding replay replaces them pair-by-pair?
Broader: we lack a written map of how each phase adapts to every input CHANGE (plan
flag flips — measure/optimize/fixed-vs-search/quality, sampling, targets, crop,
re-chunk) — which artifacts get invalidated, wiped, or reused per phase. That matrix
should be a doc (a "phase change-adaptation matrix" — per phase × per change: reuse /
re-measure / re-encode / wipe), authored from the invalidation ladders + verified
transitions like the four in the §83 rework e2e.

---



## 145. structlog

Use structured logging? With context vars.
https://www.structlog.org/en/stable/

---

## 146. (fast) Recovery-line class flag — silence it for JobPhase

- `Phase.run` emits the recovery line unconditionally (`phase.py:546` → `log_recovery_line`, `utils/log_format.py:160`), and the same string is the single source of truth for `PhaseResult.message` (docstring contract: callers assign it directly).
- For JobPhase the line is pure noise — nothing meaningful to recover:
  `Recovery: 1 total, 1 wanted (0 complete, 0 partial, 1 absent) — nothing to reuse`
- Proposal (user, 2026-10-26): a class flag on `Phase` disabling recovery logging, `False` for JobPhase. Design bit: does the flag gate only the LOG call (message assignment stays — recovery summaries may feed other surfaces) or the whole summary? Other trivial/banner-less phases may want the same treatment — census before settling the default.

---

## 147. Long-job visibility — starting/finished lines + count-based progress bars for silent phases

Evidence (user, full-movie auto run, 2026-10-10):

```
17:57 [INFO] Recovery: 13 total, 13 wanted (7 complete, 0 partial, 6 absent) — resuming
18:02 [INFO] ✔ Extraction complete: 13 artifact(s) extracted
```

- 5 minutes of extraction work with zero intermediate output: no per-artifact starting lines, no count-based progress bar — the user is kept blind during long jobs.
- The count-based bar doctrine already exists (ONE advance per item finalization, weighted by the item's duration; duration-based is for fine-grained jobs like merge/measure) — extraction's artifact materialization fits the count-based shape exactly.
- Layering with §60: §60 asks for DEBUG start/finish lines on every long job and external call (developer visibility); THIS item is the user-facing layer — INFO start lines for long jobs and progress bars over itemized work. Open design question: the mechanism home (phase hook vs. runner facility), not per-site ad-hoc logging.
- Confirmed silent so far: extraction + audio (2026-10-28); audit the rest.

Direction fixed (user, 2026-10-28): replicate the encoding/optimization INFO shape in extraction and audio —

- ONE phase-level starting line, emitted right before actual task processing begins (after recovery/plan previews): the model is `Starting encoding: %d pair(s) to encode, %d already complete` (`phases/encoding.py:2264`) and its optimization twin (`phases/optimization.py:868`).
- Per-task finished lines stating exactly what finished, after each task — the model is encoding's winner line family (`fmt_chunk_final` call sites, e.g. `phases/encoding.py:1388`).
- Why both phases qualify today: all per-item work is DEBUG-only — extraction materializes tracks (`phases/extraction.py:1124`), subtitles (`:1020`), attachments (`:1058`), chapters (`:1206`), timestamps (`:311`) silently; audio produces chains silently (`phases/audio.py:511`). The INFO surface is plan previews only — extraction's `Materialization plan:` (`phases/extraction.py:724`), audio's `Sources: %d (track, chain) output(s) to produce` (`phases/audio.py:499`) — then silence until the Phase.run closer (§108).

**Questions to think about:** how the starting line layers with the existing pre-work tables (streams/tracks Want/Present, selector, materialization plan); does the count-based progress bar (the original ask above) still ride along once starting+finished lines exist, or do the lines suffice; the mechanism home (phase hook vs. runner facility) stays open.

---

## 148. Extraction stream table — lighter glyph for virtual (non-materialized) streams

- `_log_stream_table` (`phases/extraction.py:1271`) marks Present with `SUCCESS_SYMBOL_MINOR` (`✔`) for every COMPLETE row, but its own docstring states the asymmetry: the video row's Present means "index extracted" (real work), audio rows are "pure virtual" — nothing materialized.
- Proposal (user, 2026-10-26): a different, lighter sign for non-materialized streams — e.g. `✓` vs `✔` — to show those are still wanted, but lightweight (virtual pass-through).
- Considerations: a new glyph enters the user-curated glyph vocabulary (see the ◆/◎ doctrine in the unified summaries); `constants.py` is the glyph home. Audio's track table (`_log_track_table`, `phases/audio.py:576`) has the same ✔-for-everything shape — if virtual gets a glyph, both tables should agree (DRY ride-along: §119 remainder).

---

## 149. Progress-bar finalizer line — status summary after finish

- During a run the action bar carries rich details:
  `Merging |███...███| ▄▂▂ 60% in 4:33 (~2:50, 0.0%/s) 240.1 out of 397.3 (✔ 0  ⏭ 1  out of 1)`
  On finish the line collapses: `Encoding |███...███| 100% in 3.3s (0.30%/s)` — the status counts vanish exactly when they matter most.
- Proposal (user, 2026-10-26): an extra finalizer line on completion with the same details — how much was completed, how many of each status; "basically the same text, just a finalizer line, like `Completed: {final_status}`".
- Mechanics live in `pyqenc/utils/alive.py` (BarAdvance owns the `(✔ …  ⏭ …  ✘ …)` text); whether alive_progress's exit/finalize surface can host the extra line vs. logging it ourselves right after the bar closes is the design bit.

---

## 150. Optimization phase — print the test-chunk list?

- The phase test-encodes a derived subset of chunks (the concept is named in-code: `test_chunks`, `phases/optimization.py:110/295`), but the chosen chunks are never SHOWN — the user cannot tell which chunks the per-strategy verdicts are based on.
- Question (user, 2026-10-26): should the phase print the test-chunk list? Not key params — the list is derived, not an input. Candidate placements: when starting processing (its own line/block after the banner) and on fast-exit (where test encodes are skipped entirely). Which of the two, or both, is the open part.

---

## 151. Specs rearrangement

- Move specs from `.kiro` into just a specs folder.
- There are also some `plans` from zcode works, which didn't become full specs. They should probably also be moved into specs folder into properly named subfolders.
- Reasses if some of specs should be archived already.

---

## 152. Target-profile calibration breadth — more source encodings

- FINAL CONVENTION (settled 2026-10-30 after the v4/v5 comparison): every bar = the h265-crisp anchor's own measured level. Per-bar derivation RECIPE for re-evaluation on new sources — run the anchor fixed encodes (`pyqenc video <src> --strategies h265-crisp -q {14,18,22,26} --no-optimize -y`, one work-dir per anchor), then from each run's per-chunk attempt sidecars + merged sidecar compute: (a) vmaf target = the anchor's MERGED vmaf-p10 (no vmaf-med bar: p10 ≤ median per chunk, and the p10 level exceeds the p5-median level — a med bar could never bind); (b) psnr/ssim/vif targets = duration-weighted p5 of per-chunk MEDIANS (weight = frame_count); (c) psnr/ssim/vif floor safeguards = INTERPOLATED duration-weighted p05 of per-chunk MIN stats (sort by value, accumulate frame weight; where the 5%-of-frames mark falls inside a chunk's weight span, interpolate proportionally toward the next value — no snapping to one scene's exact number; floors must actually bind, not sit idle). Before committing any bar change, size it with a simulator over the calibration data (per-chunk metric-vs-CRF interpolation + exponential size fit; the 2026-10-30 one predicted real outcomes within 0–4%). Validation loop: one search run per profile vs its fixed-CRF baseline in a reused work-dir (stored attempts re-judge [reused] — cheap). v4-vs-v5 on the reference sample: honest merged floors → 433/409 MiB (floors idle — measured mins sat 1.7 dB above dead bars) vs interpolated p05 floors → 442/424 MiB (floors pinned exactly: psnr-min 42.85 vs 42.8, vif-min 88.3 vs bar; winning-CRF distributions unchanged — the cost sits in the worst tail only). Experiment history: merged-copied bars too tight (chunk medians sit below global medians — 50–63% fail at anchor); p25/p10 quantile set → 598 MiB (floor lift of long hard chunks dominates size); honest-honest → sim 827 (global medians are the tightest median bars); vif tilt rejected (double-counts — the crisp calibration IS the crispness weighting).
- Animation compresses atypically (flat areas, no live grain). Collect the same 4-anchor calibration from live-action and grainy sources and check how far per-profile bars should shift — per content-type profiles (`anime-high` etc.) are the natural config answer if the spread is large; the dict-merged `target_profiles` already supports them.
- Open from the original §21 discussion: the plain-h265 vs grain-tuned (h265-crisp/aq) comparison at the same anchor CRFs — where VIF bars deserve slack for grain-preserving profiles.
- Floor-stat switch (2026-11-01 sampling experiments): min floors are sampling-volatile (per-chunk worst-chunk drift 0.5–2.5 with vif-min worst and non-monotone; the merged verification view drifts +2 to +11 at s≥50 — optimistic over-acceptance at the final gate), while p10 is reliable at any sampling (per-chunk drift ≤0.53, std ≤0.5; medians ≤0.15; the one already-p10 target, vmaf-p10, self-stabilizes at its bar at every sampling). DECISION DIRECTION: switch the psnr/ssim/vif floors min → p10. Floor mechanics = the §152 recipe with p10 in place of min: interpolated duration-weighted p05 of per-chunk P10 stats (weights = frame_count) — lands 2.2–4.2 stat-units above the old min bars, so floors keep binding rather than idling. Medians and the vmaf target (anchor merged vmaf-p10) keep their existing mechanics — re-derivation on post-skip sampling-1 data reproduces every shipped bar to 0.1. Proposed values from the 2026-11-01 anchor re-runs (to apply to `target_profiles`): ultra psnr-p10 47.6 / ssim-p10 98.8 / vif-p10 94.4; high 45.2 / 98.1 / 91.5; medium 43.0 / 97.3 / 88.5; low 41.2 / 96.7 / 85.8; all medians and vmaf-p10 bars unchanged.
- Open decision — bar safety margin: ground-truth re-judging (s=1 measurements of winners chosen at s>1) shows winners park AT bars with acceptance_delta margins (0.05–0.3) thinner than the ±0.1–0.5 per-chunk measurement noise, so ~13/108 chunks under-deliver some bar at ground truth — the same count at s3 and s100 (the reading floor keeps noise flat; capping sampling does not fix it). An explicit +0.25–0.5 margin on floors (and possibly medians) would buy ground-truth robustness at a size cost; quantify with the simulator before applying.
- p10-only target set TESTED (2026-11-01, search re-runs at s1/s3/s10 on the same work dir): all four p10 bars bind exactly at every sampling (worst-chunk delivery identical across samplings) — p10 is reliable to target. But p10-ONLY is NOT quality-equivalent to the old profile: with medians removed, delivered per-chunk medians sink (psnr 46.4→45.5, ssim 98.6→98.3, vif 93.5→92.2 worst-chunk) and mins sink further (vif-min 88.3→85.8), for −8% size — the median bars were the binding constraint on many chunks. Verdict: keep the median targets and switch only the floors to p10 (the proposed values above); p10-only is a coherent cheaper tier, not a replacement. Note the semantic shift: a p10 floor guarantees the p10 level, not the min level — delivered mins float 0.8–5.7 below the p10 floor values.
- TRIPLE-STAT LADDER TESTED (2026-11-01, same protocol — min + p10 + med per metric; vmaf med excluded: derived 94.8 < its p10 95.3, could never bind; vmaf-min 92.7 derived fresh): delivers the design intent at ~+1% size vs the old profile (445/437/438 MiB at s1/s3/s10) — every bar binds, every delivered stat ≥ its bar at every sampling, spreads across samplings 0.00–0.51 (mins ≤0.51, p10s ≤0.16, meds ≤0.01); the vmaf-min bar lifted the previously uncontrolled worst vmaf chunk (92.0 → 93.0+). Binding structure (chunk finals): ssim-med 46-48, vmaf-p10 36, psnr-med 10-11, psnr-p10 5-7, vif-med 4-5, mins 1-2 each — stable across samplings; vif-p10 never limited a winner and delivered with the most headroom (91.85-92.01 vs 91.5) — the one candidate to trim, though it is the volatility insurance for vif-min. Candidate final profile shape: min+p10+med ladders for psnr/ssim/vif, min+p10 for vmaf.
- acceptance_delta DERIVATION (2026-11-01, applied: vmaf 0.15 / psnr 0.24 / ssim 0.07 / vif 0.25; was 0.15/0.30/0.05/0.15): collect same-chunk, same-recorded-sampling attempt pairs one granularity step (0.5) apart; per metric-stat take |Δ|; acceptance_delta ≈ p50 of the TARGETED stats' distribution, guarded by delta ≤ 2×p25 (an accept must never span two further steps); ssim rounds to the 0.01 grid (narrow scale), others 0.05. The old ssim/vif values sat below p25 — the early-accept window almost never opened for the dominant binding stats, so those chunks paid a confirmation attempt.
- comparison_range DERIVATION (2026-11-01, applied: 16/20/5/21, anchored ssim=5): only the RATIOS matter (a uniform rescale cancels in every score comparison); ratio basis = max over targeted stats of the p10-p90 span of per-attempt values across the operating region. The measured ratios (3.2:4.1:1.0:4.1) confirmed the previous picks (3:4:1:4) within ~5% — values snapped for provenance.
- When a new metric lands (SSIMULACRA 2 — §154) or a new content type shifts the operating region: re-derive BOTH constants from the calibration run's attempt sidecars (pair data for the delta, value spans for the range) — never hand-pick.

---

## 153. docs/quality-targeting.md — full rework

- The doc got a light touch in the target-profiles landing (the stale "Recommended target set" block became "Target profiles"), but needs a full rework: structure around profiles first (the default UX), raw pairs as the advanced path.
- Add some internet research on measured-quality encoding practice (per-title encoding lineages, VMAF/PSNR/SSIM/VIF guidance from published encodes) to ground the guidance numbers instead of only our single-source calibration.

---

## 154. SSIMULACRA 2 measure

According to its repository - it has one of the highest correlations with percepted quality, higher then vmaf. Also, VMAF is rather expensive to measure (comparable with encoding time - and for search mode that is a critical disadvantage).
While other current metrics - SSIM, PSNR, VIF - correlate badly with human perception.

Another huge point for SSIMULACRA 2 - it is tune for texture retention (and even gives a bit of slack for extra added noise).

Question is - if we can add it to pyqenc and what is the price of that. We cannot ask users for modified ffmpeg build. There looks to be some python packages.
Also it looks like ffmpeg can be used for frames decoding, and those raw frames can be thrown into SSIMULACRA 2 lib for scoring.

Problem - currently we run all metrics in single decoding (single full video reading; potentially from network location, so number of full reads does matter).

Consider the same approach for all metrics? Mutually exclusive vmaf / SSIMULACRA 2 ?
I.e. if vmaf and not SSIMULACRA 2 - try to run all via ffmpeg
If SSIMULACRA 2 - try to run all via raw frames (or whatever approach looks feasible).
But if both SSIMULACRA 2 + VMAF - 2 runs only?

Finally, we need to pick which metrics to use by default - for this we need to measure the time needed for the measures and collect reviews. We might even want to reduce our default targets sets.

One more matter - measuring currently takes a lot of time, so we use fine-grained duration based progress reporting. Need to retain it, if possible for SSIMULACRA 2.

no vapoursynth or other extra dependencies by default. Any extra dependency needs approval.

---

## 155. VMAF on GPU

can we run vmaf on gpu? To speed up the measure significantly and offload it from CPU? What is required for that?

no custom ffmpeg builds allowed. Should safely fall back to CPU-based on failure / lack of capability.

---

## 157. pyright drift — 25 errors in visualization/metrics utilities

- 2026-10-31 check (`uvx pyright --pythonpath .venv\Scripts\python.exe pyqenc`): 25 errors, 0 in app_config/cli/models — all in `utils/visualization.py` (22: matplotlib/pandas stubbing — `Axes`/`MultipleLocator`/`Line2D` not-exported families, min/max over pandas generators, one possibly-unbound), `quality_metrics.py` (2: `.clip` on float), `utils/alive.py` (1).
- Baseline was ~5 residues (§80 era, 2026-10-11); the growth is pyright/matplotlib-stub drift under unpinned `uvx`. Not a merge gate (the gates are ruff+ty+pytest); decide whether to pin a pyright version and clean, or drop pyright from the rotation.

---

## 159. Reconsider invalidation model

We have 2 decision points:

- Artifact completeness (complete, partial, absent...)
- Artifact reproduction way - intermediate results acceptance, re-measuring, re-producing

Current approach is - save settings with which previous things were produced. 2 points:

- Phase sidecar - for settings, affecting full phase
- File sidecar - for things affecting the specific file.

One of tricky examples is the sampling value. For fixed run - it affects only measurements. For search run - measurements directly affect results, so sampling change == invalidation (winners / merged).

Also, we have a weight of invalidation:

- Winners invalidation is pretty much 0 (hard-links from attempts).
- Attempts invalidation are costly (should only be invalidated on encoding settings change, which affect how the attempt itself is produced).
- Attempts re-measuring is in the middle - VMAF measuring are quite costly, but encoding is more costly normally.
- Attempts replay (same as winners invalidation) - is cheap.
- Audio re-production is basically cheap (compared to video flow).

The question is - currently we have to know effect of each setting at each place. Here I mean mostly encoding (attempts + winners) and merge. This is rather tricky.
Maybe we should try to reduce that and preserve not the settings themselves, but rather the input qualities. In particular for merging phase. Input qualities there
are the qualities of winners. And not even full qualities, but probably file qualities and the set itself (scenes). I.e. if any of winners changes (externally observable change - date / size / namings) - then the merged file should be re-produced. Basically, new_fingerprint_inputs!=preserved_fingerprint_inputs -> re-produce.
Without diffucult settings analysis. We can reduce decision points by 1. Keeping the re-measure decision of merged to settings probably (sampling).

But. Can we apply such approach anywhere else? Encoding? Maybe a fingerprint of producing settings? Problem is that that should probably be per-file.

Need to think this over. If this would simplify things? If this will give easier decision points? We partially already have this implemented with strategies fingerprinting.
Just maybe extend to the concepts of re-producing vs re-measuring?

And the key difference is settings (global) vs input-based (dependencies of the phase).

Rider (2026-11-03, from the §133 design rounds): attempts gain the probe fingerprint as a
recorded sidecar field (which pixel-shaping facts produced them) — record-only for now, ladder
behavior unchanged. The revision this item wants should use it: preserve or demote attempts on
pixel-shaping key changes where the old products remain meaningful, instead of the force-wiped
whole-namespace outcome (user: wiping encoding investments is the least favorite behavior;
attempts are the costly layer per the weight list above).

Rider (2026-11-07, found live in the §140 exp7 rerun): `Strategy.fingerprint` hashes the whole
embedded codec object — including fields that never reach the encoder command (`default_preset`,
`presets`, `quality_label`). Consequence: shipping the av1 `default_preset` change ("3"→"4")
invalidated the strategy-args fingerprints of explicitly-pinned strategies (`av1+1..+4`) whose
resolved commands were byte-identical — the shared-namespace guard demanded a full `--force`
wipe for a config-context drift. A chunking-threshold change was FIRST suspected and is innocent
(fingerprints identical at 24 vs 21). Fingerprint composition should cover only the resolved
command inputs (or exclude non-command codec fields); worked around manually by patching the
persisted optimization.yaml tokens to the freshly computed values (attempts were provably not
stale).

---

## 161. CLI subcommands lack proper description

They currently hold all their arguments, but not explanation to human. Like, what is `video` for? or `extract`?
No examples too. Everything is put at the main level `pyqenc -h` only.

---

## 163. (unlikely) Full-search mode — per-chunk strategy selection instead of the global optimization pass

Idea (user, 2026-11-13): today optimization selects the winning strategies once on its
test-chunk basis; a "full search" mode would move that selection into each chunk's
winner search — every chunk searched under all configured strategies, the per-chunk
winner differing by preset/profile, not only by CRF. Dark/blurry scenes are the
expected beneficiary (content the global winner mistreats gets locally-better tuning).

- Gain estimate at recording time: ~5% total size.
- Against: encoding work multiplies by the strategy count (each chunk × each strategy ×
  its CRF search), and the rework spans optimization/encoding/merge/limiter. Verdict at
  recording time: not appealing — unlikely.
- Merge feasibility gate: mixing chunks encoded with different settings merges fine for
  h265/av1 (parameter sets travel in-band per block) but breaks h264 (§52 — single
  codec-private-data instance; private-codec-data exceptions, unplayable merge, observed
  live). Cross-codec winner mixing is not mergeable at all (mkvmerge append requires the
  same codec) — per-chunk selection has to stay within one codec family: either the
  codec stays a global decision with only preset/profile varying per chunk, or the mode
  is h265/av1-only outright.
- Substrate partially exists: search + `--no-optimize` already runs per-chunk searches
  for every configured strategy (that is where §52 surfaced) — but it selects and merges
  per strategy, not a per-chunk cross-strategy winner; the missing pieces are the
  cross-strategy per-chunk election and one mixed merge.
- Cheaper competitor for the same symptom: the §47/§162 encoding-scene chunking
  direction — once heterogeneous chunks are split, the existing per-chunk CRF search
  already adapts per chunk within the winning strategy (the §140 dark-chunk-dragged-to-
  CRF-floor archetype). Per-chunk strategy choice only adds value where a different
  preset/profile — not just the knob — wins locally on homogeneous content.

See also 52, 47, 102, 162.

---

## 165. h265* profile comparison — split by content class (anime / grainy / typical)

The tune-carrying profiles h265-crisp-grain and h265-crisp-animation (block prepared
2026-11-19, pending paste into default_config.yaml) join the h265* set. Which profile wins
is expected to depend on the content class — run the comparison three times, once per
class: hand-drawn animation (line art), grainy/noisy live-action, typical clean
live-action. The base h265 profile rides along as the baseline arm.

Origin (2026-11-19, bitstream forensics on a reference 4K AI-upscaled anime encode): its
crisp edges come from x265 slower + tune animation + SAO ON at 0.099 bpp — sharpness from
light quantization and precise partitions, not from filter toggles. Our h265-crisp keeps
SAO off; whether that helps or hurts per class is exactly what this comparison should
show. A "reference replica" arm (animation tune WITHOUT no-sao, preset slower) is a
candidate extra for the anime leg.

Experiment shape: optimization-phase strategy comparison over the full h265* set per
class; experiment docs per the established format (cost + per-metric tables, one file per
run). Target outcome: a per-content-class verdict, possibly ending as per-content-class
default strategy guidance.

See also 82, 140.

---

## 166. nvenc hevc - try tune uhq + spatial_aq 1 + main10 profile + bf 4 + lookahead 20-32

Need to give nvenc another chance, especially for animation. Test it against software h265.
Add guidance to docs.

---

## 167. try to make a crisp av1 for anime

something like:

ffmpeg -i input.mkv -c:v libsvtav1 -crf 22 -preset 5 -g 240 \
-svtav1-params tune=0:enable-restoration=0:film-grain=8:film-grain-denoise=0:enable-overlays=1 \
-pix_fmt yuv420p10le -c:a copy output.mkv

might work. We need to create a better av1 for anime-style content.

---

## 168. another thought on full optimization (attempt-level) - semi-full on exhaust

A config-gated option to do a semi-full optimization. If chunk attempt exhaust without achieving user-set targets - allow searching via alternate profiles of the same codec.
Also gated by codec capability to intermix segments (h265 and av1 looks capable; h264 - no).

Example: we have a dark chunk. Standard h265 won optimization phase (better size on test population). But on this dark chunk it never reaches needed targets.
Solution: (gated) search other h265 profile - say, we have h265-aq and h265-crisp - try them at highest possible quality - if pass - start the search for optimal. From optimals - compare sizes and pick best.
If no alt passing profile - still exhausted (but could maybe pick a one closer to passing from all the attempts).

Idea from 2026-11-21 research, where h265-aq was definitely superior on dark scenes.

---

## 169. `chunking.min_scene_length` — accept frames, seconds, or a duration string

SceneDetect's `min_scene_len` takes three forms: int = frames, float = seconds, str = a duration. Ours is an int in frames only (2026-11-23 ruling: keep it that way for now — the splitter's legality check is a frame count, and the validated operating point, 15, is a frame count).

Needs thinking before widening: one canonical internal unit (frames, derived from the source's own frame period) with the other forms converted at config load; whether seconds mean anything to the end-user when the same value also bounds per-chunk statistics; how a seconds value rounds to frames.

---

## 170. Statistical splitter — cleanliness review. EXPERIMENTAL; a few sanity touches, no complex optimization

Status: the tree-like splitting on scenedetect content values (`ChunkingPhase.split_boundaries` in `pyqenc/phases/chunking.py`) is EXPERIMENTAL — review it as a whole before it is trusted. The points below are the known ones; there are probably more. Scope (ruled 2026-11-23): a cleanliness review, not a performance project — a few sanity touches; no complex optimization for the sake of a few seconds.

Known points:

- **The descent repeats work at every split.** Each chunk copies its slice of the content trace and of the significance and sorts ALL its frames by content score — although only frames clearing the significance bar can ever win — so each level re-sorts most of its parent's range. Sanity touch: one candidate order for the whole trace (the qualifying frames by content score); each chunk takes the first candidate inside its legal zone. Same decision, no per-chunk sorting or slicing. The lab version (`tree_descent_cher`) additionally recomputes the whole significance per chunk.
- **The sliding scorers take a sub-list per frame** (each Hampel z — backward and forward — slices and sorts its window twice; the centered-average jump slices and sums its window). Left as is by the scope above: each frame is visited once, and a maintained ordered window would buy seconds at the price of real complexity.

The significance is defined as a whole-trace function and computed once (`algorithm.md`, Step 1); there is no per-chunk notion in the code. Its exactness for every legal candidate rests on `min_scene_length` exceeding the lookback — with the inclusive right edge of the legal zone (2026-12-01), equality would let a chunk's last legal candidate be scored against the next chunk's first frame — and the config bound, on load and on assignment, is what guarantees it.

Review still owed (user, 2026-12-01): the splitter as a whole, against the points above.

For scale — measured on the 92-min source (under machine load): 8.9 s total, the descent ~4.5 s of it (1,677 chunks; 2.0M frame slots sliced + sorted = 15.4x the trace, while 866 frames = 0.65% could ever win) against an hour of decode.

2026-11-25 extra thoughts:
- our moving average looks to be incorrect with still opaque value (diff) for significance. What if we do a new curve of (central_frame - sum(6 neighbors)/6) and apply same hampel to it already? Looks more statistically rational? Hampel on the Laplacian Residual.
- another alternative to consider - Local Linear Detrending + MAD (fit the line locally, excluding the frame being measured; measure MAD from residual from this fitted line).

---

## 171. A chunk's first frame is never judged by its own search — the merged `vmaf-min` reads low

Per-chunk VMAF statistics skip the session's first reading (the one allowed skip), and a chunk's first frame IS that reading — the search that picks a chunk's quality never sees it. The merged-output session does judge it. Found on test2 (2026-11-24, new chunking against stock chunking).

Where and why:

- Frame 608 (25.333 s) is the first frame of the window 00:00:25.333-00:00:27.000 (40 frames, CRF 19.5). A scene-change frame: content score 1.4 → 21.3, then a decaying blend.
- Its per-chunk stats pass comfortably — vmaf-min 94.99, vmaf-p10 95.47 against the targets 92.7 and 95.3 — but they are computed on frames 609-647 only.
- In the merged output frame 608 itself reads VMAF 85.77, a single-frame dip (96.39 before, 95.93 after). libvmaf's features for it: detail loss 0.94 against 0.99 for its neighbors, VIF 1.0 on all scales.
- It is the merged output's VMAF minimum and the only chunk-first frame of 839 below the vmaf-min target. Everything else is consistent: the psnr/ssim/vif minima equal their winner floors exactly, and the lowest inside-chunk VMAF reading equals the winner floor.
- Stock chunking shows no dip on the same source only because its window there (22.542-36.667) exhausted at the CRF floor, so this frame was encoded at CRF 6.

Merged VMAF on test2, with and without the chunks' first frames (839 of 132,336 frames = 0.63%):

| Merged reading | all frames | without chunk-first frames | stock run |
| --- | --- | --- | --- |
| vmaf-min | 85.77 | 87.72 | 87.72 either way |
| vmaf-p10 | 95.847 | 95.844 | 95.852 |

The chunks' first frames move the merged `vmaf-min` by 1.96 and the merged `vmaf-p10` by 0.003.

vmaf-p10 on short chunks (minimum scene length 15):

- Chunks of 24 frames or fewer are rare: test1 5 of 116 (4.3%), test2 35 of 839 (4.2%); the median chunk is 65 and 89 frames.
- There p10 rests on the 2nd-3rd lowest reading (25-47 frames: 3rd-4th; 48-95: 6th-7th).
- Removing a chunk's worst reading moved its p10 by a point or more in 0 of those 35 chunks (min: 2 of 35); over all lengths 0.3-0.7% for p10 against 2-6% for min.
- But on short chunks p10 sits close to min — the gap's median is 0.28 points (p90 1.06): one reading of protection, not a broad guard.

What binds the searches today:

- test2: vmaf-min is the tightest statistic in 33 of 839 searches — 16 of them exhaust at the CRF floor because they cannot reach it, 17 pass. vmaf-p10 binds 260 searches.
- test1: vmaf-min binds 1 of 116 searches, vmaf-p10 binds 46.

Options (user, 2026-11-24) — needs thinking:

1. Report two merged VMAF minimum readings: over all frames, and without the chunks' first frames — both shown, with a short explanation. Nothing is skipped; the second reading is an additional view.
2. Stop targeting vmaf-min and target vmaf-p10 instead. p10 already binds most searches and is insensitive to the chunks' first frames (0.003). Dropping the vmaf-min target would change only the 33 searches where it binds, the 16 exhausting ones most: today they go to the CRF floor for a target they cannot reach.
3. Stop skipping a chunk's first reading — NOT AN OPTION: it skews quality too much (already tested). Possible only with a way to tune that one frame and not the whole chunk.

Harness note: the merged-vs-winner consistency check exists only as scratch scripts in the research tmp folder (`check_invariant.py`, `merged_vmaf_min.py`, `first_frame_data.py`); the spec's "the e2e harness checks all four" is not implemented in the repo's tests. A VMAF dip counts as explained only once the low frame is located and shown to be a chunk's first frame.

---

## 172. Review video — per-frame measures and chunk breaks drawn over the source (generic, in prod code)

The chunking research has a standalone review tool (`scripts/review_encode.py`): the whole movie re-encoded ultrafast at a fixed CRF with, drawn on every frame, a running timecode and frame number, every listed boundary (colored border + label) and a scrolling strip of per-frame traces. One pass over it was the most productive review instrument of that work — it showed wrong boundaries and missed ones alike. Proposal (user, 2026-11-27): view ANY video like this, as an end user, not only from a dev script — move the drawing into prod code as one generic method.

Inputs:

- Measures to plot: all of equal length, the video's frame count. Each with a range (default: its own min-max) and a color (default: a predefined palette, up to 8 colors).
- Breakpoints: any number of lists of any length (a list of lists), each list its own color.
- Distinct coloring and labels for both — one label set for measures, one for breakpoints.
- Base layer: the source re-encoded ultrafast at a fixed CRF (an argument; default say 25), everything drawn on top.

Use cases:

- The research script: any video, any wanted chunking algorithms — each gives its own breakpoints in its own color. It collects and processes the data, then calls the generic method.
- From a real run — the main CLI `measure` intent, or a sub-item of the Merge phase behind a flag: the merged video's per-frame metrics (vmaf, psnr, ssim, vif) and its bitrate, plus the actual chunk breaks.

What the script does today (all of it carries over):

- Three processes in a pipe: ffmpeg decodes the source into the process, OpenCV draws on each frame, a second ffmpeg encodes the canvas (libx264 ultrafast, CRF 20; the audio is re-encoded to AAC or dropped). The strip is one pre-computed pixel row per trace, cleared and redrawn every frame.
- Cost on the short sample (9,526 frames, 6.6 min, 2 pinned cores, machine under load): 6 min to draw and encode; the ultrafast h265 probe encode of the same source 20 min, its PSNR/SSIM pass 6 min.
- Gotchas met on the way: ffprobe's default output is not in the requested order (ask for JSON); filtergraph options need second-level escaping (a fontfile path's colon; no colons in drawtext text); a window statistic must be shown as an event on its peak frame — continuous values read as misaligned.

Questions to think about:

- Where it lives and how it is reached: module and public function (`api-architecture.md`), the CLI surface (a `measure` flag or a Merge sub-item), config keys (on/off, CRF, which measures, palette).
- How it draws: in-process with OpenCV — today only a transitive dependency (scenedetect) — or through ffmpeg filters. An OpenCV import in prod is a dependency decision (`dependencies.md`).
- The data of a real run: per-frame metric vectors exist in the measurer (subsampled when sampling > 1 — the index mapping lives there); the bitrate of the merged output is its ffprobe packet sizes; which crop or scale the base layer uses.
- Output: where the file goes (next to the merged output), its name, its cleanup level (deliverable or intermediate).
- Spec-sized (public surface, 3+ files): spec first, then branch + PR.

---

## 175. A very fine-detailed measurement graph

Current graph is nice overall, but sometimes I need to see the chunks and measured quality inside them - to better understand how to split.
I've been thinking about it. A table output we have in a script is really awesome. But I also want to see this graphed (as an option-gated thing).

A really long graph, with individual lanes of quality. With chunk positions marked across them.

Probably a horizontal scale of something like min_scene_length to 1 pixel (say, 170k frames ~= 11.3k pixels horizontally).
Vertical scale should be limited, say, 200 pixels per lane (so, 4*200 ~= 800 + padding, axis, title, etc).

Basically, like an ECG - a long line of readings, scrolled horizontally.

Also, this means putting into prod:

- a table (frame number, timestamp, raw inputs (content val and all measured things), calculated ratios, break points (bool yes/no))
- a video graphing (todo 172).

also gated behind flags. Probably available from both merge phase and from explicit `measure` intent.

---

## 176. (HIGH) A dry run deletes `chunking.yaml` when the configured minimum scene length differs

Found 2026-12-02 while preparing the QualitySearch V4 benchmark, on a scratch copy of a finished run directory (the original was untouched).

**Reproduce:** a work directory holding a valid `chunking.yaml` with `min_scene_length` 24 (the runs of 2026-11-18 – 11-24), current config `chunking.min_scene_length: 15` (`pyqenc/default_config.yaml:16`), then any dry run — the CLI default without `--execute` (`pyqenc/cli.py:183`), or an api call with `dry_run=True`. Log: `Chunking minimum scene length changed (24→15 frames) — re-detecting boundaries`; afterwards `chunking.yaml` is gone from disk.

**Cause:** `Phase.run()` executes `_invalidate()` unconditionally (`pyqenc/phase.py:533`) before the dry-run branch (`pyqenc/phase.py:552`), and `ChunkingPhase._invalidate()` unlinks the sidecar on the params-changed path with no dry-run guard (`pyqenc/phases/chunking.py:255`; the identity-mismatch unlink at `:246` is guarded by `--force`). `docs/architecture.md` documents that template order. The api contract promises the opposite: `dry_run: Report only — no files written.` (`pyqenc/api.py:227` and every public wrapper).

**Consequence:** a preview run permanently discards the persisted boundaries; the next real run re-detects chunking and everything downstream invalidates, although the user asked for a report only.

**Exposure elsewhere (not yet surveyed for dry-run safety):** `_invalidate()` hooks that touch disk — extraction (`shutil.rmtree(extracted_dir)`), merge (`rmtree(merged_dir)`, `unlink(merge.yaml)`, `mkdir`), probe (`unlink(probe.yaml)`), audio (`mkdir`). The confirmed case is the chunking one; the others need their guards checked.

**Expected:** a dry run performs no invalidation side effects — it reports what WOULD be invalidated. Design question: make `_invalidate()` side-effect-free under `dry_run=True` (returning the intended effects so the preview still says "chunking: re-detection needed"), or split it into a plan step and an apply step.

---

## 177. Early acceptance stops one granularity step short of the boundary (0.07–0.4 % of the file)

Found 2026-12-02 in the QualitySearch V4 benchmark: x265 ultrafast, CRF 6–30 step 0.5, the 11 standard targets, two sources — test1 complete (108 chunks) and a 135-chunk stratified sample of test2.

**Mechanism:** a point is accepted as soon as every target passes and the least-proficit surplus is within its acceptance delta (`pyqenc/quality.py:348`). The search's predicted point lands inside that band and stops, although the next step toward the worse edge passes too and is smaller.

**Evidence (x265, V4 search; V3 shows the same pattern):** every case is exactly one step below the boundary.

| source | chunk | accepted | boundary | binding target | surplus at accepted | delta | size left on the table |
|---|---|---|---|---|---|---|---|
| test1 | 00꞉00꞉55․305-00꞉00꞉58․517 | 14.0 | 14.5 | ssim-median | 0.058 | 0.07 | 168 KiB, 16.6 % of the chunk |
| test1 | 00꞉05꞉04․429-00꞉05꞉06․139 | 10.0 | 10.5 | vmaf-p10 | 0.036 | 0.15 | 159 KiB, 12.9 % |
| test1 | 00꞉05꞉49․140-00꞉05꞉53․478 | 15.5 | 16.0 | vmaf-p10 | 0.089 | 0.15 | 20 KiB, 6.6 % |
| test2 | 00꞉04꞉11․833-00꞉04꞉29․583 | 10.0 | 10.5 | vif-min | 0.241 | 0.25 | 2304 KiB, 8.1 % |
| test2 | 01꞉19꞉51․542-01꞉20꞉12․208 | 14.0 | 14.5 | vmaf-p10 | 0.117 | 0.15 | 717 KiB, 8.4 % |
| test2 | 01꞉27꞉22․500-01꞉27꞉29․750 | 11.0 | 11.5 | vif-min | 0.083 | 0.25 | 664 KiB, 7.3 % |
| test2 | 00꞉50꞉08․500-00꞉50꞉11․917 | 14.5 | 15.0 | vif-median | 0.208 | 0.25 | 179 KiB, 10.7 % |
| test2 | 00꞉04꞉10․333-00꞉04꞉11․833 | 9.0 | 9.5 | vif-min | 0.141 | 0.25 | 226 KiB, 10.0 % |
| test2 | 01꞉00꞉05․042-01꞉00꞉06․667 | 9.0 | 9.5 | vmaf-p10 | 0.017 | 0.15 | 285 KiB, 5.7 % |
| test2 | 00꞉00꞉36․667-00꞉00꞉42․500 | 16.0 | 16.5 | vmaf-p10 | 0.123 | 0.15 | 133 KiB, 8.0 % |
| test2 | 01꞉17꞉53․417-01꞉17꞉55․042 | 18.0 | 18.5 | vif-min | 0.160 | 0.25 | 28 KiB, 5.7 % |

Relative to the whole video: test1 0.34 MiB of 474 MiB (3 of 101 chunks) = **0.07 %**; test2 sample 4.4 MiB of 1159 MiB (8 of 115) = **0.38 %**. NVENC h265 (120 chunks): the boundary is higher in 26 cases, but adjacent CQ steps give bit-identical files except two chunks (0.64 MiB = 0.14 %), both three steps inside on vmaf-min in the non-linear low-CQ region.

**Assessment against the deltas' intent:** the deltas are sized at about the median per-step change of each metric (`pyqenc/quality_metrics.py:393-448`; vmaf 0.15 "≈ p50 of the per-0.5-step change", "≤ 2×p25 keeps the worst-case accept inside two steps") — one step, not the half step remembered. With these deltas the band spans a full step on these chunks. Halving them would have let the search continue to the boundary in 7 of the 11 cases (surplus at the accepted point above half the delta): one extra attempt on about 6 % of chunks for about 0.3 % of the file.

**Open:** whether to reduce the deltas, and to what — half, or a step-relative measure. The deltas belong to the metrics + scorer, not to the search, so this is deliberately outside the V4 rework; a sweep costs few encodes because the benchmark's measured points are reusable.

---

## 178. AV1 profile for crispness preservation

A research/experiment on a short test for high profile targets reaching with av1 tuned profile. av1 often lacks on crispness side. Need to find a way to better preserve grain / edges.

---

## 179. Steering docs and CONTRIBUTING still name the Python 3.14 line after the 3.15 migration

2026-12-06: `pyproject.toml` requires `>=3.15` and `.python-version` is `3.15` (the 0.41.0 migration), but `.kiro/steering/code-style.md` ("Targeting Python>=3.14 syntax. Interpreter pinned via `.python-version` (3.14.x line, not 3.15)"), `.kiro/steering/dependencies.md` ("Targeting Python>=3.14") and `CONTRIBUTING.md` ("Python 3.14+") still describe the 3.14 line — `code-style.md` states the opposite of the pinned interpreter.

---

## 180. (HIGH) A dry run deletes the winners of strategies that are not selected

2026-12-06: a dry run (`pyqenc video <source> --work-dir <dir> --strategies "h265+ultrafast"`, no `-y`) on a work directory whose `encoded/` held the winners of other strategies logged, for each of them, `encoded/<strategy> is orphaned (strategy is no longer selected) — pruning its winners.`, and the directories were gone afterwards — while the same run ended with `✔ Video processing completed (no new files created)`. Cause: the encoding phase's winner-layer curation (`pyqenc/phases/encoding.py`, the `shutil.rmtree(strategy_dir, ignore_errors=True)` under the "is orphaned" branch) runs on recovery without a dry-run guard. Same family as 176: a preview must change nothing on disk.

---

## 181. A codec's own `default_quality` and `quality_granularity` are never checked — the first recorded attempt can assert

Found 2026-12-06 in the review of the quality-search branch.

**What the config layer has:** range endpoints are validated at the shared site (the subset rule and granularity alignment at every layer that declares a range — codec, profile, CLI override), and `default_quality` is auto-adjusted to the nearest bound whenever a `-q` override or a profile range excludes it (`_effective_codec`, `pyqenc/app_config.py`).

**Gap:** nothing checks the codec's own `default_quality` against its own granularity or its own `quality_range`, nor the sign of its own `quality_granularity`. Without an override or a profile range `_effective_codec` returns the codec untouched, so the auto-adjust never runs.

**Reproduce**, end to end through `load_app_config()` with a user-layer `codecs.h265-10bit` block:

- `default_quality: 18.3` (granularity 0.5), no override — accepted; the encoding phase records the first attempt and `QualitySearch.record()` raises `AssertionError: quality 18.3 is not a grid point of granularity 0.5`.
- `default_quality: 32` in the range 6–30, no override — accepted; `AssertionError: quality 32.0 lies outside the quality range`.
- `default_quality: 18.3` with `-q 18:24` — the narrowing keeps it, the same assertion.
- `quality_granularity: 0` — escapes config loading as a raw `decimal.InvalidOperation`, not a validation error.
- `quality_granularity: -0.5` — accepted; the encoding phase's construction of the search raises `ValueError: granularity must be > 0`.
- Controls: an off-grid range endpoint (`6.3`) is rejected at load, naming the codec and the nearest aligned values; an excluded default is clamped (`18.3` under `-q 20:24`, `32` under a profile range of 20–24).

**Cause:** the first quality is not proposed by the search. The encoding loop supplies `default_quality.quantize(quality_granularity)` (`ChunkEncoder.encode_chunk`, `pyqenc/phases/encoding.py`), and `Decimal.quantize` rounds to the granularity's exponent, not to a multiple of it — `Decimal("18.3").quantize(Decimal("0.5"))` is `18.3`. The quality-search design declares an off-grid record impossible on the premise that the loop quantizes the first quality.

**Consequence:** before the rework an off-grid start was recorded as it was and the search went on (`18.3 → 12.0 → 13.0 → 13.5`); now it is an assertion inside the encoding phase, after extraction, chunking and probe, on a configuration that used to run. The bundled config is unaffected — all seven codecs are aligned and in range.

**Open:** where the check belongs — the config layer (a `CodecConfig` validator beside the endpoint one, so a misconfiguration fails at load and names the field) or the search (see 182); and whether to reject or to snap.

---

## 182. Quality search could take the codec config instead of standalone arguments

Consideration 2026-12-06, from the review of the quality-search branch (see 181).

**Today:** `QualitySearch(quality_better, quality_worse, quality_targets, granularity, quality_max_step=None)`. The encoding loop receives a `Strategy` (`ChunkEncoder.encode_chunk`) and fills four of the five arguments from `strategy.codec`, a `CodecConfig`; the fifth, the targets, is the plan's, passed alongside by the phase. `Strategy` holds `preset`, `profile`, `codec` and `profile_args` — nothing the search reads. `Strategy.FINGERPRINT_EXCLUDED_FIELDS` already names the four codec fields as the quality-proposal domain. One production call site; four in tests (`tests/unit/test_quality.py`, `tests/test_quality_search_properties.py`). Spec: `2026-12-05 quality-search`, Requirement 1.2.

**For:** the four values describe one codec; a single argument cannot mix two codecs' fields; the search can own the start quality too, so the first attempt is proposed by the search like every later one — the seam behind 181.

**Against / to settle:** Requirement 1.2 pins the signature under "the current contract", so this is a spec amendment (requirements, design, tasks). `CodecConfig` is mutable (`Strategy` is frozen and holds it) — the search should keep deriving its grid at construction and not retain the object. `CodecConfig` cannot be built from a grid alone: `name`, `quality_label`, `default_preset` and a matching `presets` are required, so the property tests, which generate grids, need a codec builder. No import cycle: `pyqenc.quality` already imports from `pyqenc.models`, and `models` does not import `quality`.

**Open:** a `Strategy` argument would only be unwrapped to its `codec`. Validation stays in the config layer either way; the search keeps assertions for its own contract.

---

## 184. Quality search vocabulary is not in the glossary — needs a ruling

2026-12-06: the quality-search spec defines *same-side step*, *3-point step*, *opening step* and *decision mode* in its own glossary and uses them in `docs/architecture.md` and in the docstrings of `pyqenc/quality.py`; `docs/glossary.md` gained only *bracket*, *crossing* and *back-step*. The vocabulary gate of `code-style.md` needs an explicit yes for a new term that appears in more than one place.

**Open:** approve the four into the glossary, or reword.

---

## 185. Quality-search branch — review polish

2026-12-06, review of the implementation on the quality-search branch; each item is small.

- `QualitySearch._same_side_step`: `min(leftover, leftover * _HALF)` is always `leftover * _HALF`. The `min` was meaningful only in the reference implementation, where the reach could be a fixed fraction of the whole range.
- `design.md` of the spec drifts from the code: it names `_earliest_crossing` (the earliest crossing is computed inline in `_bracket_step`), does not list `_step_from_passing`, counts four `find_worst_target` calls in the encoding phase (three plus one `failed_targets`), and its Errors table omits the out-of-range `AssertionError` that `record()` raises and the tests cover.
- `tests/test_quality_search_properties.py`: the module docstring still names the archived `crf-search-refactor` spec.
- `tests/unit/test_quality.py`: `test_error_handling_off_grid_quality_asserts` states that the encoding loop quantizes its first quality — the premise 181 shows false.
- The grid helpers of `QualitySearch` (`_index_of`, `_depth_of`, `_quality_at`, `_estimated_quality`, `_best_depth`, `_last_depth`, `_within_max_step`, `_max_step_window`, `_in_three_point_mode`) carry no `Args:` / `Returns:` sections.

---

## 186. No test drives a passing multi-attempt search through `encode_chunk`

2026-12-06: `ChunkEncoder.encode_chunk` is exercised by `tests/unit/test_encoding_phase.py` with a fake measurer — single-point runs (a collapsed range) and one ranged run that exhausts (range 18–19, unreachable targets), which asserts the log line. No test drives a search that passes on a later attempt, so the loop's winner hand-off — the best-changed snapshot that picks `final_attempt` against `best_fail_attempt`, and the `limited by` target — was checked by the live run only. In `tests/integration/test_encoding_quality.py` the one active test of `TestEncodeChunkQualitySearchIntegration` reads the method's source for the text `QualitySearch(` — the form `agent-testing.md` forbids — and the other two are permanently skipped ("ChunkEncoder constructor signature changed (collector arg added); needs update").

**Open:** revive the two skipped tests against the current constructor with a curve that passes on a later attempt, and drop the source-inspection one.

---

## 187. The max-step search path has no real-data benchmark

2026-12-06: the shipped VBR codec is the only one with `quality_max_step` (10.0 at granularity 0.5 — 20 steps). No strategy of the quality-search benchmark configured a max step, so the max-step window of `QualitySearch._propose` was checked by the unit happy path, the Hypothesis property and a differential fuzz against the reference implementation (10,055 generated searches with a max step, no mismatch) — never on measured encodes.

**Open:** one benchmark round on the VBR codec with its max step configured.

---

## 188. The research benchmark harness breaks with the class rename

2026-12-06: `oracle.py` in the research scratch folder (the location is in the untracked `.kiro/steering/environment.md`) imports `QualitySearchV3` from `pyqenc.quality` and swaps the search at `pyqenc.phases.encoding.QualitySearchV3`. After the quality-search rework neither name exists and V3 is no longer importable, so a further benchmark round needs the seam moved to `QualitySearch` and a V3 copy of the harness's own to compare against.

---

## 193. (low) A PCM surround track in Matroska declares no channel layout; a chain that folds it aborts the audio phase

Found 2026-12-07 while checking the 7.1→5.1 fold on generated sources.

Where and why:

- ffprobe omits `channel_layout` for a PCM track in Matroska (`.mkv`, `.mka`). The same samples declare one in every other form tried: FLAC, AAC, AC-3, and PCM in a WAV.
- `AudioStreamInfo.from_ffprobe` (`pyqenc/stream_model.py`) then falls back to the count token `<channels>.0`. It names a layout for one and two channels only; six and eight become `6.0` and `8.0`, which no fold is keyed for.

Consequence, measured:

- A chain with a fold (`to_stereo`, `peaknorm`, `aac`) on a six-channel PCM track: `ValueError: No downmix matrix for 6.0 → 2.0 with matrix='std'` leaves `execute_chain` uncaught and escapes `process_audio` — the audio phase records no outcome. Eight channels, the same with `8.0`. The same samples as FLAC: a two-channel AAC, phase completed.
- The shipped chains have no fold, so the default config does not hit it: `aac` and `aac_night` encode the track as it is, and ffmpeg writes the result as `5.1` / `7.1` — it takes the default layout for the channel count when the source declares none.
- Through `process_audio` on generated two-second sources; not tried through the CLI.

Expected behaviour — layout: the default layout for the channel count, the one ffmpeg already assumes for that track; the folds address the canonical order by index anyway. Failure: a track a chain cannot handle ends in the phase's failure accounting, not in an uncaught exception.

**Open:** approve the default-layout fallback.

---

## 195. (low) `test_measure_api` leaves CLI logging configured for every later test

Found 2026-12-10 while bisecting an order-dependent failure of
`test_merge_mkvmerge.py::TestMeasureOptOut` / `TestUnifiedMergeSummary` (pass
standalone, fail in the full suite).

Where and why:

- `TestMeasureCliFlag::test_no_measure_flag_reaches_the_api` calls the real
  `pyqenc.cli.main()`, whose logging setup raises the `pyqenc` logger tree to
  INFO and is never restored.
- Every later test's `caplog` then receives INFO records from all `pyqenc`
  loggers, not just the logger named in `caplog.at_level` — assertions about
  record presence become order-dependent across the whole suite.

Consequence, measured:

- `pytest tests/unit/test_measure_api.py
  "tests/unit/test_merge_mkvmerge.py::TestMeasureOptOut::test_search_opt_out_renders_no_verdict"`
  fails only in that order; each file alone passes. The `Hard targets:` kv
  lines (logged by `pyqenc.utils.log_format`, below the merge logger) reach
  caplog only after the leak and shift `_summary_block`'s `"targets:"`
  substring anchor.

Expected behaviour: the CLI test restores logging state (or the CLI entry's
setup is inert under pytest); suite behavior is order-independent.

---

## 197. `pyqenc measure` — inputs sharing a stem overwrite each other's outputs — needs thinking

Found 2026-12-11 in the file-name review (§89).

`run_measure` (`phases/measure.py`) derives every output of a video from its bare file stem and never checks the stems for uniqueness. The source and every distorted video take the same forms: the screenshots directory `measure/<stem>/`, the graph `measure/<stem>.png`, the sidecar `measure/<stem>.yaml`, and each screenshot `<timestamp>_<stem>.png`.

- Source and distorted with one stem (`measure test.mkv encoded\test.mkv`): both write their screenshots into one directory under the same file names, so only one set of frames survives.
- Two distorted videos with one stem: one screenshots directory, one graph, one sidecar; the summary table shows two identical row labels.
- The result dataclasses' field comments name `<stem>.screenshots/` directories (`DistortedMeasureResult`, `MeasureResult`); the code writes the bare stem.

Reproduced 2026-12-11, screenshots-only, `--screenshots 3`:

- source and distorted with one stem — the log reports `Screenshots taken: 6 out of 6`, and `measure/<stem>/` holds 3 files;
- a differently named source with two distorted videos of one stem — `9 out of 9` reported, 6 files on disk.

Expected behaviour: the run detects a stem collision before writing anything, and colliding outputs get names that tell the videos apart.

---

## 198. Decouple attempt scoring from the search — needs thinking

Direction (user, 2026-12-11): the score's non-linearity under soft funding was a standing worry, especially with two or more soft targets — decouple attempt scoring from the search.

Findings and fix so far (2026-12-11): the budget was the smallest voucher over all passing targets, so a soft target that barely passed collapsed it and an attempt that was better on every metric was judged a miss — with two or more soft targets only. Confirmed on the measured attempts of the farm: 34 to 109 flips per shipped soft profile, none under the hard-only ones; and with the real search on straight-line curves the result depended on the starting quality. Fixed by taking soft targets out of the budget: `_judge_attempt` (`pyqenc/quality.py`) builds it from passing hard targets only, `min` stays, and the bundled `funding_scale` and `funding_max` were set to 0.7. The farm replay shows no flip left; a regression test and a monotonicity property guard the verdict. The full evidence tables are in this item's history in git.

What the decoupling still has to answer: the search reads only the score's sign and assumes one pass/miss boundary along quality. The rule is monotone now; an encoder's own non-monotonicity (NVENC below CQ 8, seen on one chunk of the farm) is not addressed by it.

See also 199.

Looks like soft-scoring and funding causes significant search overhead, like:

```
2026-12-17 02:46 [INFO] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 attempt #1: ✘ miss with CRF 18.0 (vmaf-min=86.3✘ vmaf-p10=91.1  ssim-min=97.4  ssim-p10=97.5  ssim-median=97.8  psnr-min=45.5  psnr-p10=45.6  psnr-median=46.2  vif-min=88.2  vif-p10=88.7  vif-median=89.9)
2026-12-17 02:49 [INFO] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 attempt #2: ✘ miss with CRF 10.0 (vmaf-min=90.1✘ vmaf-p10=94.9  ssim-min=98.9  ssim-p10=98.9  ssim-median=99.1  psnr-min=49.4  psnr-p10=49.6  psnr-median=50.3  vif-min=94.8  vif-p10=95.0  vif-median=95.6)
2026-12-17 02:53 [INFO] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 attempt #3: ✔ pass with CRF  4.5 (vmaf-min=92.9• vmaf-p10=96.5  ssim-min=99.5  ssim-p10=99.5  ssim-median=99.6  psnr-min=53.7  psnr-p10=53.8  psnr-median=54.5  vif-min=97.8  vif-p10=97.9  vif-median=98.2) NEW BEST
2026-12-17 02:57 [INFO] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 attempt #4: ✔ pass with CRF  5.0 (vmaf-min=92.9• vmaf-p10=96.4  ssim-min=99.5  ssim-p10=99.5  ssim-median=99.6  psnr-min=53.2  psnr-p10=53.3  psnr-median=54.1  vif-min=97.5  vif-p10=97.6  vif-median=98.1) NEW BEST
2026-12-17 03:00 [INFO] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 attempt #5: ✔ pass with CRF  5.5 (vmaf-min=92.9• vmaf-p10=96.3  ssim-min=99.4  ssim-p10=99.5  ssim-median=99.5  psnr-min=52.8  psnr-p10=52.9  psnr-median=53.8  vif-min=97.3  vif-p10=97.4  vif-median=97.8) NEW BEST
2026-12-17 03:04 [INFO] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 attempt #6: ✔ pass with CRF  6.0 (vmaf-min=92.9• vmaf-p10=96.2  ssim-min=99.4  ssim-p10=99.4  ssim-median=99.5  psnr-min=52.3  psnr-p10=52.5  psnr-median=53.3  vif-min=97.0  vif-p10=97.2  vif-median=97.6) NEW BEST
2026-12-17 03:07 [INFO] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 attempt #7: ✔ pass with CRF  6.5 (vmaf-min=92.9• vmaf-p10=96.1  ssim-min=99.3  ssim-p10=99.4  ssim-median=99.5  psnr-min=52.0  psnr-p10=52.1  psnr-median=53.0  vif-min=96.8  vif-p10=96.9  vif-median=97.4) NEW BEST
2026-12-17 03:11 [INFO] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 attempt #8: ✔ pass with CRF  7.0 (vmaf-min=93.0• vmaf-p10=95.9  ssim-min=99.3  ssim-p10=99.3  ssim-median=99.4  psnr-min=51.5  psnr-p10=51.7  psnr-median=52.5  vif-min=96.5  vif-p10=96.7  vif-median=97.2) NEW BEST
2026-12-17 03:14 [INFO] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 attempt #9: ≈ funded with CRF  7.5 (vmaf-min=91.9✘ vmaf-p10=95.8  ssim-min=99.2  ssim-p10=99.3  ssim-median=99.4  psnr-min=51.2  psnr-p10=51.4  psnr-median=52.2  vif-min=96.3  vif-p10=96.4  vif-median=96.9) NEW BEST
2026-12-17 03:14 [WARNING] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 reached 10 attempts without meeting targets — continuing search
2026-12-17 03:18 [INFO] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 attempt #10: ≈ funded with CRF  8.0 (vmaf-min=91.9✘ vmaf-p10=95.6  ssim-min=99.2  ssim-p10=99.2  ssim-median=99.3  psnr-min=50.8  psnr-p10=51.0  psnr-median=51.7  vif-min=96.0  vif-p10=96.2  vif-median=96.7) NEW BEST
2026-12-17 03:21 [INFO] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 attempt #11: ✘ miss with CRF  8.5 (vmaf-min=90.7✘ vmaf-p10=95.4  ssim-min=99.1  ssim-p10=99.1  ssim-median=99.3  psnr-min=50.5  psnr-p10=50.7  psnr-median=51.4  vif-min=95.7  vif-p10=95.9  vif-median=96.4)
2026-12-17 03:21 [INFO] 🐯 ｟h265+slow ｠ 00꞉00꞉12․221-00꞉00꞉22․272 funded ≈ with CRF  8.0 after 11 attempts — limited by vmaf-min
```

Either decouple, or adjust soft scoring for proper search, like adding possible funding on top of actual soft scores.


---

## 199. A target set with no hard target cannot fund — `~` has no effect there — needs thinking

Found 2026-12-11 with the hard-targets-only budget (198): the budget is built from passing hard targets, so a target set made of soft targets alone has an empty budget, every soft miss is unfunded, and every soft target behaves as a hard one — `pyqenc auto movie.mkv --targets "vmaf-min:~95"` runs as if the `~` were not there. The shipped profiles all carry nine hard targets, so only a custom set of soft targets alone is affected. Stated in `docs/quality-targeting.md` (Soft targets and funding) and in the CLI reference.

Expected behaviour: a set of soft targets alone still funds. Its budget then needs a source that cannot bring back the instability of 198; the user (2026-12-12) does not want the limitation and does not know yet how to lift it without side effects on the scoring.

See also 198.

---

## 201. Selector formatting

Selectors are currently printed as dumb text:

```log
2026-12-13 21:01 [INFO] Selector:
2026-12-13 21:01 [INFO]   for=lang=ru  exclude=comment|коммент  prefer: dub|дубляж
2026-12-13 21:01 [INFO]   for=lang=en  exclude=comment  prefer: ch=7.1, ch=5.1
2026-12-13 21:01 [INFO]   for=lang=fr  exclude=comment  prefer: ch=7.1, ch=5.1
2026-12-13 21:01 [INFO]   for=lang=j[pa]  exclude=comment  prefer: ch=7.1, ch=5.1
```

Instead should be formatted as a simple table with columns found, like "for", "exclude", "prefer" here. Maybe "prefer" being multiline.

---

## 202. Plot rework

Current plot looks dated & has accumulated garbage:

- Boxes - were needed before standalone per-metric subplots. But they still carry stddev. move stddev to per-metric subplots? I want to remove data duplication. But maybe better highlight min med and max on subplots.
- Boxes - the box with frames number should be kept in some lighter form. There's also a bug with total frames there, that creeped in in some of updates. The field is for total frames in the measured video (chunk, merged or whatever), not some strange accumulation. And measured is to show number of actually measured frames. The discrepancy for sample rate.
- White padding eats up too much free space. Need to reduce them.
- metrics ordering (at least for subplots) - should be vmaf, vif, ssim, psnr
- subplots - values text creeps over the plot. Either need a bit of padding, or increase plot max value (but without next tick; i.e. if tick is every 10 and our metric-max is 100, then we could probably use 109 there).
- plots are meant to be read precisely. Currently there are no ticks on axis. And the grid is barely visible. We need styling redo to be more readable (precisely readable), but not too heavy
- Double vertical axis. The left one is generally accepted as the primary, so it must hold main meaning. The right one - less meaning. So we should change the left one to be with no unit (vmaf, vif, ssim) and the right one to be dB (PSNR). This will also be in line with subplots.
- Horizontal axis values printed - there are too many with DejaVu Sans font. Probably need 15 max, or even 12-13 max. Values should also become a bit lighter, if possible (color or font weight/size).

In general, I want to redo & restyle the plot, it needs more love. Quality plot (CRF) should follow in principle. With one of targets being to better utilize free space for data, remove duplication, make it more appealing to human.

But I want to retain a key quality - comparability. Between different sources, between chunks, etc. Meaning the new layout, mins, maxs etc should be stable, when comparing plots produced with this new layout across things (not with the current layout).

---

## 203. (FAST) Extraction phase has no "starting..." messages for items and no progress bar.

Yet again.

---

## 204. mkvmerge failure reason is lost — newer mkvmerge reports on stdout, the merge logs stderr only

Both failure paths in `merge.py` (`_concat_and_promote`: mkvmerge and mkvpropedit) log the tail of the tool's **stderr**. Older mkvmerge wrote everything there, progress included. The installed mkvmerge v104 writes its report to **stdout** — a missing input gives exit 2, stdout `Error: The file '<name>.mkv' could not be opened for reading: open file error.`, stderr empty. mkvpropedit behaves the same. So a failed merge logs `mkvmerge failed for strategy … (exit 2)` and nothing else, exactly when the reason matters (seen 2026-12-19: a fixed-quality run whose merge died in 0.4 s, no explanation in the log).

- On failure log the tail of **both** streams (stdout is where the report is now; stderr stays for builds that still use it) — mkvmerge and mkvpropedit.

---

## 205. Scan the attempts of a chunk when its pair is picked up — the search should start from what is already measured

Recovery is winners-only: `_recover_pairs` lists `encoded/<strategy>/` once and never scans the attempts workspace (`encoding/`). A pair re-runs its search from the codec's default quality, and an earlier attempt is picked up only when the walk happens to propose its exact address. After a change of targets or of the funding knobs every recorded attempt of the chunk is still a valid measurement, but the walk rediscovers them one proposal at a time.

Reconsider: when a pair is picked up, read its recorded attempts first, judge them against the current targets, and let the search start from that (seed its bracket with the best passing and the nearest failing one). Should converge faster on every replay that follows a targets change.

To weigh:
- cost of the listing on a large workspace (per chunk instead of one per strategy);
- attempts of another sampling or probe fingerprint — filter as the exact-address check does now;
- the start point comes from the chunk's own records (the same on every replay), not from a running sequence.

---

## Last known = 205

Keep this updated, so we can keep continuous numbering even on last todo item deletion.
Keep this the last entry for easy human updates.

---
