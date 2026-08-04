# Backdated activity generator

Generates a git repository whose commit history spans a chosen period with a
progressive, non-uniform activity ramp, then optionally pushes it to a remote.

Python 3.10+, standard library only.

---

## ⚠️ These commits are artificial

**The commits this script produces are synthetic.** They contain no work: each
one appends a random line to `activity.jsonl`. The resulting GitHub
contribution graph reflects a random number generator, not development
activity.

**Do not present this graph as authentic evidence of professional or
open-source activity** — in a CV, a job application, a portfolio, a grant
application or a performance review. Doing so misrepresents your work to
people who read that graph as a real signal, and backdated commits are
straightforward for anyone to inspect (`git log`, commit contents, and the
fact that every commit touches one file).

Legitimate uses: testing tools that read git history, building demo
repositories, benchmarking, and experimenting with contribution-graph
rendering.

---

## Quick start

Preview without creating anything:

```bash
python3 generate.py --dry-run --start-date 2024-12-21 --end-date today --seed 42
```

Generate and push:

```bash
python3 generate.py \
  --start-date 2024-12-21 \
  --end-date today \
  --repository https://github.com/gentil-lenoir/quevvy-ecosystem.git \
  --user-name "gentil-lenoir" \
  --user-email "gentillenoir075@gmail.com" \
  --seed 42
```

The email **must** be an email verified on your GitHub account, otherwise the
commits will not be attributed to you and will not appear on your graph.

Scale the whole profile to any total with `--target-commits`:

```bash
python3 generate.py --dry-run --end-date today --seed 42 --target-commits 100000
```

## Options

| Option | Default | Description |
| --- | --- | --- |
| `--start-date` | `2024-12-21` | `YYYY-MM-DD` or `today` |
| `--end-date` | today | `YYYY-MM-DD` or `today` |
| `--repository` | — | Remote URL; required unless `--dry-run` |
| `--user-name` | — | `git config user.name`; required unless `--dry-run` |
| `--user-email` | — | `git config user.email`; required unless `--dry-run` |
| `--seed` | none | Integer; identical seed ⇒ identical history |
| `--target-commits` | none | Scale the profile so the total lands near this number |
| `--scale` | `1.0` | Manual multiplier (ignored when `--target-commits` is given) |
| `--backend` | `auto` | `auto`, `porcelain` or `fast-import` |
| `--append-log` | off | Accumulate records instead of rewriting (≤ 10 000 commits) |
| `--branch` | `main` | Branch to create and push |
| `--output-directory` | `generated-activity` | Local working directory |
| `--dry-run` | off | Print statistics only, touch nothing |
| `--force` | off | Allow deleting the output directory **and** force-pushing |
| `--no-push` | off | Generate locally, never contact the remote |
| `--keep-existing-directory` | off | Reuse the output directory instead of deleting it |
| `--allow-future` | off | Accept an end date in the future |

## Activity model

Five phases ramp up over time. Within each phase the active-day probability is
also interpolated from its lower to its upper bound, so intensity grows *inside*
a phase rather than jumping between them.

| Phase | Period | Active days | Commits per active day |
| --- | --- | --- | --- |
| 1 — very light | 2024-12-21 → 2025-02-28 | 20–35 % | 1–3, rarely 4 |
| 2 — light/medium | 2025-03-01 → 2025-05-31 | 35–55 % | 1–5, some 6–8 |
| 3 — medium/strong | 2025-06-01 → 2025-09-30 | 60–75 % | 2–9, some 10–14 |
| 4 — strong | 2025-10-01 → 2026-02-28 | 75–88 % | 3–12, some 13–18 |
| 5 — very strong | 2026-03-01 → end | 85–95 % | 5–16, some 17–24, rarely up to 30 |

Randomness is deliberately not a uniform `randint`:

- **Tiered draws.** Each active day picks a tier first (calm / base / high /
  rare), then a count inside that tier with `random.triangular`, whose mode sits
  near the low end early on and drifts upward in later phases. Small counts stay
  common, medium counts become common with time, very large counts stay rare.
- **Streaks and gaps.** Active/idle days come from a two-state Markov chain
  whose stationary probability is the phase target and whose persistence
  (`streak_rho`) produces runs of active days and multi-day silences instead of
  independent coin flips.
- **Sprints.** Phases 4 and 5 occasionally open a 3–6 day burst of elevated
  volume.
- **Weekends.** Slightly fewer active days and slightly smaller counts — a
  slowdown, not a blackout. Sprints ease off on weekends too.
- **Calm and empty days.** Phase 5 keeps ~8 % of active days at 1–4 commits and
  still leaves days completely empty.

## Volume

The table above describes the *base* profile: roughly 3 000 commits over 20
months. `--target-commits` scales it to any total:

```bash
python3 generate.py --dry-run --end-date today --seed 42 --target-commits 100000
```

The multiplier is derived by pricing the base profile first, then applied to
every active day. **Which days are active never changes** — the calendar, the
streaks, the gaps and the weekend slowdown are identical at every scale, only
the per-day amplitude moves. Rounding is randomised and jittered by ±8 %, so a
scaled profile does not collapse onto a handful of exact multiples.

At 100 000 commits over 592 days the profile becomes ~242 commits per active
day, peaking at ~830. A single day is capped at `MAX_COMMITS_PER_DAY`
(20 000), since every commit needs a distinct second within its day.

Note that a contribution graph saturates its darkest shade at roughly 10–20
commits per day, so 100 000 commits and 3 000 commits produce a visually
similar graph; the difference shows up in the commit counter, not the squares.

### Backends

| Backend | Rate | Used when |
| --- | --- | --- |
| `porcelain` | ~45 commits/s | ≤ 5 000 commits (default) |
| `fast-import` | ~12 000 commits/s | > 5 000 commits (default) |

`porcelain` runs `git add` + `git commit` per commit — slow, but the code path
is obvious and every commit goes through normal git. `fast-import` streams the
whole history into a single `git fast-import` process, then `git reset --hard`
materialises the working tree. Measured: **100 016 commits in 8.3 s**, for a
36 MB `.git`, `git fsck` clean.

Identity and message payloads are length-prefixed in the stream, so nothing in
`--user-name` or a commit message can be interpreted as stream syntax;
`--user-name` additionally rejects `<`, `>` and newlines.

### The activity file

By default each commit **rewrites** `activity.jsonl` with its own single
record. This keeps the repository linear in the number of commits.

`--append-log` restores cumulative logging (every commit appends a line, so
each commit stores the whole file again). That is quadratic in time *and*
repository size — 100 000 commits would write about 500 GB — so it is capped
at 10 000 commits and rejected above that with an explicit error.

### Commit times

Timezone `Africa/Kigali` (UTC+02:00, no DST). Times are drawn from weighted
buckets: ~91 % between 08:00 and 23:30 (45 % of the total in the 18:00–23:30
evening window), ~7 % between 05:00 and 08:00, ~2 % between 00:00 and 03:00.
Commits within a day are unique to the second and sorted chronologically.

Each commit sets `GIT_AUTHOR_DATE` and `GIT_COMMITTER_DATE`, and passes
`--date` to `git commit` explicitly.

The last planned day is always forced active, so `HEAD` ends on the requested
`--end-date` and `git log -1 --format='%aI | %cI'` reports that final date.

## What the script does

1. Creates the working directory
2. `git init --initial-branch main`
3. Sets `user.name` / `user.email` **locally** (never globally)
4. Creates `activity.jsonl`
5. Writes one unique JSON record per commit (appends it with `--append-log`)
6. Commits it with a backdated timestamp and a varied message
7. Adds the `origin` remote
8. Pushes the branch

`activity.jsonl` lines look like:

```json
{"date": "2025-08-10T14:32:18+02:00", "sequence": 412, "day_sequence": 4, "id": "a1b2c3d4e5f60718"}
```

## Non-empty remote

Before pushing, the script runs `git ls-remote --heads` on the remote. If any
branch already exists it **refuses to push**, prints the branches it found, and
tells you to re-run with `--force`. With `--force` it explains what will be
replaced, fetches the remote tip, and pushes with
`--force-with-lease=<branch>:<sha>` when that ref is available (falling back to
`--force`, with a warning, when it is not).

## Safety

- Start date after end date is rejected.
- Future dates are rejected without `--allow-future`.
- An existing output directory is never deleted without `--force`.
- `git` presence is checked before any work starts.
- Repository URLs must match an `https://`, `ssh://`, `git://` or `user@host:path`
  pattern, so a value like `--upload-pack=…` cannot be smuggled into a git
  invocation. Branch names and emails are validated too.
- No `subprocess` call ever uses `shell=True`; every command is an argument
  list, and every one is checked (`check=True`, wrapped into a clear error).
- `Ctrl+C` exits cleanly with status 130.

## Tests

```bash
python3 -m unittest test_generate -v
```

71 tests, ~4 s. They cover date parsing and `today`, the intensity
progression, seed reproducibility, the absence of any git action under
`--dry-run`, timestamp ordering and uniqueness, per-phase commit ceilings, the
weekend slowdown, rejection of invalid dates, URLs and identities, refusal to
overwrite a directory without `--force`, scaling up to 100 000 commits, backend
selection, and two integration suites that run real git: the non-empty-remote
push guard (against a local bare repository) and a `fast-import` round trip.

## Removing the result

The history is a normal git history. To undo a push, delete the remote
repository or force-push the branch you actually want. Locally, delete the
output directory.
