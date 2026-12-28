# AIHC benchmarks

Historical runtime benchmarks for every first-parent commit on
[`ai-haskell-compiler/aihc`](https://github.com/ai-haskell-compiler/aihc)
since `aihc_since` in `benchmark.json` (2026-10-01); earlier commits are
outside the benchmark window and are never planned.

Results are published at [perf.aihc.app](https://perf.aihc.app): an overview
of AIHC against GHC for the newest measured commit, a timeline per benchmark
and metric, a page per commit, and the coverage of the commit history.

## Running locally

Requirements are Nix and Git. The GHC side resolves its dependencies against a
local Hackage package list, which `cabal update` populates. A benchmark's
freeze file pins the moment of the index it was solved against, and cabal
refuses to resolve against an index older than that pin, so a machine whose
`cabal update` predates it cannot build that benchmark at all. `doctor`
compares the two and says to run `cabal update` when the machine is behind,
and `run` refreshes the list itself, before anything is timed, whenever a
benchmark pins a newer index than the machine has. Without that a stale
index took out every GHC baseline for `aihc-cpp-stackage` and stopped a
sweep, and three weeks later the MicroHs benchmark landed with a pin newer
than every worker's list and stopped all of them -- while `doctor` called
the lists fine, because cabal writes the word `HEAD` into its timestamp
file and the check gave up on it silently. The list's own modification time
is what dates it now.

AIHC keeps a package list of its own, which `run` refreshes with the newest
compiler on the measured branch once the list is twelve hours old and then
holds still for the length of the run. The hold works by touching the
derived table, so the tarball beside it is what says how old the list is: the
table's time only said when the last run was, and one worker measured against
a three-week-old index while `doctor` reported it an hour old. The committed
`aihc.lock` of a benchmark had been solved against a newer index, so that
worker's compiler judged it stale, solved afresh and rewrote the lock in the
checkout, and since the experiment id hashes the benchmark directory, every
commit it measured from then on was filed under a suite nobody was looking
at. AIHC now compiles a scratch copy of the benchmark directory, so a
re-solve can never reach the checkout.

```console
nix develop --command cabal update
nix run . -- doctor
nix run . -- plan --fetch
nix run . -- run
```

Without `--aihc-repo` the commands use
[`ai-haskell-compiler/aihc`](https://github.com/ai-haskell-compiler/aihc),
cloned once into `.cache/aihc` and reused afterwards. Pass `--aihc-repo` (or
set `AIHC_REPOSITORY`) to benchmark another clone URL, or a local checkout
with an `origin/main` remote:

```console
nix run . -- run --aihc-repo /path/to/aihc
```

`doctor` prints the machine ID that keys this machine's results. It is derived
from the CPU model and a hashed hardware identifier and frozen in
`.state/machine.json`; pass `--machine <id>` to override it.

Run one commit with `run`, or continue until every commit has a terminal
result with `run --all`. A sweep reloads the compiler's history before each
commit it chooses -- fetching first when `--fetch` is given -- so a commit
that lands while the sweep is running is planned straight away rather than
after it finishes. A fetch that fails leaves the history as it was and says
so, since a branch briefly out of reach is no reason to stop measuring. The planner measures an unmeasured `HEAD` first, then the first commit in the
benchmark window. It then bisects the range with the largest relative change
in wall time or allocated bytes between measured endpoints. Gap width and
recency only break ties, so sharp changes are localized before quiet ranges
are filled in. When endpoints have equal values or no comparable results, it
bisects the widest gap to discover changes. Commits that leave the compiler-relevant paths
untouched inherit their neighbour's result instead of being measured.
`plan` reports measured and inherited coverage separately. Compile time is a
published metric, so compilation is as timing-sensitive as execution: both are
sequential and neither shares the machine with anything else the suite does.
Building the compiler itself is not timed and may use the whole machine.

Nothing the suite does competes with a measurement, but something else on the
machine can, and both compile time and run time move when it does -- in a way
that afterwards is indistinguishable from a change in the compiler. Since
measurement is sequential, the load average while it runs should sit near one;
`run` samples it before each cell and, when the median exceeds 2, warns and
records `contended` on the commit. The median of the samples taken after the
first two minutes, not of all of them: load average is a trailing one-minute
mean and the compile phase before it uses every core, so the early samples
measure the suite's own work rather than anyone else's. Judging them warned
on 11 of the first 12 commits on a worker that was running nothing else. A
measurement shorter than those two minutes gets no verdict at all, and
something that really shares the machine is still there once the decay has
gone. That does not make the numbers good, it makes them answerable.

Every configuration is measured in four profiles: `O0`, `O1`, `O2` and `Os`.
AIHC passes the matching `-O` flag to `aihc build`, where `-O2` and `-Os` also
compile the whole program at once. GHC has no size level, so its `Os` profile
builds with `-O1`. Every program except MicroHs takes the profile name and
then the backend (`native`, `llvm` or `wasm`) as its last two arguments, after
the corpus directory of a corpus benchmark, and does a different amount of
work in each cell, sized so an AIHC run lasts about half a second. An AIHC
`-O2` build is tens of times faster than an `-O0` one and a Wasm build under
Wasmtime several times slower than a native one, so a single size gave some
cells milliseconds, where startup and timer noise are the measurement, and
others tens of seconds. Native, LLVM and Wasm builds each have their own
sizes: an AIHC LLVM `-O0` build runs two to four times slower than a native
one, so sharing the native sizes left LLVM `-O0` cells at one to three
seconds. Both compilers run the same size in a configuration, so the
ratio between them still compares the same work, but two profiles or two
backends of one benchmark do not, and their times are not comparable with
each other. The sizes are recalibrated as the compiler gets faster, which
starts a new history for the benchmark; the last full recalibration (every
benchmark but MicroHs, whose input is fixed) is recorded in
[docs/calibration-2026-11-25.json](docs/calibration-2026-11-25.json). A few
cells cannot reach the target because their smallest input is already
slower: the resolver and type-checker benchmarks, whose smallest input is
the 14 wired primitive modules of the real core library, and the `-O0`
fgl queries under LLVM and Wasm, whose floor is one query per family. Both
compilers apply the level to the whole build: on the GHC side that takes a
`package *` stanza in the generated project file, since cabal's command-line
`-O` and `--ghc-options` reach local packages only and would leave the
Hackage dependencies at `-O1` through the native backend.

GHC ships `text`, `bytestring`, `containers` and the rest of its boot
libraries already compiled, at the level its own release was built with, so an
`O0` profile would otherwise link optimized libraries where AIHC compiled its
equivalents at `-O0`. The GHC side rebuilds them from source instead, at the
profile's level. Their versions are left to the solver rather than pinned to
what the compiler ships, so the bounds a benchmark and its dependencies
declare still decide: GHC 9.14.1 ships `time-1.15` while `snappy-hs` requires
`time <1.15`, and pinning the shipped version made that benchmark unsolvable.
The freeze file's `index-state` is what keeps the choice deterministic.
`base`, `ghc-prim`, `ghc-internal`, `ghc-bignum`, `rts`, `template-haskell`
and what they depend on are wired into the compiler and stay as shipped, so a
benchmark that only uses `base` is unaffected. A rebuilt boot library may
predate the `base` it is rebuilt against (`array-0.5.8.0` caps `base <4.22`),
so its bounds on those wired-in packages are relaxed -- and only those. Its
bounds on other boot libraries still hold: relaxing every bound let the
solver keep `unix`'s `os-string` flag off, the branch that wants
`filepath <1.5`, while choosing `filepath-1.5`, and `unix` failed to compile.

Both compilers are timed installing a benchmark's dependencies, except the
core libraries. Those are `core/`'s dependencies: `text`, `binary`,
`containers`, `vector` and the other libraries nearly every benchmark shares.
They are built once, before the clock starts, into each compiler's store,
beside each compiler's own core: the packages GHC wires in and AIHC's
`aihc-base`, `aihc-internal`, `aihc-prim`, `aihc-rts` and
`aihc-template-haskell`. So `fgl-queries` is timed compiling `fgl` and itself,
not `containers`. A benchmark's `aihc.lock` and freeze file must pin the core
libraries exactly as `core/` does, or it rebuilds them inside the timed compile;
`tests/test_core_libraries.py` checks this. See "Core libraries" in
`docs/architecture.md`. Every artifact is stripped before its size is recorded: `llvm-strip` for native binaries and
`wasm-tools strip --all` for Wasm, which also handles the component AIHC
emits. Stripping happens after the timed compile. GHC is measured with its
native and LLVM backends, and with the `ghc-wasm-meta` cross-compiler for
Wasm. GHC targets `wasm32-wasi` while AIHC targets `wasm32-wasip3`; both run
under Wasmtime, so the Wasm ratio includes the difference between the two host
interfaces' startup costs. Wasmtime's own code generation is not part of it:
after the timed compile and the strip, every Wasm artifact is precompiled
with `wasmtime compile` and the runtime measurements execute the machine code
with `--allow-precompiled`. Before that, a Wasm invocation was mostly
Cranelift compiling the module. The precompile step is timed by nobody, and
`artifact_size` remains the stripped Wasm. Every GHC configuration, Wasm included, builds the
benchmark's Cabal package with `cabal build` against the flake's toolchain
(`ghc-<version>` plus its `ghc-pkg`/`hsc2hs` siblings) and a private store per
configuration, so Hackage dependencies are resolved and compiled inside the
timed step for every configuration rather than only the first; a benchmark's
`cabal.project.freeze` pins those dependencies while boot libraries come from
whichever GHC is under test. The freeze file's flag assignments reach every
package that is built, a rebuilt boot library included; `cabal freeze` writes
none for a boot library, so a benchmark that needs one adds the line by hand.

AIHC builds the same package directory with `aihc build`, which reads the
`.cabal` file and resolves its dependencies itself rather than the freeze
file. Non-boot Hackage dependencies therefore carry an exact `==` bound in the
benchmark's `.cabal` (matching the freeze pin), so both toolchains compile the
same version of, say, `snappy-hs`. Boot libraries are deliberately left
unbounded: GHC ships its own and the versions differ per release, so pinning
them in the `.cabal` would break every toolchain but the one the freeze file
was written under.

### Dependencies from Git

A benchmark can use unreleased libraries by adding `git_dependencies` to its
entry in `benchmark.json`. Each entry pins one repository to a full,
40-character lowercase commit SHA and maps package names to directories
relative to that repository's root:

```json
"git_dependencies": [
  {
    "url": "https://github.com/ai-haskell-compiler/aihc",
    "commit": "<full-40-character-commit-sha>",
    "packages": {
      "aihc-tc": "components/aihc-tc",
      "aihc-resolve": "components/aihc-resolve"
    }
  }
]
```

Replace the commit placeholder with the SHA to benchmark. Branches, tags and
abbreviated SHAs are rejected. Use `"."` for a package at the repository root.
Declare the libraries in the benchmark's `.cabal` `build-depends` as usual;
its freeze file and `aihc.lock` should be generated with those local packages
available. Only listed packages override Hackage, so this example continues
to resolve `aihc-parser` from Hackage.

The runner fetches the pinned commit into `.cache/git-dependencies` and stages
fresh source copies for every compiler configuration before starting the
compile timer. GHC receives the selected directories as local Cabal packages;
AIHC receives a `--workspace` containing them. Dependency compilation stays
inside the timed step, with the configuration's optimization settings. The
whole repository layout is retained for relative source and include paths,
but unlisted packages are not added to the workspace. Git submodules are not
fetched. A cached commit can be reused without network access.

URLs, commits and package selections are part of the benchmark's experiment
identity. Changing a pin starts a new result series for that benchmark. The
dependency pin is independent of the AIHC compiler commit being measured.
Fetch or source-validation failures are reported as compile failures without
compile-time measurements.

The [`aihc-resolve-bench` and `aihc-tc-bench` workloads](docs/frontend-benchmarks.md)
use this support to benchmark name resolution and type inference at a fixed
AIHC library commit, with `aihc-parser-5.0.0.0` from Hackage. They process
complete Stackage libraries and their core dependencies in dependency order,
grouping modules into SCC units. `nix build .#frontend-corpus` builds their
pinned runtime inputs.

## Benchmarking with `./bench`

```console
./bench
./bench --once
./bench window add 22:00-06:00
```

`./bench` measures one commit after another and says what it is doing. Before
each commit it prints which commit is next and why: `HEAD` because it is the
newest commit and has no result, `TAIL` because it is the oldest commit in the
benchmark window, or the size of the wall time or allocation difference
between its measured neighbours, and on which benchmark and configuration that
difference was seen. It estimates how long the commit will take -- the median
wall clock of the last ten commits this machine uploaded, or, on a checkout
with no local history, of the last commit the site has from this machine --
and how long the rest of the history will take, counting one commit per
compiler tree since the others inherit its result. `--once` prints that and
exits. Every other command passes through, so `./bench plan` and
`./bench doctor` work as before.

A benchmark starts only when the machine may measure:

- inside a time window, when any are set. `./bench window add 22:00-06:00`
  (also `22-6` or `10pm-6am`) adds one in local time, `window remove` and
  `window clear` take them away, and `window` lists them. They live in
  `.state/schedule.json` and are re-read every second, so a change applies to
  a running `./bench` at once. Outside the windows it counts down to the next
  start, and the estimate of when the history is done accounts for them. A
  commit started inside a window is allowed to finish past its end.
- on mains power. A laptop on battery lowers its clock speeds, which moves
  every timing exactly as a change in the compiler would. macOS is asked
  through `pmset`, Linux through `/sys/class/power_supply`; a machine without
  a battery is on mains. `--allow-battery` overrides it.
- with no other run on the machine. `run` holds `.state/run.lock` while it
  measures, and a second `run` exits 3 rather than measuring the first.

Each commit is measured by its own `run --fetch --upload` process
(`--no-upload` keeps results local), whose output streams beneath a status
line. `run` is silent for hours between "benchmarking" and "recorded", so it
writes where it is to the file `AIHC_BENCH_PROGRESS` names -- the phase, and
while compiling and measuring which cell of how many -- and the status line
shows that with a progress bar, a timer for the commit and for the phase, and
the time left. The time left weighs each phase by its median in this
machine's recent commits, and within compiling and measuring by how fast this
commit's own cells have gone. A run that fails is retried after a minute,
doubling to at most half an hour while it keeps failing.

Once a commit has been measured, its AIHC stores, artifacts and statistics
(`.cache/aihc-stores`, `.cache/artifacts`, `.cache/stats`) are deleted, as are
any a crashed run left behind, so those do not grow with the number of
commits. The compiler roots, the sysroot and the Hackage index stay.

It also says what the suite keeps on disk: the size of `.cache`, with its
three largest entries, and of `.state`, measured in the background since
`du` over many commits' stores takes a while, and the free space on the
disks holding the checkout and `/nix`, with a warning below 20 GB, where a
run is likely to fail partway through.

`./bench` follows both repositories. Every five minutes (`--poll`) it fetches
the compiler and replans, so a commit that lands is considered at once. It
fetches this checkout's upstream too and fast-forwards to it between commits,
never into local commits, and when the checkout changes -- that pull, a local
commit, or an edit to a tracked file -- it restarts itself through `nix run`
so the change is what measures the next commit. A commit being measured is
never interrupted: the change applies once it finishes. `nix run` sees only
tracked files, so a new file takes a `git add` before it is part of a restart.

## The Wasm sysroot

Since [ai-haskell-compiler/aihc@e8f97b72](https://github.com/ai-haskell-compiler/aihc/commit/e8f97b72e076ac9afcba9323c0001d1d854ed100)
(2026-10-05) the compiler links the `wasm32-wasip3` libc that wasi-sdk 34
builds and refuses any other sysroot; the wasi-libc of nixpkgs, which the
flake assembles into `AIHC_WASM_SYSROOT`, is built for preview 1 and calls
the host through imports a component cannot have. Every AIHC Wasm cell on
every machine failed to compile from that commit on. The runner fetches the
two wasi-sdk release assets once, pinned by hash as the compiler's own
`scripts/nix/wasi-sysroot.nix` pins them, cuts them down to the one target
under `.cache/wasi-sysroot-34.0`, and points `AIHC_WASM_SYSROOT` there for
every commit that contains e8f97b72. Earlier commits keep the flake's. The
same commits also link with `wasm-component-ld`, which the flake does not
carry; the runner builds it from the nixpkgs the flake locks (the root
flake's, not `ghc-wasm-meta`'s) and roots it under `.cache/gcroots`, and
puts it on `PATH` for the commit. Both are provided by the runner rather
than added to `flake.nix` because the experiment ids hash that file, and a
change to it restarts every history. A fetch or build that fails is
reported and the Wasm cells fail with the compiler's own message, as
before; the commit is still measured on the other backends. The two come
together or not at all: a sysroot without the linker only moves the failure
from preparing the store to the end of every cell's compile. The components
that libc produces import `wasi:http`, so for the same commits the runner
adds `-S http` to the AIHC Wasm run commands beside the `-S cli` that
`benchmark.json` carries -- there rather than in the configuration, which
the experiment ids also hash.

## The CPP corpus

`aihc-cpp-stackage` measures [`aihc-cpp`](https://github.com/ai-haskell-compiler/aihc-cpp),
the pure Haskell C preprocessor the compiler uses, on every CPP-using module of
a pinned Stackage snapshot. The program is an ordinary benchmark package that
both toolchains compile; its input is a corpus the flake builds:

```console
nix build .#cpp-corpus
cat result/report.txt
```

The corpus is a plain directory: one subdirectory per package holding the
modules that contain preprocessor directives, the `.cabal` file and every file
they `#include`, plus what a real build would add and a bare source tree
lacks. `generated/<package>/cabal_macros.h` carries `MIN_VERSION_` and
`VERSION_` for the package's dependencies at the snapshot's versions, the way
Cabal writes it; `generated/ghcversion.h` and `macros.tsv` carry the
`__GLASGOW_HASKELL__` family for the snapshot's compiler and a fixed
`x86_64`/`linux` platform, so every machine preprocesses the same branches;
`include/` holds stand-ins for headers GHC ships, such as `MachDeps.h`.
`modules.tsv` lists each module with the headers to pre-include and the
directories to search, and `packages.tsv`, `report.txt` and
`unresolved-includes.txt` say what went in and which includes nothing
satisfies (a package-local header only its `configure` script generates, or
one behind a platform conditional the corpus never takes). Because every
decision is written out, a wrong macro or a missing header can be found by
reading the corpus rather than the program.

`benchmark.tsv` is the pool the timed run draws from: an even stride through
the corpus up to 32 MiB of module source (`sampleBytes` in
`corpus/cpp/corpus.nix`; zero selects everything). Each backend and profile
preprocesses its own number of modules, an even stride through the pool,
listed in the program with the tally they produce. A GHC build does the whole
75 MB in about two seconds. `<program> <corpus> --modules N` prints the tally
of N modules, which is how a new count is recorded, and
`<program> <corpus> --report` sweeps every module and prints each
diagnostic, which is how the stand-in headers and macros were chosen: what
remains is Windows-only branches, headers only a package's `configure`
script writes, and includes of test files that live outside the package.

The snapshot is pinned in `corpus/stackage/lts-24.58.json` with the SHA-256
of every package tarball, so each is a fixed-output fetch and a failure names
the package. The pin also records the versions of the packages the snapshot's compiler
ships, which Stackage lists as `core`, so nothing is compiled or installed to
build the corpus. Bump it with `corpus/stackage/update.py`, which needs only
the `all-cabal-hashes` tarball from nixpkgs; the docstring has the commands. The runner receives the
built corpus through `AIHC_BENCH_CPP_CORPUS`, exported by the flake like the
toolchains, and passes it to the program as its first argument (preopened
with `--dir` under Wasmtime). The program checks the tally -- module count,
modules without an error diagnostic, total output bytes -- against the one
recorded for its count and prints `ok`, so a miscompiled preprocessor fails
the run rather than producing a number.
A corpus benchmark names the directories its corpus is built from in
`corpus_sources` (`corpus/cpp` and the shared snapshot pin under
`corpus/stackage` for this one), and those files are part of that benchmark's
experiment identity and of no other: a change to one corpus restarts the
history of the benchmark that reads it and leaves the others valid.

## The parser corpus

`aihc-parser-stackage` measures [`aihc-parser`](https://github.com/ai-haskell-compiler/aihc-parser),
the compiler's Haskell parser, on the modules of the same snapshot that a
parser can read as they sit on disk. Its corpus is built the same way:

```console
nix build .#parser-corpus
cat result/report.txt
```

A module is selected when the package's `.cabal` file declares it (so test
fixtures meant not to parse stay out), it is plain `.hs` rather than `.lhs`
or `.hsc`, it is valid UTF-8 without a byte-order mark, and no preprocessor
would touch it: neither CPP, whether a `LANGUAGE` pragma or the package's
`default-extensions` enable it, nor a custom one named with `-pgmF`. A
package that enables CPP anywhere is left out whole, since a module of it may
rely on the preprocessor without saying so. That keeps about 35,000 of the
snapshot's modules, 240 MB of source. `modules.tsv` lists each with the
package's `default-language` and `default-extensions`, which is what a build
hands the parser before the module's own `LANGUAGE` pragmas; the `.cabal`
file is read loosely, every stanza contributing, so the extension set is a
superset of any one component's.

`benchmark.tsv` is the pool the timed run draws from: an even stride through
the corpus up to 8 MiB of module source (`sampleBytes` in
`corpus/parser/corpus.nix`) that steps over modules above 16 KiB, so it is
many hand-written modules rather than one generated one. Each backend and
profile parses its own number of modules, an even stride through the pool,
as the CPP benchmark does. A GHC build at `-O0` reads the whole corpus in
about two minutes. Every module is read, decoded, parsed and forced completely --
the whole tree and the recovered parse errors -- before the next one
starts, as a compiler front end would consume it. `<program> <corpus>
--report` sweeps every module and prints each parse error, and `--modules N`
prints the tally of N modules. The program checks the tally -- module count,
modules without a parse error, imports and declarations across every tree --
against the one recorded for its count and prints `ok`, so a miscompiled
parser fails the run rather than producing a number.

Before the timed compile the runner installs AIHC's core libraries and the
suite's core libraries (`core/`) into a per-commit store, once per target and
optimization level. GHC gets the same libraries in a prepared store, so both
toolchains are timed doing the same work: the benchmark and its dependencies
outside the core set.

Every commit in a run resolves against one Hackage index. AIHC refetches
its index once the derived table is a day old, and a sweep runs for days, so
the index would otherwise be replaced partway through -- the commits after
the refresh resolving against a different Hackage than the ones before, in
one continuous series. `run` holds the cached index still for the length of
the run, and records its digest in each result's environment, so two results
that resolved differently can be told apart. Picking up a newer index is a
decision between runs rather than one discovered mid-series.

Before measuring anything, `run` refreshes AIHC's Hackage index with the
compiler at `aihc_ref`. A measured commit that found the index stale would
refresh it with its own code, so whether a historical commit builds would
depend on how old the cache happened to be when it was scheduled -- and a
failure is terminal. Warming it first means every commit in a run resolves
against the same index and none of them performs the refresh. A warming
failure is reported and the run continues against whatever is cached.

A fault of the machine is never published as a result. The run stops with
exit code 2 and records nothing for the commit, so the attempt stays unfinished
and the commit is measured again once the machine is sound; no `forget` is
needed. The faults are:

- a toolchain that fails verification before measuring (`nix store verify`,
  and on macOS `codesign` on every executable and library) or that Nix cannot
  build or root for reasons of the machine (network, disk, a killed builder);
- a compiler, or its store preparation, killed with SIGKILL -- nothing a
  compiler does ends that way, while macOS rejecting a code signature and an
  out-of-memory killer both do;
- a program whose code signature stripping broke (macOS);
- a benchmark whose baseline compiler produced nothing. Every AIHC number is
  published as a ratio against GHC, so an AIHC-only result is not a partial
  result but a useless one.

A compiler that fails to build, crashes, or links a program macOS will not run
is the commit's result and is recorded as such.

Results and resumable state are stored in `.state/benchmarks.sqlite3`. A failed
historical compiler is terminal until its record is deliberately removed:

```console
nix run . -- forget <commit>
```

## MicroHs compiling itself

`microhs-self-compile` measures [MicroHs](https://github.com/augustss/MicroHs),
a Haskell compiler written in Haskell, as it is released. Each compiler
builds the `mhs` executable of the `MicroHs-0.16.0.0` Hackage package without
changes, and the runner runs `mhs` on the sources of the same release: what
MicroHs's `Makefile` does to regenerate `generated/mhs.c`. Every module of
the compiler and of its own Prelude and base library is parsed,
type-checked, desugared and translated to combinators, and the combinators
are written out as one C file.

The flake builds both inputs from the Hackage tarball: the unpacked package
(`AIHC_BENCH_MICROHS_PACKAGE`) and the corpus of `lib`, `mhs` and `src`
(`AIHC_BENCH_MICROHS_CORPUS`):

```console
nix build .#microhs-package .#microhs-corpus
```

The benchmark directory holds only `cabal.project.freeze`, which the runner
lays over a copy of the package. `mhs` runs in the corpus directory, because
it records the source paths in what it generates:

```text
mhs -q -imhs -isrc -ilib MicroHs.Main -o <directory>/mhs.c
```

`-q` stops a warning on stdout about a missing `mhs.conf`. Thus, stdout is
empty, and the runner compares the SHA-256 of the output file with
`expected_output_sha256`. A compiler that miscompiles MicroHs fails the run.

MicroHs uses `haskeline`, and `haskeline` uses `terminfo` by default. The
flake puts ncurses in `CPATH`, `LIBRARY_PATH` and `PKG_CONFIG_PATH` for both
compilers, so the package builds with its default flags, and no lock file or
freeze flag is necessary.

The benchmark is not measured on Wasm: `unsupported_backends` lists `wasm`,
and those cells are recorded unavailable (`unsupported_backend`) without
being compiled. AIHC's `wasm32-wasip3` runtime reaches the host through WASI
preview 3 only and refuses a program that imports preview 1, which the C code
of `unix`, `directory`, `file-io` and `time` needs. GHC's Wasm build does
run, but its `Int` is 32 bits, so MicroHs writes six of its literals wrapped
and the output no longer matches the native one.

To move to another release, change `version` and the tarball hash in
`corpus/microhs/corpus.nix`, and write the freeze file and the expected
output hash again.

## SHA digests

`sha-digest-v2` runs four hash chains over a fixed 4 KiB block:
SHA-256 and SHA-512 of the block followed by the previous digest, and
HMAC-SHA-256 and HMAC-SHA-512 of the block keyed with the previous MAC.
Every round depends on the one before, so none can be shared or skipped.
It uses the `Pure` modules of
[`ppad-sha256-0.3.7`](https://hackage.haskell.org/package/ppad-sha256-0.3.7)
and [`ppad-sha512-0.2.6`](https://hackage.haskell.org/package/ppad-sha512-0.2.6),
unboxed `Word32#` and `Word64#` code over strict `ByteString`. Their default
modules hand blocks to C routines that use the CPU's SHA instructions, which
would measure the C compiler rather than AIHC. `sha-digest-v1` used
[`SHA-1.6.4.4`](https://hackage.haskell.org/package/SHA-1.6.4.4), which is
pure Haskell too but far slower; `cryptohash-sha256` hashes in C and is not
an option for the same reason.

The program prints `ok` only when the four final digests match the ones
[`scripts/sha-digest-fixtures.py`](scripts/sha-digest-fixtures.py) computes
with Python's `hashlib` and `hmac`, so a miscompiled library fails the run.
On 2026-12-17 the round counts were calibrated to about half a second of
CPU on an Apple M4 Pro, from 31 rounds (Wasm `-O0`) to 14,511 (LLVM `-O2`):

| Profile | Native rounds | LLVM rounds | Wasm rounds |
| --- | ---: | ---: | ---: |
| O0 | 109 | 35 | 31 |
| O1 | 1,917 | 2,104 | 626 |
| O2 | 10,500 | 14,511 | 13,228 |
| Os | 1,018 | 958 | 169 |

AIHC `2765d7eb4` could not compile the packages unpatched: it rejected
`Exts.wordToWord32# $ case ...`, where GHC types `f $ x` like `f x` and so
allows an unlifted argument, and it failed at `-O0` on every target.
[AIHC #4308](https://github.com/ai-haskell-compiler/aihc/pull/4308), merged
as `6e24922bc`, fixes both, and a stack overflow at `-O0` behind them; the
counts were measured with `2765d7eb4` plus that pull request, and the `-Os` to
`-O2` counts agree within 2% with those first measured on `2765d7eb4` with the
one line patched. AIHC commits before `6e24922bc` fail this benchmark.

To resize a configuration, run its AIHC build with `--print <rounds>`, take
the digests from `scripts/sha-digest-fixtures.py <rounds>`, and update `work`
and `expectedDigests` in `Main.hs`.

## String metrics

`string-metrics-v1` runs every function of
[`text-metrics`](https://hackage.haskell.org/package/text-metrics-0.3.3)
over a fixed list of word pairs: `levenshtein`, `levenshteinNorm`,
`damerauLevenshtein`, `damerauLevenshteinNorm`, `overlap`, `jaccard`,
`hamming`, `jaro` and `jaroWinkler`. The words are 40 to 64 characters long,
drawn by a seeded generator from sixteen ASCII letters and four characters
outside ASCII, so the library's UTF-8 iteration sees code points of one, two
and three bytes. Two pairs in three are a word and an edited copy of it (a
few substitutions, adjacent transpositions, insertions and deletions); the
third is two unrelated words. The results are folded into an FNV-1a
checksum, and the program prints `ok` only when the checksum matches the one
a GHC build produces for that profile, so a miscompiled library fails the
run instead of producing a number.

The library's work is in `Data.Text` iteration, mutable unboxed arrays
(`primitive` and `vector`), `Data.Map.Strict` and `Ratio Int` arithmetic.
Three of the metrics are quadratic in the word length (Levenshtein,
Damerau-Levenshtein and Jaro each fill a dynamic-programming table of
`|a| * |b|` cells), `overlap` and `jaccard` build a character-count map per
word, and `hamming` is linear. The pair count is per backend and profile,
sized so an AIHC build takes about half a second on an Apple M4 Pro; the
2026-11-25 counts run from 10 pairs (Wasm `-O0`) to 9,420 (native `-O2`).

To resize a profile, build the benchmark and run it with `--print <pairs>`,
which prints the checksum for that many pairs, and copy the count and
checksum into `work` in `Main.hs`.

## Regex log extraction

`regex-log-extract-v1` uses `regex-tdfa-1.3.2.7` to extract six fields
from deterministic HTTP access logs: IP address, timestamp, method, path,
status and byte count. The expression is compiled once per process and
matched against strict `ByteString` lines with varying field lengths. Every
fifth line has an invalid final byte, which tests late failures. All seven
whole-match/capture offset-length pairs, or a failure marker, enter a
64-bit checksum. The program prints `ok` only when the checksum agrees
with GHC. Input generation and one-time regex compilation are included
in the process measurement.

Each profile and backend has its own line count. These counts target about
half a second on an Apple M4 Pro. They were first calibrated on 2026-10-20
with AIHC `1247d35bf`, GHC 9.12.4 for reference checksums, and Wasmtime
47.0.1, and recalibrated on 2026-11-25 with AIHC `3b5102082` and GHC 9.14.1
(see [docs/calibration-2026-11-25.json](docs/calibration-2026-11-25.json)),
by which time `-O1` and `-O2` had become up to 28 times faster:

| Profile | Native lines | LLVM lines | Wasm lines |
| --- | ---: | ---: | ---: |
| O0 | 1,504 | 375 | 292 |
| O1 | 25,902 | 14,740 | 5,923 |
| O2 | 34,734 | 21,891 | 9,276 |
| Os | 4,899 | 4,661 | 1,016 |

[The first calibration record](docs/regex-log-extract-calibration.json) includes
all samples, checksums and toolchain details. GHC and an independent Python
capture-offset calculation agree for every configured line count.

This workload exposed a compiler bug and a library portability problem.
Lazy patterns in do binds forced tuples too early, which caused a
blackholed thunk error in the regex compiler.
[AIHC #2780](https://github.com/ai-haskell-compiler/aihc/pull/2780)
fixes that error. Older regex-tdfa releases declared the length of
`memcpy` as `Int#`, which differs from WASI `size_t` on AIHC.
Release 1.3.2.7 uses `copyMutableByteArray#` in both capture engines.
The calibration compiler includes the blackhole fix and does not include
the symbol-specific workaround from AIHC #2781.

A separate O2 comparison on 2026-10-21 used the same 6,391 lines for all
three builds. GHC 9.12.4 native took 0.085s, AIHC native took 0.515s
(6.07 times GHC's runtime), and AIHC LLVM took 0.575s (6.77 times).
GHC's dependencies were rebuilt at O2 with the repository's build helper.
These are process times, including startup, and use the minimum of five
runs after one warm-up. The machine had other active processes, so treat
the results as approximate. This compares AIHC LLVM with GHC native;
GHC LLVM and Wasm comparisons were not run.
[The comparison record](docs/regex-log-extract-comparison.json) contains
all samples and the measurement method.

To resize a configuration, run `--print <positive line count>` with its
AIHC build, obtain the reference checksum with GHC, and update `work` and
`checksums` in `Main.hs`. For Wasm, precompile with `wasmtime compile` and
time `wasmtime run -S cli -S http --allow-precompiled`. Confirm that the
final profile/backend invocation prints `ok`, then record its timings.

## Library workloads

Four benchmarks run real Haskell libraries, or a solver written for the
suite, on generated input. Each prints `ok` only when a 64-bit FNV checksum
of its output matches the one a GHC build produces, so a miscompiled
library fails the run instead of producing a number.

- `pubgrub-solve-v1` is a PubGrub dependency solver, written for the suite
  in `benchmarks/pubgrub-solve/PubGrub.hs`, with unit propagation, conflict
  resolution that learns incompatibilities, and backjumping. Each package's
  version set includes 0 for "not selected", so terms are plain `IntSet`s and
  negation is a complement. The program solves a sequence of instances in
  turn: 5 to 7 queens with one banned column per row (some solvable, some
  not), two seeded registries of 25 packages with ranged dependencies, and a
  pigeonhole problem whose pigeons each use a seeded subset of the holes,
  which is always unsolvable and makes resolution expensive. Every solution
  is checked against every dependency, and outcomes, conflict counts and
  selected versions enter the checksum. `--stats <n>` prints each
  instance's outcome and conflict count.
- `happy-codegen-v1` drives
  [`happy-lib-2.2`](https://hackage.haskell.org/package/happy-lib-2.2), the
  library behind Happy: it parses a generated `.y` grammar, mangles it,
  builds the LALR(1) tables and produces the parser module, and hashes every
  character of that module. The grammar has one statement form per family,
  each with its own five-level expression language over shared tokens, so
  the automaton grows with the family count and its cost grows faster than
  linearly.
- `juicypixels-jpeg-v1` encodes a generated square picture as JPEG at
  quality 85 with
  [`JuicyPixels-3.3.10`](https://hackage.haskell.org/package/JuicyPixels-3.3.10),
  decodes it again and hashes the encoded bytes and every decoded pixel. The
  picture mixes gradients, checkers and hashed noise and uses integer
  arithmetic only. Run time moves in steps of the 16-pixel macroblock.
- `rasterific-scene-v1` renders a generated scene with
  [`Rasterific-0.7.5.4`](https://hackage.haskell.org/package/Rasterific-0.7.5.4)
  and hashes every pixel: circles with radial gradients, cubic Beziers with
  round joins and caps, dashed polylines with linear gradients, and rounded
  rectangles under a fixed rotation matrix. The scene avoids `rotate`, arcs
  and focused gradients, the parts of Rasterific that call `sin`, `cos` and
  `atan2`, since libm results may differ between macOS, Linux and Wasm.

JuicyPixels depends on `zlib` although JPEG does not use it. Both freeze
files and both `aihc.lock` files build it from its bundled C sources
(`+bundled-c-zlib`, `zlib-clib`) on every platform, as Wasm must anyway,
rather than linking a system `libz` that the runner's environment may lack.
An AIHC commit that cannot read a lock solves the plan again, and that plan
links the system `libz`. The runner thus gives the Nix `zlib` headers and
library too: without them, `rasterific-scene` failed to compile on Linux.
The locks use format 1 (JSON), which every AIHC commit in the benchmark
window reads; commits from 2026-11-23 write format 2.

Sizes were calibrated on 2026-11-24 on an Apple M4 Pro with AIHC
`baf3bf703` and Wasmtime 47.0.1, as the minimum of five complete process runs
after one warm-up, with RTS statistics enabled. They target about half a
second:

| Benchmark | Size | Native O0 / O1 / O2 / Os | LLVM O0 / O1 / O2 / Os | Wasm O0 / O1 / O2 / Os |
| --- | --- | ---: | ---: | ---: |
| `pubgrub-solve` | instances | 84 / 1,820 / 2,385 / 257 | 21 / 1,802 / 2,413 / 238 | 16 / 590 / 873 / 48 |
| `happy-codegen` | grammar families | 20 / 70 / 86 / 35 | 10 / 69 / 75 / 35 | 8 / 35 / 42 / 16 |
| `juicypixels-jpeg` | picture side | 153 / 823 / 1,052 / 279 | 79 / 795 / 991 / 250 | 51 / 399 / 543 / 116 |
| `rasterific-scene` | shapes | 44 / 127 / 457 / 37 | 14 / 122 / 437 / 27 | 10 / 32 / 147 / 33 |

Rasterific draws on a 512-pixel canvas except at `-O0` and Wasm `-Os`,
which use 128 pixels: clearing and hashing the larger canvas alone took 0.47
to 1.9 seconds there. AIHC's `-Os` is far slower than its `-O1` on these
pixel loops (an empty 512-pixel canvas took 0.47 seconds at Wasm `-Os` and
0.02 seconds at Wasm `-O1`;
[AIHC #3500](https://github.com/ai-haskell-compiler/aihc/issues/3500)). [The calibration
record](docs/library-benchmarks-calibration.json) has every sample.

Two profiles were not calibrated cleanly at first, because of compiler bugs
found while adding these benchmarks: `pubgrub-solve` did not compile at
`-Os` ([AIHC #3498](https://github.com/ai-haskell-compiler/aihc/issues/3498)),
and `juicypixels-jpeg` decoded wrong pixels at `-Os`
([AIHC #3499](https://github.com/ai-haskell-compiler/aihc/issues/3499)). Both
work at AIHC `3b5102082`; on 2026-11-25 the `pubgrub-solve` `-Os` counts,
which had reused the `-O1` ones and ran for four to five seconds, were
calibrated on their own, native `-Os` of `juicypixels-jpeg` and
`rasterific-scene` were enlarged, and the other library cells were confirmed
within about 20% of the target.

To resize a configuration, run its AIHC build with `--print <size>`
(`--print <side> <shapes>` for Rasterific), obtain the checksum from a GHC
build, and update `work` and `checksums` in `Main.hs`.

## Comparing two builds

```console
nix run . -- compare HEAD~5 HEAD
nix run . -- compare main --worktree /path/to/aihc \
  --bench integer-fibonacci-v1 --rounds 20
```

`compare` builds both compilers, compiles the selected benchmarks with each, and
runs them in interleaved A, B, A, B rounds, after one discarded warm-up round,
so machine drift affects both sides equally. It prints medians, the change of B
relative to A, and a bootstrap 95% interval on that change; `--markdown` formats
the table for a pull request. Results are stored locally in `adhoc_runs` and
never uploaded.

## Scoring a change to the optimizer

```console
nix run . -- score main --worktree /path/to/aihc --level O1
nix run . -- score HEAD~1 HEAD --level O0 --level O1 --level O2 --level Os --markdown
```

`score` answers one question for each optimization level: is build B better
than build A for what that level is for? AIHC's
[`docs/optimization-levels.md`](https://github.com/ai-haskell-compiler/aihc/blob/main/docs/optimization-levels.md)
defines the levels with it. For one benchmark, the score of a level is
`compile^c * run^r * size^s`: the cost of the timed compile, the cost of one
run, and the size of the stripped artifact, each with the exponent the level
gives it (`LEVEL_WEIGHTS` in `aihc_bench/score.py`):

| Level | Compile | Run | Size | Meaning |
| ----- | ------: | --: | ---: | ------- |
| `-O0` | 1 | 0.25 | 0 | 4% less run cost pays for 1% more compile cost |
| `-O1` | 1 | 1 | 0.25 | 1% less run cost pays for 1% more compile cost |
| `-O2` | 0 | 1 | 0 | only the speed of the program counts |
| `-Os` | 0 | 0 | 1 | only the size of the program counts |

The score of a level is the geometric mean over the benchmarks, and the tool
prints the change of that score from A to B. Because the score is a product,
the change needs no baseline without an optimizer, and the changes of two
steps multiply to the change of both.

It measures the way `compare` does, with these differences. The compiles
are measured as well as the runs: every cell of a level that weighs the
compile is compiled `--compile-rounds` times by each side, the sides taking
turns and swapping who goes first each round, and each compile starts from
the prepared store like a published one, so each one builds the dependencies.
Costs are instruction counts when the machine has counters for every sample
and CPU time otherwise; CPU time is much noisier, and the report says which
one it used. The estimate of an instruction count is the median of its
samples, and the estimate of a CPU time is the minimum. Only the AIHC
configurations of one backend take part (`--backend`, native by default).
The report also has the change of the bytes that one run allocates, which is
not a part of the score.

These measures keep the spread of the instruction counts small:

- The compiler runs with `+RTS -N1`. With `-N`, the threads of the compiler
  share their work in a different order each time. A published compile keeps
  `-N`, because it is a wall time.
- A compile that counts runs with `--offline`. If a package is not in the
  cache of `aihc`, one more compile with the network fills the cache and does
  not count.
- On Linux, each program runs at fixed addresses, and on macOS each compile
  does. In the other two cases, fixed addresses did not decrease the spread.
- Before each compile that counts, the command reads the compiler, the core
  libraries, and the sources of the dependencies. macOS can remove them from
  the file cache, and the kernel work to get them back is in the count.
- Each side has a copy of its compiler and of its checkout. The paths of the
  two sides have the same length, because a program does more work for a
  longer path. If a length differs, the command stops with a message.
- The runs of one program follow each other, and the one that does not count
  goes directly before the others. The kernel then still has the files that
  the program reads in its cache.

On macOS, the score leaves out `aihc-cpp-stackage` and
`aihc-parser-stackage`. They read thousands of files, so most of what they
cost there is work of the kernel.

The counts on Linux are of user mode only. macOS has no counter of user mode
only: `ri_instructions` includes the kernel, and no other field of
`proc_pid_rusage` separates them.

So the load of a Mac changes its counts. Two scores of one compiler, at load
averages of 60 and 25, differed by 0.9% to 1.4% in the compile count at `-O1`,
while the two sides of each score differed by 0.2%. A stored baseline from a
different hour then gave a wrong `worse` (+0.8%) and a wrong `better` (-1.1%).
So on macOS a verdict against a stored baseline needs a change of 2%. To
decide about a smaller change, use `--fresh-baseline`.

It is built to be run after every change to a pass, so it does no work it
can avoid:

- Instruction counts repeat from one day to the next, so a side A measured
  with them is stored in `score_baselines`, keyed by its commit, the
  platform, the benchmark's experiment id and the configuration. The next
  `score` against the same commit measures side B only, and does not build
  side A's compiler at all. `--fresh-baseline` measures it again. A machine
  without counters never uses a stored baseline, since CPU time is only
  comparable between runs made in the same minutes. A baseline of a different
  measurement method (`MEASUREMENT_METHOD` in `aihc_bench/score.py`) is not
  used either.
- With counters each side compiles every cell once and runs it once, after a
  warm-up run; without them it takes three compiles and five runs. One sample
  shows no spread, so only `--minimum-effect` separates a change from the
  noise. `--rounds` and `--compile-rounds` take more samples.
- With counters, several compiles go at the same time (`--jobs`, by default
  half of the processors, with 6 GiB of memory for each). Each uses one thread
  and has its own copy of the prepared store. Their wall times are not
  comparable. Without counters, one compile goes at a time.
- `--quick` scores the four benchmarks in `QUICK_BENCHMARKS`, which are cheap
  and have little noise. Use it to look for a change, and all benchmarks to
  decide about one.
- A level that gives the compile no weight compiles each cell once.
- `--compiler PATH` takes an `aihc` already built from the `--worktree`
  checkout, such as an incremental build, in place of a Nix build of side B.
- `--level` is required: work on an optimization targets one level, so
  only that one is measured. Naming all four is the check, made once at
  the end, that the others did not get worse. `--bench` narrows the run
  further.

The verdict of a level is `better` or `worse` only when the change is at
least `--minimum-effect` (0.5%) and its bootstrap 95% interval excludes zero;
otherwise it is `no difference`. A benchmark that A compiles and runs and B
does not makes the level `worse` whatever the rest says. `--json` prints the
score and every sample for a program to read. Like `compare`, the full report goes to
`adhoc_runs` and is never uploaded.

## Measurement

The runner measures complete process invocations, including native startup and
Wasmtime startup, but not Wasmtime's compilation of the module, which happens
once before measuring (see above). It runs each program `measurement.runs`
times (five) and records wall time, CPU time and peak RSS for every run. The
published wall time, CPU time, GC time, instructions and cycles are those of
the quickest run: the programs are deterministic and measured one at a time,
so interference only ever slows a run down. Peak memory and the longest GC
pause are the median. A fixed count makes a cell cost a known multiple of one
invocation, from ten milliseconds in the integer benchmarks to ten seconds in
`aihc-cpp-stackage`. Peak heap, bytes allocated, GC count, GC time and the longest GC pause come from GHC's
`+RTS -t` output and from the `AIHC_RTS_STATS` hook once the AIHC runtime has
it; the longest pause is optional in the hook, so a runtime that reports the
rest but not it leaves only that metric unavailable.

Every invocation also records the instructions it retired and the cycles it
took, from the CPU's own counters. Wall time moves with whatever else the
machine is doing; the instruction count barely moves at all -- repeated runs
agree to a few parts in a million on Linux -- so a change in the compiler
shows up in it even where timing noise hides it. On Linux the runner opens
`perf_event_open` counters on itself that every child inherits and enables
when it calls `exec`, so the count covers the benchmark process and anything
it starts, in user space only; that needs `perf_event_paranoid` at 2 or
lower, the kernel default. On macOS it reads `ri_instructions` and
`ri_cycles` from `proc_pid_rusage` once the process has exited and before
it is reaped, which covers that one process in user and kernel mode. The
two are therefore not comparable across platforms, which machine ids keep
apart anyway. A counter that was multiplexed with others only ran part of
the time and is recorded unavailable rather than extrapolated, and `doctor`
reports whether this machine can count at all. A GHC baseline measured
before a metric existed is not reused, since it would leave that metric's
ratio empty for the whole reuse window. Compile time and artifact size are recorded per compilation. Every
configuration is compiled from scratch -- the build directory and any previous
artifact are removed first -- so compile time always describes a full compile
rather than an incremental no-op. Both compilers run with `+RTS -N -RTS` and so
use every core, which makes compile time a multithreaded measurement of one
compiler with the machine to itself.

A GHC configuration is not measured again for every AIHC commit. Its inputs
are the benchmark, the toolchain and the machine, and none of them is the
commit under test, so the number cannot have moved. A GHC result is reused
for `baseline_reuse_hours` (720, thirty days, by default; zero measures everything every
time), after which it is measured again, and a changed `environment_id` -- a
new OS, CPU or runner -- discards it at once. What this trades away is drift
cancelling: an AIHC number measured now against a baseline measured earlier
carries whatever the machine did in between, which the window bounds. Reused
entries record `reused_from`, naming the commit and moment their baseline
came from. The AIHC side is never reused: its compiler is the commit.

Each commit records its wall clock per phase -- building the compiler,
preparing the AIHC stores, compiling, measuring -- and `run` prints the
breakdown and warns when a commit exceeds `commit_budget_seconds` (an hour by
default; zero disables the check). Building the compiler and preparing its
stores happen once per commit and need no benchmark, so they can dominate an
hour without appearing in any per-cell number; the breakdown is what makes a
slow commit explainable rather than merely slow.

All raw samples and the stopping reason
are retained.

## The worker machines

`deploy/` holds what the two measuring machines run, so that the code behind
every published number is in the repository rather than only in somebody's
`~/bin`. Install it on a machine with

```
deploy/install.sh continuous|window [repository]
```

which writes `~/bin/aihc-bench.sh`, a user unit, and a drop-in giving it a
PATH with nix on it -- a systemd user service does not source login profiles,
and after a reboot the window died on `nix: command not found`. There is one
unit whatever the mode: two runners on one machine measure each other.

`continuous` measures one commit after another until every commit has a
terminal result, then waits for new ones; it suits a machine that does nothing
else. `window` measures one
commit at a time and only starts one between 22:00 and 06:00, for a machine
that hosts CI runners the rest of the day. A commit started just before 06:00
is allowed to finish past it.

Both fast-forward the checkout to `origin/main` between commits. A worker
running an old checkout publishes a different suite from its sibling and
nothing in the results says so, which is how one machine spent a day four
commits behind. Neither runs `run --all`, which returns only once the whole
history is measured and so kept one worker on a days-old checkout.

`~/bin/aihc-bench.sh` is a copy, not a link, so a change under `deploy/`
reaches a machine only when `deploy/install.sh` is run there again.

## Uploading

Results are served by a Cloudflare Worker at
[perf.aihc.app](https://perf.aihc.app), whose source and static pages live in
`web/`. Uploading needs nothing beyond a Cloudflare login on the machine:

```console
wrangler login
nix run . -- upload
nix run . -- run --all --upload
```

The uploader writes envelopes to the R2 bucket and index rows to the D1
database through `wrangler`, so whoever can log in to the Cloudflare account
can upload, and the Worker itself is read-only. A wrangler call that fails
with an expired OAuth token (`Authentication error [code: 10000]`, which
`wrangler whoami` does not see) or a network fault is retried with a growing
backoff; anything else fails at once. Uploads are idempotent, so a retry
cannot double-write. `upload` pushes the commit
list and every run not yet acknowledged; `run --upload` does the same after
each commit. Uploads are idempotent. Machines appear on the site under their
derived id, such as `apple-m4-pro-542f1e`.

## Deploying the Worker

```console
cd web && npm ci && npm run check && npm test
npm run migrate && npm run deploy
```

Pushes to `main` that touch `web/` deploy through GitHub Actions using the
`CLOUDFLARE_API_TOKEN` repository secret, which needs the Workers Scripts and
D1 edit permissions.

See [docs/architecture.md](docs/architecture.md) for the data contract and
[docs/design.md](docs/design.md) for the Worker API.
