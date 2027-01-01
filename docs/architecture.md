# Architecture

## Invariants

- The history is the first-parent chain of `origin/main`, including the root.
- Every commit receives one terminal record per experiment and host platform.
  Experiments are per benchmark, so adding a benchmark leaves every other
  benchmark's history valid.
- Results are keyed by a machine ID derived from the CPU model and a
  hashed hardware identifier; the environment fingerprint is recorded
  alongside.
- Unavailable compilers are data, not missing data.
- A terminal result is never retried unless its active record is manually forgotten.
- Compilation is parallel, followed by a full barrier, followed by sequential execution.
- Process startup is part of wall time and peak RSS; Wasmtime's compilation of
  a module is not, as Wasm artifacts are precompiled before measuring.
- Raw result objects are immutable once uploaded.

## Machine identity

`.state/machine.json` freezes the machine ID on first use. It is a slug of the
CPU brand string plus six hex characters of the SHA-256 of a hardware
identifier (the IOPlatformUUID on Darwin; the DMI product UUID or
`/etc/machine-id` on Linux), for example `apple-m4-max-3f9a1c`. The raw
identifier is never stored. `doctor` prints the ID and its derivation, warns
when only the hostname was available, and `doctor --machine <id>` overrides
and refreezes it. The environment record still carries the OS release, build,
CPU brand, core count and memory; its `id` hashes those descriptive fields but
not the hostname.

## Local state

SQLite stores discovered commits and the active terminal result for each
`(experiment, platform, commit)` key. Each benchmark has its own experiment
ID, `<benchmark id>-<12 hex>`, hashing every semantic input that applies to
it: the benchmark definition and package contents, the configurations,
measurement settings, tree paths, the pinned toolchain and the runner
version. Local paths and publishing locations do not affect it. Changing a
configuration or the toolchain therefore starts every benchmark over, while
adding or editing one benchmark only affects that benchmark. The suite key,
`<suite id>-<12 hex>`, hashes the sorted set of experiment IDs and names the
suite as a whole.

The planner treats a commit as measured only when every benchmark's
experiment has a terminal result for it, so a newly added benchmark makes
the history eligible again and fills in HEAD first, then the first eligible
commit, then gaps ranked by endpoint difference. Each visit builds the compiler once and measures only
the benchmarks that still lack a result for that commit, writing one
envelope per benchmark.

The planner benchmarks an unmeasured `HEAD` first, then the first eligible
commit, then bisects gaps between measured commits. Gaps are ranked by the
largest absolute log ratio of shared wall time or allocated bytes estimates
between measured endpoints. Gap width, then the newer midpoint, break ties;
quiet ranges cannot outweigh a larger performance change. Missing or
unavailable endpoint measurements carry zero signal, so without a known
change the planner bisects the widest gap to discover one. Commits whose compiler-relevant tree matches a measured
commit inherit its result instead of being measured; see
[design.md](design.md) for the tree-key definition.

Every configuration carries an `optimization` profile: `O0`, `O1`, `O2` or
`Os`. GHC receives the matching flag, except that `Os` builds with `-O1`
because GHC has no size level. AIHC receives the matching flag too; at `-O2`
and `-Os` `aihc build` also compiles the whole program at once. A benchmark
with `profile_argument` is run with that profile name as its last argument,
and does a different amount of work in each profile.

The GHC level is carried by a `package *` stanza in the generated project
file rather than by cabal's command-line `-O` and `--ghc-options`, which
configure local packages only: dependencies were handed
`--enable-optimization` (`-O1`), so a benchmark whose work lives in a Hackage
dependency (`snappy-hs`, `aihc-cpp`) measured that dependency at `-O1` in
every profile. The stanza is part of a dependency's unit id, so each profile
builds its own store entry.

AIHC gives the level of `-O` to the dependencies, except at `-O0`: there, its
default for them is `-O1` (ai-haskell-compiler/aihc#5230). The `O0` profile
therefore passes `--dependency-optimization=0` to each command that installs
into the store or compiles a benchmark (`dependency_level_options`). The level
is a part of the key of a store entry, so a command without the option would
fill the store with packages that no benchmark uses. Compilers from before
ai-haskell-compiler/aihc#5212 refuse the option and have no second level, so
the runner looks for the option in the output of `aihc build --help`. The
option is not in the compile commands of `benchmark.json`, because the
experiment ids hash them, and the option does not change what a program is
compiled from: every commit has its dependencies at `-O0`.

The generated project also sets `jobs` to the share of the cores that the
runner gives the compile (`{threads}` in the compile template). It does not
use cabal's `semaphore: True`, which lets GHC compile the modules of a package
in parallel: cabal names that semaphore `cabal_semaphore_<one character>`, and
builds that run at the same time fail when they pick the same name.

The boot libraries GHC ships -- `text`, `bytestring`, `containers` and the
rest -- are compiled once, when the GHC release is built, at that release's
optimization level. Left alone they would give the `O0` profile an optimized
`text` where AIHC compiled its own equivalents at `-O0`
(`_prepare_aihc_store`). `compile_with_cabal.py` therefore constrains each of
them to `source` at the version the compiler ships, so cabal rebuilds them
under the stanza. `base`, `ghc-prim`, `ghc-internal`, `ghc-bignum`,
`integer-gmp`, `rts`, `system-cxx-std-lib` and `template-haskell` are wired
into the compiler and cannot be rebuilt against it, and neither can anything
they depend on (`template-haskell` reaches `ghc-boot-th`, `pretty` and
`deepseq`), since a package cannot have an installed and a source instance in
the same plan. A benchmark that only uses `base` is therefore unchanged.

### Core libraries

Most of that rebuild happens before the benchmarks compile. `core_libraries` in
`benchmark.json` names a package, `core/`, whose only job is to depend on the
libraries nearly every benchmark shares: `array`, `binary`, `bytestring`,
`containers`, `deepseq`, `exceptions`, `filepath`, `mtl`, `os-string`,
`parsec`, `stm`, `text` and `transformers` (the boot libraries the benchmarks
use) plus `primitive`, `vector` and `vector-stream`. Building it installs them
into each compiler's store, and a benchmark's compile then finds them there.
The other dependencies go into the same store, so benchmarks that have one in
common share it too, but only when the first compile is done with it before
the next one starts to need it. The core libraries are built first because
every compile needs them at once.

- AIHC: `_install_aihc_core` builds the core package into each commit's
  store, once per target, collector and level, after `core-libs`.
  Every cell of the commit compiles into that store.
- GHC: `prepare_ghc_core_stores` builds the core package with each
  configuration's own compile command into a store under
  `.cache/ghc-core-stores`. GHC does not change with the commit, so the
  store is kept until the command, the toolchains, the core package or
  `compile_with_cabal.py` change, and it is built only when a GHC cell
  actually has to compile (most commits reuse every baseline).
  `with_ghc_core_stores` points each GHC cell at its configuration's store.
  An archive keeps the store as it was built, and each commit starts from it:
  cabal registers a package after it moves it into the store, so a compile
  killed in between leaves a store in which that package never works again.

A store entry is reused only when a benchmark's plan asks for exactly that
unit, so the pins have to agree. `core/aihc.lock` carries the version,
revision and flags of each core library and of what they depend on. Every
benchmark's `aihc.lock` matches it (`tests/test_core_libraries.py`), so
changing a core version means changing the benchmarks' locks with it. On the
GHC side `--core-freeze` pins the core libraries in the generated project and
takes the later of the two index states. It doesn't pin the ones GHC cannot
rebuild: 9.14.1's `template-haskell` reaches `deepseq`, so `deepseq` stays as
GHC shipped it, as it does for every benchmark. A mismatch does not break a
benchmark. It just builds that library again, which is why the tests guard it.

If a core build fails for one target or configuration, the runner warns and
carries on. That configuration's cells then build the core libraries
themselves, slower but still measured.

### Parallel compiles

`compile_cells` compiles `--jobs` cells at the same time, by default half of
the cores with 6 GiB of memory for each (`default_jobs`). The compilers divide
the cores: `{threads}` in a compile template is the cores divided by the
jobs. The cells of one benchmark differ in target or level, which are part of
a store entry's identity, so neighbours in the list rarely build the same
entry at the same time. When they do, both compilers put a finished package
into the store with a rename, and the second one uses the entry of the first.

Until ai-haskell-compiler/aihc#4706, two AIHC processes that needed the same
Hackage release both unpacked it into `~/.cache/aihc/hackage` and deleted each
other's files. For a commit without that fix each concurrent compile gets a
release cache of its own under `.cache/aihc-release-caches`
(`release_cache_directory`), with a link to the machine's one Hackage index.

A `MachineFault` or an interrupt stops the compiles that still run before the
runner goes on.

`measurement.compile_timeout_seconds` is 1800: a compile that takes half an
hour is recorded as `compile_timed_out`, a failure, not a result. A run uploads
nothing until every cell of the commit is done, so a few slow compiles hold a
whole commit back. The limit is for a compile that has only its share of the
machine; it was 600 when compiles ran one at a time. Preparing the commit
(building the compiler, its store and the Wasm linker, refreshing cabal's
index) has its own `setup_timeout_seconds` of 1800, which stays out of the
experiment identity.

`run_command` starts every command in a session of its own and kills the whole
process group on timeout. `subprocess.run` kills only the direct child and then
waits for the pipes to close. Under `compile_with_cabal.py` those pipes are
held by cabal and ghc, so the old timeout returned only once the build had
finished anyway.

`compile_one` deletes the build directory and the artifact of a cell before
it compiles, so nothing of the program itself is left from an earlier run.
`score` is the exception to the shared store: it weighs what a compile costs,
so each of its cells starts from its own copy of the prepared store
(`with_own_store`).

After a successful compile the runner strips the artifact in place before
recording `artifact_size`: `llvm-strip` for native binaries, `wasm-tools strip
--all` for Wasm. The Wasm tool is the only one of the three in the flake that
parses the component AIHC emits, and `--all` removes the `name` and
`producers` sections that hold nearly all strippable bytes in both the AIHC
component and the GHC module.

## Toolchains

The flake builds the GHC wrappers once and exports their directory as
`AIHC_BENCH_TOOLCHAINS`; compile templates reference
`{toolchains}/bin/ghc-<version>`. `ghc-9.14.1-wasm` wraps the `ghc-wasm-meta`
cross-compiler, pinned as a flake input, whose programs run under Wasmtime with
`+RTS -t` statistics like the native ones. A configuration with a `precompile`
template (every Wasm one: `wasmtime compile -o {precompiled} {artifact}`) has
it run after the strip, and its `run` template executes `{precompiled}` (the
artifact with a `.cwasm` suffix) with `--allow-precompiled`, so wall time
measures the program rather than Cranelift. `artifact_size` is still the
stripped Wasm. The runner never invokes `nix run` on this repository itself:
doing so copied the working tree, including `.cache`, into the Nix store on
every compile and raced with the AIHC store preparation writing there. The
toolchain versions are pinned by `flake.lock`, which is part of the experiment
ID.

## Compiling with AIHC

Only the current `aihc` command line is supported, so the runner probes nothing
beyond starting it. It builds the commit's compiler once, before anything is
timed: `nix eval` names the derivations behind the flake's `aihc` app, `nix
build --out-link .cache/gcroots/aihc` builds and roots them in one step, and
every AIHC command of the commit runs that program by its absolute path. No
`nix` runs while the programs compile, and the garbage collector cannot take
the compiler away halfway through a commit. A commit whose compiler does not
evaluate, build or start is recorded as `build_failed`. Commits older than
`aihc_since` predate that command line and are never planned.

Before the compiler is used it is checked: `nix store verify` compares its
closure with the hashes Nix recorded, and on macOS `codesign --verify
--strict` checks every executable and library in it against its own code
signature, which is what the kernel enforces page by page while a program
runs. A build that fails is deleted and built once more; a second failure is
a machine fault (see below). The store paths the runner itself was started
with -- the GHC toolchains, the corpora, the strip and Wasm tools -- are rooted
under `.cache/gcroots/runner` and checked the same way, since on macOS Nix does
not count a process's environment as a root.

`aihc build <package directory>` builds every executable of a Cabal package,
resolving and installing the `build-depends` of each executable stanza
itself, so the compile template is the command itself rather than a wrapper
script:

```text
{aihc} build {source} --target T --gc semispace -O<level> -o {artifact_dir}
```

`{aihc}` is the built compiler. A configuration whose compile command starts
with `nix` is rejected when the configuration loads.

The executables land in `{artifact_dir}` under the names their stanzas carry
(plus `.wasm` for the WebAssembly target), which is why an AIHC artifact is
named after the benchmark's `package`. The runner appends `--store` and
`--build-root`; the latter gives every cell its own build directory so
parallel compilations do not share the worktree's `.aihc-target`. It also
sets `AIHC_HSC2HS`, unless the environment already does, to the native
GHC's `hsc2hs-<version>` under `AIHC_BENCH_TOOLCHAINS`: `aihc build`
otherwise looks for a bare `hsc2hs` on `PATH`, which the runner's environment
does not have, and dependencies such as `unix`, `directory` and `time` are
`.hsc` packages.

The native GHC configurations use the default GMP `ghc-bignum`
backend. The Wasm GHC is `native-bignum` by construction, since there is no
GMP for `wasm32`, so Wasm ratios compare against a native-bignum GHC while the
native ones compare against GMP.

Before the parallel compilation phase the runner creates a store scoped to the
suite key, platform, and commit. It prepares each selected target/GC runtime
(for commits before ai-haskell-compiler/aihc#2142; from that commit on the
runtime is the `aihc-rts` core library that installing `aihc-base` builds,
`prepare-runtime` no longer exists and `build` takes no `--gc`, which the
runner recognises by `core-libs/aihc-rts` in the tree and drops the option),
then installs `aihc-base` and the benchmarks' boot-library dependencies once
per target and optimization level -- a level is part of an installed package's
identity, so a store entry is only reused by builds at the same level.
`aihc-base` is installed with `--immutable`: it is named by its path in the
worktree, which would otherwise make it a local package that `install` builds
in place under the source tree, while `aihc build` resolves it as a core
standin and looks for it in the store. The store key is the same either way,
since it hashes the package and the build rather than how it was named. GHC
gets its boot libraries for free. Runtime preparation
and library installation run per target, so a failure for one target (for
example a missing WASI sysroot) is recorded on that target's AIHC cells only.
The flake exports `AIHC_WASM_SYSROOT`, built from the nixpkgs `wasilibc` the
same way AIHC's own flake does.

## Corpus benchmarks

A benchmark with `corpus_env` reads a directory that the flake builds and
exports under that variable (`AIHC_BENCH_CPP_CORPUS` for
`corpus/cpp/corpus.nix`, `AIHC_BENCH_PARSER_CORPUS` for
`corpus/parser/corpus.nix`, `AIHC_BENCH_MICROHS_CORPUS` for
`corpus/microhs/corpus.nix`). The runner refuses to build cells without it and
`doctor` reports it. The directory is the program's last argument; a
configuration whose program runs under a sandbox lists in `corpus_options`
the host options that expose it (`--dir {corpus}` for Wasmtime), inserted in
front of the artifact. The experiment ID of a corpus benchmark also hashes
every file under the directories its `corpus_sources` name -- the corpus's
own directory and the shared snapshot pin under `corpus/stackage` -- so a
change to the pin, an assembly script or a stand-in header restarts the
history of the benchmarks that read it and no other. A benchmark without
`corpus_sources` hashes all of `corpus/`.
## Released executables

A benchmark can measure a program as it is released, such as the `mhs`
executable of the MicroHs Hackage package. Four keys make this possible:

- `package_env` names a directory that the flake builds and exports: a Cabal
  package. Each compiler builds a writable copy of it, with the files of the
  benchmark directory (`source`) laid over the copy. Thus, the benchmark
  directory holds only pins, such as `cabal.project.freeze`.
  `package_sources` lists the directories the package is built from. The
  experiment ID hashes them, as it hashes `corpus_sources`.
- `run_arguments` is the command line of the program, in place of the corpus
  directory as the only argument. It can name `{corpus}` and `{output}`.
- `run_directory` is the working directory of the program, for example
  `{corpus}`.
- `expected_output_sha256` is the SHA-256 of the file `{output}`. The runner
  deletes the file before each run and checks it after the run, in addition
  to `expected_stdout`. `output_name` sets the file name (default `output`),
  because a program can read meaning into it: `mhs` writes C only to a file
  whose name ends in `.c`.

A benchmark may also carry its own `process_timeout_seconds`, overriding the
suite-wide one for a sweep that legitimately runs for seconds; being part of
the benchmark definition, it too affects only that benchmark's identity.
Likewise, a benchmark may carry its own `compile_timeout_seconds`, overriding
`measurement.compile_timeout_seconds` for its compiles only. No benchmark
does at the moment. Such a compile holds up its commit for as long as it
runs, so keep the override for benchmarks that need it. The
same holds for `unsupported_backends`, the backends a benchmark's program
cannot run on: its cells for those backends are recorded unavailable with
the reason `unsupported_backend` and never compiled, while every other
benchmark still measures them.

## Result envelope

Each completed attempt produces a versioned JSON envelope:

```text
schema_version            2
run_id
created_at
experiment_id
benchmark
platform
machine_id
environment               fingerprint with id, cpu_brand, cpu_cores, memory_bytes
aihc_commit
compiler_status
unavailable_reason
results[]
  benchmark
  configuration
  compiler_family / compiler_version / compiler_variant
  backend / gc / optimization
  compile                 status, artifact_bytes, stripped, precompiled
  measurement
    status
    samples[]             wall_time_ns, cpu_time_ns, peak_rss_bytes,
                          peak_heap_bytes, allocated_bytes, gc_count, gc_time_ns,
                          gc_max_pause_ns, instructions, cycles
    metrics[]             metric, unit, status, estimate, samples
```

Metrics carry their own name, unit, status, estimate, and samples. The
invocation metrics are `wall_time`, `cpu_time`, `peak_rss`, `peak_heap`,
`allocated_bytes`, `gc_count`, `gc_time`, `gc_max_pause`, `instructions` and
`cycles`; `artifact_size` describes the compiled program. A metric the process
could not report has status `unavailable` and a null estimate.
`allocated_bytes` and `gc_count` are expected to be identical across
invocations and are marked `nondeterministic` when they are not.

## Measurement

The runner directly starts the benchmark process and calls `wait4`, measuring
monotonic elapsed time and child `rusage`. `ru_maxrss` is normalized to bytes;
Darwin reports bytes and Linux reports KiB. CPU time is `ru_utime + ru_stime`.

`instructions` and `cycles` come from the CPU's counters (`aihc_bench/counters.py`).
On Linux the runner opens two `perf_event_open` counters on itself, disabled,
inherited and enabled on `exec`, so they count the child and its descendants
in user space and the totals are read once the child has exited
(`waitid(WNOWAIT)`) and before it is reaped. On Darwin the same moment is
found with a kqueue `NOTE_EXIT`, and `proc_pid_rusage(RUSAGE_INFO_V4)` gives
`ri_instructions` and `ri_cycles` for the process in user and kernel mode. A
multiplexed Linux counter, a machine without counters and a timed-out process
all record the metrics unavailable.

Every cell runs `measurement.runs` times (five), and a completed measurement
has status `measured`. The estimate for `wall_time`, `cpu_time`, `gc_time`,
`instructions` and `cycles` is the lowest sample, since interference only
adds to them; every other metric's is the median. Failures preserve the
samples taken before them. Envelopes from before the fixed count carry
`converged`, `nonconverged` or `budget` instead and still count as measured.

### Runtime statistics

A configuration's `runtime_stats` names the format of a statistics file the
process writes. The `{stats_file}` and `{stats_dir}` placeholders in run
templates name that file; it is removed before each invocation and read after
a successful one, so an old runtime that writes nothing simply yields
unavailable metrics.

- `ghc`: the program is compiled with `-rtsopts` and run with
  `+RTS -t{stats_file} --machine-readable -RTS`. `max_live_bytes` becomes
  `peak_heap`, `allocated_bytes` and `num_GCs` map directly,
  `GC_cpu_seconds` becomes `gc_time`, and the largest
  `gen_<n>_max_pause_seconds` (wall-clock) becomes `gc_max_pause`.
- `aihc`: the runner sets `AIHC_RTS_STATS={stats_file}` in the environment
  (through `--env` and `--dir` under Wasmtime). The runtime is expected to
  write a JSON object with a positive integer `schema` and the fields
  `peak_heap_bytes`, `allocated_bytes`, `gc_count` and `gc_time_ns`, and
  optionally `gc_max_pause_ns`. Other fields are ignored. See [design.md](design.md) for the contract.

## Publication

Results are uploaded with `wrangler`, authorized by the machine's own
`wrangler login`. The uploader stores the gzip envelope in R2 under
`raw/v2/<machine>/<commit>/<run_id>.json.gz` with `wrangler r2 object put`,
then upserts the commit history and inserts the run and its metric estimates
into D1 with `wrangler d1 execute`. Inherited runs are indexed under
`<source run_id>~<sha12>` and point at the source envelope instead of storing
a copy. The Worker in `web/` only reads. Inserts use `INSERT OR IGNORE` on
their primary keys, and the local database records `uploaded_at` only after
both commands succeeded, so an interrupted upload resumes where it stopped.

Each measured envelope also carries the commit's `timing` record, and the
uploader copies it onto the machine's row as `last_commit_sha`,
`last_commit_at` (the envelope's `created_at`) and `last_commit_timing`, so the
overview can show how long the most recent commit took beside the last upload.
Only an envelope newer than the stored one replaces it, so a backlog uploaded
out of order cannot put an older commit back, and inherited envelopes, which
measured nothing, are skipped.

After the runs, the uploader records its suite in the `suites` table: the
suite key, the suite ID and the benchmark to experiment mapping. The suite
uploaded most recently is the active one.

Read endpoints (`/api/overview`, `/api/series`, `/api/commit/<sha>`,
`/api/coverage`, `/api/commits`, `/api/machines`, `/api/experiments`) are
public, cached for one minute, and default to the active suite; `?suite=<key>`
selects a recorded suite and `?experiment=<id>` a single benchmark experiment.
Responses carry `suite` and the `benchmarks` mapping. A commit counts as
covered once every benchmark in the suite has a run for it; the overview's
headline commit is the newest one measured for the whole suite, falling back
to the newest measured for any benchmark while a new benchmark fills in, and
the coverage strip marks partially covered commits `P`. `/api/raw/<key>`
streams envelopes from R2. The D1 schema is `web/migrations/0001_init.sql`
plus the later migrations in the same directory.

The overview is materialized: the Worker stores the computed JSON in R2 under
`cache/overview/v2.json` and serves the front page from that copy without
touching D1, which is slow from a cold Worker. A copy older than a minute is
served as is and recomputed in the background. After an upload the uploader
deletes that object with `wrangler r2 object delete`, so the next request
recomputes it, and then requests `/api/overview?refresh=1` to warm the copy
before anyone visits. The warm-up goes through Cloudflare's edge, whose bot
protection may answer 403 to a non-browser client; that only means the next
visitor waits for the recomputation. A refresh request is ignored while the
copy is younger than ten seconds.

## Platform independence

Apple Arm64 and Linux AMD64 keep separate local databases and publish separate
series. Publishing merges catalog entries by experiment, platform, benchmark,
and metric, so one platform cannot replace the other. Absolute values are never
combined across environment IDs.