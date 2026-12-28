# perf.aihc.app design

This document records the target design for the next iteration of the
benchmark suite. It supersedes the publication and hosting sections of
[architecture.md](architecture.md); the measurement invariants there still
apply unless stated otherwise.

## Decisions

- perf.aihc.app is one read-only Cloudflare Worker with static assets, a D1
  index, and the existing R2 bucket for raw envelopes. Uploads go through
  `wrangler`, authorized by the uploader's own Cloudflare login. GitHub Pages
  and the results-update PR loop are removed.
- The CLI has three modes over one engine: `compare` (ad-hoc, local only),
  `run` (one commit), and `run --all` (overnight). Ad-hoc results are never
  uploaded.
- Four optimization profiles: `O0`, `O1`, `O2` and `Os`. All are measured for
  every commit; GHC's `Os` builds with `-O1` since GHC has no size level.
- Metrics per invocation: wall time, CPU time (user + system), peak RSS, peak
  heap, bytes allocated, GC count. Per compile: compile wall time and artifact
  size. Peak heap and allocation counters come from a runtime stats hook that
  AIHC will gain; older commits report them as unavailable.
- Time series are keyed by a machine ID derived from the CPU model and a
  hashed hardware identifier, not by an environment fingerprint.

## Repository layout

```text
benchmarks/        Haskell benchmark programs (unchanged)
benchmark.json     suite definition (unchanged role)
aihc_bench/        Python CLI (unchanged package name)
web/               Cloudflare Worker: wrangler.jsonc, src/, public/, migrations/
schema/            JSON Schema for the envelope, shared by CLI tests and Worker
docs/
```

The Worker deploys from GitHub Actions on push to `main` with `wrangler deploy`.
The only CI secret is a Cloudflare API token scoped to Workers and D1.

## Machine identity

`environment_record` currently hashes hostname, OS release, OS version and OS
build into the environment ID. Every OS update therefore starts a new series.

Replace it with two fields:

- `machine_id`: derived automatically, stable across OS updates, and the
  series key. It is a readable slug plus a short hardware hash, for example
  `apple-m4-max-3f9a1c` or `amd-ryzen-9-7950x-b81e07`.
- `environment`: the fingerprint, recorded per run and stored alongside
  results. Add `cpu_brand`, `cpu_cores`, and `memory_bytes`. Its hash is
  `environment_id`. The site draws a marker where a machine's
  `environment_id` changes.

### Deriving the machine ID

1. Read the CPU brand string: `sysctl -n machdep.cpu.brand_string` on Darwin,
   `model name` from `/proc/cpuinfo` on Linux.
2. Lowercase it, drop the tokens `processor`, `cpu`, `(r)`, `(tm)`, `core`,
   `with`, `radeon`, `graphics`, and any token matching `\d+-core`, then keep
   the first three remaining tokens joined with `-`.
3. Read a hardware identifier: `IOPlatformUUID` from
   `ioreg -d2 -c IOPlatformExpertDevice` on Darwin; `/etc/machine-id` on Linux,
   preferring `/sys/class/dmi/id/product_uuid` when it is readable.
4. Append the first six hex characters of the SHA-256 of that identifier. The
   raw identifier is never stored or uploaded.
5. Write the result to `.state/machine.json` on first use. Later runs read the
   file and never re-derive, so a change to the slug rules cannot fork a
   series. `doctor` prints the ID and its derivation.

When no hardware identifier is readable, the suffix falls back to a hash of
the hostname, `doctor` warns, and `--machine <id>` can override the ID.
Two machines of the same model differ in the suffix only. A Linux reinstall
changes `/etc/machine-id` and therefore starts a new series, which matches the
fact that it is a new environment.

## Data model

### Envelope

The versioned envelope is kept. Changes for `schema_version: 2`:

- Add `machine_id` at the top level. The environment `id` now hashes only
  descriptive fields, not the hostname.
- Add `cpu_time_ns` to every sample (from `ru_utime + ru_stime`).
- Add optional `runtime_stats` to every sample: `peak_heap_bytes`,
  `allocated_bytes`, `gc_count`, `gc_time_ns`. Absent when the runtime did not
  report them.
- Add `compile.wall_time_ns` and `compile.artifact_bytes`.
- Add `metrics[]` entries for `cpu_time`, `peak_heap`, `allocated_bytes`,
  `gc_count`, `compile_time`, `artifact_size`. The estimate for each is the
  median of the stable buckets, except `allocated_bytes` and `gc_count`, which
  are deterministic and assert that all samples agree.
- Change the `wall_time` estimate from the pooled mean of the last two buckets
  to their median. Medians are robust to the occasional stalled invocation and
  make step changes crisper in the timeline.

### D1 schema

```sql
CREATE TABLE machines (
  machine_id   TEXT PRIMARY KEY,
  token_hash   TEXT NOT NULL,    -- legacy, always empty
  display_name TEXT,             -- legacy, always null
  created_at   TEXT NOT NULL,
  last_seen_at TEXT
);

CREATE TABLE environments (
  environment_id TEXT PRIMARY KEY,
  machine_id     TEXT NOT NULL REFERENCES machines(machine_id),
  first_seen_at  TEXT NOT NULL,
  record         TEXT NOT NULL   -- JSON fingerprint
);

CREATE TABLE commits (
  sha          TEXT PRIMARY KEY,
  ordinal      INTEGER NOT NULL,
  committed_at TEXT NOT NULL,
  subject      TEXT NOT NULL,
  tree_key     TEXT NOT NULL     -- hash of compiler-relevant paths, see Planner
);
CREATE UNIQUE INDEX commits_ordinal ON commits(ordinal);

CREATE TABLE runs (
  run_id         TEXT PRIMARY KEY,
  machine_id     TEXT NOT NULL,
  environment_id TEXT NOT NULL,
  experiment_id  TEXT NOT NULL,
  commit_sha     TEXT NOT NULL,
  compiler_status TEXT NOT NULL, -- built | unavailable
  created_at     TEXT NOT NULL,
  envelope_key   TEXT NOT NULL   -- R2 object key
);

CREATE TABLE suites (
  suite_key   TEXT PRIMARY KEY,   -- <suite id>-<hash of the experiment set>
  suite_id    TEXT NOT NULL,
  experiments TEXT NOT NULL,      -- JSON: benchmark id -> experiment id
  uploaded_at TEXT NOT NULL       -- newest is the active suite
);

CREATE TABLE measurements (
  run_id        TEXT NOT NULL REFERENCES runs(run_id),
  machine_id    TEXT NOT NULL,
  experiment_id TEXT NOT NULL,
  commit_ordinal INTEGER NOT NULL,
  benchmark     TEXT NOT NULL,
  configuration TEXT NOT NULL,
  metric        TEXT NOT NULL,
  status        TEXT NOT NULL,   -- ok | nondeterministic | unavailable | failed
  estimate      REAL,
  sample_count  INTEGER,
  PRIMARY KEY (machine_id, experiment_id, commit_ordinal,
               benchmark, configuration, metric)
);
CREATE INDEX measurements_series
  ON measurements(machine_id, experiment_id, benchmark, configuration, metric, commit_ordinal);
```

Raw samples stay in the R2 envelope; the index holds only estimates. The
local SQLite database adopts the same `runs` and `measurements` tables plus an
`uploaded_at` column on `runs`, so upload is "push runs where `uploaded_at` is
null" and is idempotent on `run_id`.

`experiment_id` is per benchmark (see architecture.md), so one commit has one
run per benchmark on each machine. The `suites` table maps a suite to its
experiments; the uploader records its suite after every upload and the site
shows the one uploaded most recently.

Ad-hoc `compare` results are stored in a separate local table
(`adhoc_runs`) that the uploader never reads.

## Runtime stats hook

AIHC gains an environment variable read by both the native and Wasm runtimes:

```text
AIHC_RTS_STATS=<path>
```

On normal exit the runtime writes one JSON object to `<path>`:

```json
{
  "schema": 1,
  "peak_heap_bytes": 0,
  "allocated_bytes": 0,
  "gc_count": 0,
  "gc_time_ns": 0,
  "gc_max_pause_ns": 0
}
```

`peak_heap_bytes` is the maximum live heap after any collection plus the
allocation high-water mark between collections, so it is comparable to GHC's
`max_live_bytes`. `gc_max_pause_ns` is the longest single collection in
wall-clock time, comparable to GHC's `gen_<n>_max_pause_seconds`; it is
optional, so a runtime that writes the other four fields is still read and
only `gc_max_pause` is unavailable. A newer `schema` only adds fields, and the
runner reads every schema from 1 up. Under Wasm the file is written through WASI, so the benchmark
runner passes `--dir` for the stats directory.

GHC baselines use `+RTS -t<path> --machine-readable -RTS`, which requires
`-rtsopts` at compile time. The runner maps `max_live_bytes`, `allocated_bytes`,
`num_GCs`, `GC_cpu_seconds` and the largest `gen_<n>_max_pause_seconds` onto
the same fields.

The runner needs no probe for the hook: the statistics file is removed before
each invocation, so a runtime that writes nothing yields `peak_heap`,
`allocated_bytes`, `gc_count`, `gc_time` and `gc_max_pause` with status
`unavailable`.

The AIHC command line is not probed either. Only its current shape is
supported -- `build`, `install` and `prepare-runtime` as `aihc_since` pins them
-- so the runner only checks that the commit's compiler builds at all. A
commit whose compiler does not build is `build_failed`; moving `aihc_since`
back would produce a run of them rather than a silently different measurement.

## Configurations

`optimization` is a configuration dimension. `benchmark.json` has `O0`, `O1`
and `Os` variants of every `O2` configuration. GHC passes the matching flag,
with `Os` mapped to `-O1`. AIHC passes the matching flag to `aihc build`,
where `-O2` and `-Os` also compile the whole program at once.

Artifacts are stripped before `artifact_size` is recorded (`llvm-strip`, or
`wasm-tools strip --all` for Wasm including AIHC's component output), outside
the timed compile.

One GHC release is measured, and every GHC configuration is a baseline. The
GHC 9.14.1 native, LLVM and Wasm configurations carry `baseline: true`, and
the overview and the timeline's ratio view divide each AIHC configuration by
the baseline with the same backend and profile, so the GHC side is exactly
the twelve cells the twelve AIHC cells are divided by. The Wasm baseline is
the `ghc-wasm-meta` cross-compiler (`wasm32-wasi`, native bignum); AIHC
targets `wasm32-wasip3`, so the ratio includes the two WASI host interfaces'
startup costs, though not Wasmtime's code generation: both artifacts are
precompiled with `wasmtime compile` before the measured runs.

A second GHC release is not measured. Comparing two GHC releases against each
other is not what this suite is for, and every configuration is paid for on
every commit.

## CLI

```text
aihc-bench doctor    [--machine <id>]          print or override machine ID
aihc-bench plan      [--fetch]                 show coverage and next commit
aihc-bench run       [--all] [--until HH:MM] [--upload] [--jobs N]
aihc-bench compare   <A> <B> [--worktree PATH] [--bench ID...] [--profile O0|O1|O2|Os]
                     [--config ID...] [--rounds N] [--markdown]
aihc-bench score     <A> <B> --level O0|O1|O2|Os... [--worktree PATH] [--bench ID... | --quick]
                     [--backend native|llvm|wasm] [--rounds N] [--compile-rounds N] [--jobs N]
                     [--compiler PATH] [--fresh-baseline]
                     [--minimum-effect PERCENT] [--markdown] [--json]
aihc-bench upload    [--dry-run]
upload results through wrangler
```

### run

`run --all` keeps its current loop. Additions:

- `--until HH:MM` stops before starting a commit that would not finish by the
  deadline, using the median duration of the last five commits.
- `--upload` calls the uploader after each commit rather than at the end.
- Between commits the loop refetches `origin/main`, and refuses to start when
  the one-minute load average exceeds `cpu_cores / 2` or macOS reports thermal
  pressure above nominal. It waits and retries rather than exiting.

### compare

`compare` reuses the compile and measure pipeline with a different schedule:

1. Build both compilers in parallel; `--worktree` builds the dirty working copy
   as side B and labels it `worktree`.
2. Compile every selected benchmark with both.
3. Run in interleaved rounds A, B, A, B for `--rounds` (default 10) rounds per
   benchmark. Interleaving cancels slow drift from thermal state.
4. Report the median for each metric on each side, the ratio B/A, and a 95%
   bootstrap interval on the ratio. Mark a difference as significant only when
   the interval excludes 1.0.

Output is a table; `--markdown` emits the same table for pull request
comments. Results are stored in `adhoc_runs` and are never uploaded.

## Planner

The planner measures the history endpoints first, then bisects the ranges
with the largest observed performance changes.

The history is the first-parent log of `aihc_ref`, restricted to commits
committed at or after `aihc_since` in `benchmark.json` (an ISO 8601
timestamp; a bare date means midnight UTC), currently October 1, 2026. Commits
before the cutoff are dropped from the local state together with their
attempts. Ordinals are positions in the full first-parent history, so moving
the cutoff never renumbers the commits that remain or the results already
published under them.
The site applies the same cutoff through the `AIHC_SINCE` variable in
`web/wrangler.jsonc`: the commit index, the overview totals and the coverage
strip all start at the first commit at or after it, so commits uploaded before
the cutoff was introduced stay in D1 without being shown.

### Stage 0: tree keys

Each commit gets a `tree_key`: a hash of the Git object IDs of the
compiler-relevant paths, read for the whole history with one
`git cat-file --batch-check` call. The paths are `aihc_tree_paths` in
`benchmark.json`, by default `bin/aihc`, `components`, `core-libs`,
`tooling`, `cabal.project`, `flake.nix`, `flake.lock` and `scripts/nix`, and
they are part of the experiment ID. A commit whose `tree_key` equals a
measured commit's inherits that commit's results for every configuration,
recorded with status `inherited`, the source's `run_id` and an
`inherited_from` field; the nearest source by ordinal wins. Inherited results
count as measured for coverage and are never selected for measurement, and
`forget` drops them together with their source. Docs, CI and test-only
commits therefore cost nothing.

### Stage 1: HEAD

An unmeasured `HEAD` is always selected first.

### Stage 2: first commit

The first commit in the eligible history is selected next if it lacks a
terminal result. This establishes the other endpoint even when the history
already contains measurements of intermediate commits.

### Stage 3: largest endpoint difference

Consider every maximal run of unmeasured commits between measured commits
(a gap). For each gap compute

```text
signal = max over (benchmark, configuration, metric in {wall_time, allocated_bytes})
         of |log(estimate_right / estimate_left)|
```

Select the midpoint of the gap with the largest signal. Neither width nor
age can outweigh a larger signal. Equal signals break ties by gap width,
then toward the newer midpoint. This repeatedly narrows ranges with large
changes until the commits responsible have been measured. Improvements and
regressions have equal priority. `allocated_bytes` is included because it is
noise-free and bisects reliably even on a loaded machine.

Gaps with unavailable endpoints or no shared positive metric estimates carry
`signal = 0`. If all signals are zero, bisection of the widest gap supplies
coverage and can discover changes that cancel out between existing endpoints.
Terminal failures and inherited results count as measured and are not retried
by the planner.

`plan` prints the selection stage and the top five gaps with their widths and
signals so the choice is auditable.

## Worker API

All responses are JSON with `Cache-Control: public, max-age=300` except upload.

```text
GET  /api/overview
  For each machine: latest measured HEAD, AIHC/GHC ratio per benchmark,
  backend, profile and headline metric (wall time, compile time, artifact
  size), coverage fraction, last upload time.

GET  /api/series?machine=&benchmark=&metric=&profile=
  Arrays of {ordinal, sha, estimate, status} per configuration, plus
  environment change ordinals.

GET  /api/commit/<sha>
  Every measurement for the commit across machines, with delta to the
  first parent and links to the R2 envelopes.

GET  /api/coverage?machine=
  Bitmap of measured, inherited, unavailable and unmeasured ordinals.

GET  /api/commits
  Ordinal, sha, subject and date, for the commit picker.
```

`commits` is refreshed by the uploader, which sends the first-parent list it
already has whenever it uploads. The Worker never runs Git.

## Site

Four pages, vanilla JavaScript, uPlot for charts. Comparing two arbitrary
commits is a CLI-only feature; the site links commits to their parents instead.

- **Overview** (`/`): the `/api/overview` scorecard. A backend switcher
  (native, LLVM, Wasm) and one card per machine with four headline ratios as
  geometric means over the suite: artifact size at `-Os`, compile time at
  `-O0`, runtime at `-O1` and runtime at `-O2`. Profiles AIHC does not
  measure yet show a dash. The per-benchmark table sits behind a disclosure.
- **Timeline** (`/timeline`): x-axis is commit ordinal, one line per
  configuration, machine and profile toggles, log scale toggle, ratio to the
  canary GHC configuration as the default view with absolute values as an
  option. Environment changes are vertical markers. Any step larger than 5%
  between adjacent measured commits gets a marker linking to the commit page.
- **Commit** (`/commit/<sha>`): the `/api/commit` table with deltas to the
  parent, colored by significance, and links to GitHub and to the raw
  envelopes.
- **Coverage** (`/coverage`): one row per machine, one cell per commit,
  colored by status. It doubles as the planner's progress display.

Every filter state is reflected in the URL so views can be linked.

## Rollout

1. **Metrics and identity.** Add `machine_id`, CPU time, compile metrics,
   `schema_version: 2`, the GHC RTS stats mapping and the `O0` configurations
   (done in this repository). Land the AIHC runtime hook
   and `-O0` flag in the AIHC repository (tracked separately). This starts
   new experiment IDs, so it should land before any long overnight run.
2. **Planner.** Tree keys, inherited results, endpoint priorities and signal-ranked gaps (done).
3. **Worker.** D1 migrations, upload endpoint, read endpoints, `wrangler deploy`
   workflow, `perf.aihc.app` custom domain, local uploader with `uploaded_at`
   (done; `web/`).
4. **Site.** Overview, timeline, commit and coverage pages served from
   `web/public` (done).
5. **Removal.** `pages.yml`, `results-update.yml`, `scripts/build-site.py`,
   the catalog builder and the README summary generator are deleted (done).
6. **compare.** Interleaved A/B measurement with bootstrap intervals, stored
   in `adhoc_runs` and never uploaded (done).
