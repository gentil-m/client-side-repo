#!/usr/bin/env python3
"""Generate a backdated git history with a progressive activity ramp.

The commits produced by this script are synthetic. They describe no real work
and must not be presented as evidence of professional activity. See README.md.

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import uuid
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Sequence

TIMEZONE_NAME = "Africa/Kigali"
ACTIVITY_FILE = "activity.jsonl"
DEFAULT_START = date(2024, 12, 21)

# Hard ceiling on a single run.
MAX_TOTAL_COMMITS = 5_000
# Above this many commits, `git commit` per commit is too slow and we switch
# to `git fast-import`. Below it, the plain porcelain path stays readable.
FAST_IMPORT_THRESHOLD = 1_000
# Cumulative logging rewrites the whole file on every commit, which is
# quadratic in both time and repository size.
APPEND_LOG_LIMIT = 10_000
# A day has 86400 seconds and every commit needs a distinct one.
MAX_COMMITS_PER_DAY = 20_000

COMMIT_MESSAGES = (
    "Update project activity",
    "Record development progress",
    "Update project metadata",
    "Save workspace changes",
    "Refresh development log",
    "Maintain project history",
    "Sync activity records",
    "Tidy up project notes",
)


def _load_timezone() -> tzinfo:
    """Africa/Kigali is a fixed UTC+02:00 zone; fall back if tzdata is absent."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(TIMEZONE_NAME)
    except Exception:  # pragma: no cover - only on systems without tzdata
        return timezone(timedelta(hours=2), "CAT")


TZ = _load_timezone()


class ValidationError(Exception):
    """Raised when user input or the environment is unusable."""


class GitError(Exception):
    """Raised when a git command fails."""


# --------------------------------------------------------------------------
# Activity model
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Phase:
    """One step of the activity ramp.

    `active_start`/`active_end` are interpolated across the phase so intensity
    grows inside a phase, not only between phases.
    """

    name: str
    start: date
    end: date | None  # None means "until the end of the schedule"
    active_start: float
    active_end: float
    base: tuple[int, int]
    mode_bias: float  # 0.0 => strongly skewed to small counts, 0.5 => centred
    high: tuple[int, int] | None = None
    high_prob: float = 0.0
    rare: tuple[int, int] | None = None
    rare_prob: float = 0.0
    calm: tuple[int, int] | None = None
    calm_prob: float = 0.0
    streak_rho: float = 0.30  # persistence: creates streaks and multi-day gaps
    weekend_active_factor: float = 1.0
    weekend_volume_factor: float = 1.0
    sprint_prob: float = 0.0
    sprint_length: tuple[int, int] = (3, 6)
    sprint_high_prob: float = 0.0

    @property
    def hard_max(self) -> int:
        ceilings = [self.base[1]]
        if self.high:
            ceilings.append(self.high[1])
        if self.rare:
            ceilings.append(self.rare[1])
        return max(ceilings)

    def contains(self, day: date) -> bool:
        return day >= self.start and (self.end is None or day <= self.end)


PHASES: tuple[Phase, ...] = (
    Phase(
        name="phase-1-very-light",
        start=date(2024, 12, 21),
        end=date(2025, 2, 28),
        active_start=0.22,
        active_end=0.38,
        base=(1, 3),
        mode_bias=0.0,
        high=(4, 4),
        high_prob=0.05,
        streak_rho=0.32,
        weekend_active_factor=0.85,
        weekend_volume_factor=0.85,
    ),
    Phase(
        name="phase-2-light-medium",
        start=date(2025, 3, 1),
        end=date(2025, 5, 31),
        active_start=0.38,
        active_end=0.58,
        base=(1, 5),
        mode_bias=0.15,
        high=(6, 8),
        high_prob=0.10,
        streak_rho=0.35,
        weekend_active_factor=0.85,
        weekend_volume_factor=0.85,
    ),
    Phase(
        name="phase-3-medium-strong",
        start=date(2025, 6, 1),
        end=date(2025, 9, 30),
        active_start=0.63,
        active_end=0.79,
        base=(2, 9),
        mode_bias=0.28,
        high=(10, 14),
        high_prob=0.14,
        streak_rho=0.30,
        weekend_active_factor=0.83,
        weekend_volume_factor=0.78,
    ),
    Phase(
        name="phase-4-strong",
        start=date(2025, 10, 1),
        end=date(2026, 2, 28),
        active_start=0.77,
        active_end=0.90,
        base=(3, 12),
        mode_bias=0.32,
        high=(13, 18),
        high_prob=0.13,
        streak_rho=0.28,
        weekend_active_factor=0.85,
        weekend_volume_factor=0.82,
        sprint_prob=0.030,
        sprint_length=(3, 6),
        sprint_high_prob=0.55,
    ),
    Phase(
        name="phase-5-very-strong",
        start=date(2026, 3, 1),
        end=None,
        active_start=0.88,
        active_end=0.97,
        base=(5, 16),
        mode_bias=0.38,
        high=(17, 24),
        high_prob=0.14,
        rare=(25, 30),
        rare_prob=0.015,
        calm=(1, 4),
        calm_prob=0.08,
        streak_rho=0.25,
        weekend_active_factor=0.90,
        weekend_volume_factor=0.85,
        sprint_prob=0.025,
        sprint_length=(3, 6),
        sprint_high_prob=0.55,
    ),
)

# Weighted time-of-day buckets: 91% of commits land between 08:00 and 23:30,
# 45% of them in the evening, a few early, very few after midnight.
HOUR_BUCKETS: tuple[tuple[tuple[int, int], tuple[int, int], float], ...] = (
    ((0, 0), (2, 59), 0.02),
    ((5, 0), (7, 59), 0.07),
    ((8, 0), (12, 29), 0.22),
    ((12, 30), (17, 59), 0.24),
    ((18, 0), (23, 30), 0.45),
)


@dataclass(frozen=True)
class DayPlan:
    day: date
    commits: int
    phase: str
    sprint: bool

    @property
    def active(self) -> bool:
        return self.commits > 0


@dataclass(frozen=True)
class CommitPlan:
    timestamp: datetime
    sequence: int
    day_sequence: int
    message: str
    identifier: str


@dataclass(frozen=True)
class Plan:
    start: date
    end: date
    days: tuple[DayPlan, ...]
    commits: tuple[CommitPlan, ...]

    @property
    def active_days(self) -> tuple[DayPlan, ...]:
        return tuple(day for day in self.days if day.active)


def phase_for(day: date) -> Phase:
    for phase in PHASES:
        if phase.contains(day):
            return phase
    return PHASES[0] if day < PHASES[0].start else PHASES[-1]


def _triangular_int(rng: random.Random, low: int, high: int, mode_bias: float) -> int:
    """Draw an integer in [low, high], skewed towards `low` when bias is small."""
    if high <= low:
        return low
    mode = low + (high - low) * mode_bias
    value = rng.triangular(low, high + 1.0, mode)
    return min(high, max(low, int(value)))


def _phase_progress(phase: Phase, day: date, horizon: date) -> float:
    end = phase.end or horizon
    span = (end - phase.start).days
    if span <= 0:
        return 1.0
    return min(1.0, max(0.0, (day - phase.start).days / span))


def active_probability(
    rng: random.Random, phase: Phase, day: date, horizon: date, previous_active: bool
) -> float:
    """Chance that `day` is active, given yesterday's state.

    The two-state blend keeps `target` as the stationary probability while
    `streak_rho` adds clustering: streaks of active days and multi-day gaps.
    The weekend factor is applied last, otherwise the blend damps it away.
    """
    progress = _phase_progress(phase, day, horizon)
    target = phase.active_start + (phase.active_end - phase.active_start) * progress
    target = min(0.98, max(0.02, target + rng.uniform(-0.02, 0.02)))

    rho = phase.streak_rho
    chance = target + (1.0 - target) * rho if previous_active else target * (1.0 - rho)
    if day.weekday() >= 5:
        chance *= phase.weekend_active_factor
    return min(0.98, max(0.01, chance))


def sample_daily_commits(
    rng: random.Random, phase: Phase, is_weekend: bool, in_sprint: bool
) -> int:
    """Pick a commit count from tiered, weighted distributions (never uniform)."""
    roll = rng.random()
    threshold = 0.0

    if phase.calm and not in_sprint:
        threshold += phase.calm_prob
        if roll < threshold:
            return _triangular_int(rng, phase.calm[0], phase.calm[1], 0.35)

    if phase.rare:
        threshold += phase.rare_prob
        if roll < threshold:
            # Peak days keep their full size, weekend or not.
            return _triangular_int(rng, phase.rare[0], phase.rare[1], 0.0)

    high_prob = phase.sprint_high_prob if in_sprint else phase.high_prob
    if phase.high:
        threshold += high_prob
        if roll < threshold:
            count = _triangular_int(rng, phase.high[0], phase.high[1], 0.25)
        else:
            count = _triangular_int(rng, phase.base[0], phase.base[1], phase.mode_bias)
    else:
        count = _triangular_int(rng, phase.base[0], phase.base[1], phase.mode_bias)

    if is_weekend:
        count = max(1, round(count * phase.weekend_volume_factor))
    return min(count, phase.hard_max)


def build_day_plans(rng: random.Random, start: date, end: date) -> tuple[DayPlan, ...]:
    """Two-state Markov chain over active/idle days, plus occasional sprints."""
    days: list[DayPlan] = []
    previous_active = False
    sprint_left = 0
    day = start

    while day <= end:
        phase = phase_for(day)
        is_weekend = day.weekday() >= 5

        if sprint_left > 0:
            sprint_left -= 1
            in_sprint = True
        elif phase.sprint_prob and rng.random() < phase.sprint_prob:
            sprint_left = rng.randint(*phase.sprint_length) - 1
            in_sprint = True
        else:
            in_sprint = False

        if in_sprint:
            # A crunch stretch still eases off on weekends.
            is_active = not is_weekend or rng.random() < phase.weekend_active_factor
        else:
            is_active = rng.random() < active_probability(
                rng, phase, day, end, previous_active
            )

        commits = (
            sample_daily_commits(rng, phase, is_weekend, in_sprint) if is_active else 0
        )
        days.append(DayPlan(day=day, commits=commits, phase=phase.name, sprint=in_sprint))
        previous_active = commits > 0
        day += timedelta(days=1)

    return tuple(days)


def ensure_last_day_active(rng: random.Random, days: tuple[DayPlan, ...]) -> tuple[DayPlan, ...]:
    """Guarantee that the newest commit lands on the requested end date."""
    if not days or days[-1].active:
        return days

    last = days[-1]
    phase = phase_for(last.day)
    commits = sample_daily_commits(rng, phase, last.day.weekday() >= 5, last.sprint)
    updated = list(days)
    updated[-1] = replace(last, commits=max(1, commits))
    return tuple(updated)


def _sample_second_of_day(rng: random.Random) -> int:
    bucket = rng.choices(HOUR_BUCKETS, weights=[b[2] for b in HOUR_BUCKETS], k=1)[0]
    (lo_h, lo_m), (hi_h, hi_m), _ = bucket
    low = lo_h * 3600 + lo_m * 60
    high = hi_h * 3600 + hi_m * 60 + 59
    return rng.randint(low, high)


def build_day_times(rng: random.Random, day: date, count: int) -> list[datetime]:
    """Distinct, chronologically sorted timestamps for one day."""
    seconds: set[int] = set()
    for _ in range(count):
        second = _sample_second_of_day(rng)
        for _attempt in range(16):
            if second not in seconds:
                break
            second = _sample_second_of_day(rng)
        while second in seconds:  # deterministic last resort
            second = (second + 1) % 86400
        seconds.add(second)

    midnight = datetime.combine(day, time.min, tzinfo=TZ)
    return [midnight + timedelta(seconds=s) for s in sorted(seconds)]


def scale_day_plans(
    rng: random.Random, days: tuple[DayPlan, ...], scale: float
) -> tuple[DayPlan, ...]:
    """Multiply every active day, keeping the shape of the ramp.

    Which days are active never changes, so the calendar (streaks, gaps,
    weekends) is identical at every scale. Rounding is randomised and jittered
    so a scaled profile does not collapse onto a handful of exact multiples.
    """
    if scale == 1.0:
        return days

    scaled: list[DayPlan] = []
    for day in days:
        if not day.active:
            scaled.append(day)
            continue
        target = day.commits * scale * rng.uniform(0.92, 1.08)
        floor = int(target)
        count = floor + (1 if rng.random() < target - floor else 0)
        scaled.append(replace(day, commits=max(1, min(count, MAX_COMMITS_PER_DAY))))
    return tuple(scaled)


def resolve_scale(
    start: date, end: date, seed: int | None, target_commits: int | None, scale: float
) -> float:
    """Turn `--target-commits` into a multiplier by pricing the base profile."""
    if target_commits is None:
        return scale
    base = build_day_plans(random.Random(seed), start, end)
    total = sum(day.commits for day in base)
    if total == 0:
        raise ValidationError("the base profile produced no commits; widen the period")
    return target_commits / total


def assert_strictly_increasing(commits: Sequence[CommitPlan]) -> None:
    """Abort unless every commit is strictly later than the one before it.

    Commits are emitted in this order and each one becomes the parent of the
    next, so this is what keeps a parent from ever being newer than its child.
    """
    previous: CommitPlan | None = None
    for commit in commits:
        if previous is not None and commit.timestamp <= previous.timestamp:
            raise ValidationError(
                f"non-monotonic history: commit #{commit.sequence} at "
                f"{commit.timestamp.isoformat()} is not strictly after commit "
                f"#{previous.sequence} at {previous.timestamp.isoformat()}"
            )
        previous = commit


def enforce_commit_limit(total: int) -> None:
    if total > MAX_TOTAL_COMMITS:
        raise ValidationError(
            f"the plan contains {total} commits, above the hard limit of "
            f"{MAX_TOTAL_COMMITS}. Lower --target-commits/--scale or shorten the period."
        )


def build_plan(start: date, end: date, seed: int | None, scale: float = 1.0) -> Plan:
    rng = random.Random(seed)
    days = ensure_last_day_active(rng, scale_day_plans(rng, build_day_plans(rng, start, end), scale))

    commits: list[CommitPlan] = []
    sequence = 0
    last_message: str | None = None

    for day_plan in days:
        for index, stamp in enumerate(build_day_times(rng, day_plan.day, day_plan.commits), 1):
            message = rng.choice(COMMIT_MESSAGES)
            while message == last_message and len(COMMIT_MESSAGES) > 1:
                message = rng.choice(COMMIT_MESSAGES)
            last_message = message
            sequence += 1
            commits.append(
                CommitPlan(
                    timestamp=stamp,
                    sequence=sequence,
                    day_sequence=index,
                    message=message,
                    identifier=uuid.UUID(int=rng.getrandbits(128), version=4).hex[:16],
                )
            )

    assert_strictly_increasing(commits)
    return Plan(start=start, end=end, days=days, commits=tuple(commits))


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


@dataclass
class MonthStats:
    active_days: int = 0
    commits: int = 0


def monthly_stats(plan: Plan) -> dict[str, MonthStats]:
    stats: dict[str, MonthStats] = {}
    for day in plan.days:
        key = day.day.strftime("%Y-%m")
        entry = stats.setdefault(key, MonthStats())
        if day.active:
            entry.active_days += 1
            entry.commits += day.commits
    return stats


def _intensity_bar(value: int, peak: int, width: int = 32) -> str:
    if peak <= 0:
        return ""
    filled = max(1, round(value / peak * width)) if value else 0
    return "#" * filled


def print_dry_run_report(plan: Plan, scale: float = 1.0, backend: str = "porcelain") -> None:
    active = plan.active_days
    counts = [day.commits for day in active]
    total = sum(counts)

    print("=" * 64)
    print("DRY RUN - nothing is created, committed or pushed")
    print("=" * 64)
    print(f"Period            : {plan.start.isoformat()} -> {plan.end.isoformat()}")
    print(f"Days covered      : {len(plan.days)}")
    print(f"Active days       : {len(active)} ({len(active) / len(plan.days):.1%})")
    print(f"Empty days        : {len(plan.days) - len(active)}")
    print(f"Total commits     : {total}")
    print(f"Scale             : x{scale:.2f}")
    print(f"Backend           : {backend}")
    print(f"Estimated runtime : {estimate_runtime_seconds(total, backend) / 60:.1f} min")
    if counts:
        print(f"Commits/active day: min {min(counts)}, max {max(counts)}, avg {total / len(counts):.2f}")

    print("\nMonthly summary")
    print("-" * 64)
    stats = monthly_stats(plan)
    peak = max((entry.commits for entry in stats.values()), default=0)
    for month, entry in stats.items():
        line = f"{month}: {entry.active_days} active days, {entry.commits} commits"
        print(f"{line:<44}{_intensity_bar(entry.commits, peak)}")

    print("\nPer-phase intensity")
    print("-" * 64)
    per_phase: dict[str, list[int]] = {}
    for day in plan.days:
        per_phase.setdefault(day.phase, []).append(day.commits)
    for name, values in per_phase.items():
        act = [v for v in values if v]
        ratio = len(act) / len(values) if values else 0.0
        avg = sum(act) / len(act) if act else 0.0
        print(
            f"{name:<22} {len(values):>4}d  active {ratio:>5.1%}  "
            f"avg {avg:>5.2f}  max {max(values, default=0):>3}  total {sum(values):>5}"
        )

    print("\nSample of selected days (first 12 active)")
    print("-" * 64)
    for day in active[:12]:
        flag = " [sprint]" if day.sprint else ""
        print(f"  {day.day.isoformat()} ({day.day.strftime('%a')}): {day.commits:>2} commits{flag}")
    if len(active) > 24:
        print("  ...")
    print("Sample of selected days (last 12 active)")
    for day in active[-12:]:
        flag = " [sprint]" if day.sprint else ""
        print(f"  {day.day.isoformat()} ({day.day.strftime('%a')}): {day.commits:>2} commits{flag}")

    if plan.commits:
        print("\nSample of commit timestamps (first day with commits)")
        print("-" * 64)
        first_day = active[0].day
        for commit in plan.commits:
            if commit.timestamp.date() != first_day:
                break
            print(f"  {commit.timestamp.isoformat()}  {commit.message}")

    print("\nHours distribution")
    print("-" * 64)
    hours = Counter(commit.timestamp.hour for commit in plan.commits)
    peak_hour = max(hours.values(), default=0)
    for hour in range(24):
        count = hours.get(hour, 0)
        print(f"  {hour:02d}h {count:>5} {_intensity_bar(count, peak_hour, 28)}")


def print_final_report(
    plan: Plan,
    args: argparse.Namespace,
    repo_dir: Path,
    push_command: list[str] | None,
    warnings: list[str],
    head_line: str = "",
) -> None:
    active = plan.active_days
    print("\n" + "=" * 64)
    print("GENERATION COMPLETE")
    print("=" * 64)
    print(f"Commits created   : {len(plan.commits)}")
    print(f"Backend           : {args.backend}")
    print(f"Active days       : {len(active)} / {len(plan.days)}")
    print(f"Period covered    : {plan.start.isoformat()} -> {plan.end.isoformat()}")
    print(f"Oldest commit     : {plan.commits[0].timestamp.isoformat()}")
    print(f"Newest commit     : {plan.commits[-1].timestamp.isoformat()}")
    if head_line:
        print(f"HEAD %aI | %cI    : {head_line}")
    print(f"Git user name     : {args.user_name}")
    print(f"Git user email    : {args.user_email}")
    print(f"Branch            : {args.branch}")
    print(f"Repository URL    : {args.repository}")
    print(f"Local directory   : {repo_dir}")
    print(f"Timezone          : {TIMEZONE_NAME} (UTC+02:00)")
    if push_command:
        print(f"Push command used : {' '.join(push_command)}")
    else:
        print("Push command used : none (nothing was pushed)")
    if warnings:
        print("\nWarnings:")
        for warning in warnings:
            print(f"  - {warning}")
    else:
        print("\nWarnings: none")


# --------------------------------------------------------------------------
# Git plumbing
# --------------------------------------------------------------------------


def run_git(
    args: Sequence[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    """Run a git command. Never uses a shell, so arguments cannot be injected."""
    command = ["git", *args]
    try:
        result = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            env=env,
            check=check,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise GitError("git executable not found in PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git command timed out: {' '.join(command)}") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise GitError(f"git command failed: {' '.join(command)}\n{detail}") from exc
    return result


def ensure_git_available() -> str:
    if shutil.which("git") is None:
        raise ValidationError("git is not installed or not in PATH")
    return run_git(["--version"]).stdout.strip()


def remote_head_branches(url: str, timeout: int = 60) -> tuple[list[str] | None, str | None]:
    """Return remote branch names, or (None, error) when the remote is unreachable."""
    result = run_git(["ls-remote", "--heads", url], check=False, timeout=timeout)
    if result.returncode != 0:
        return None, (result.stderr or result.stdout or "unknown error").strip()
    branches = [
        line.split("\t")[1].removeprefix("refs/heads/")
        for line in result.stdout.splitlines()
        if "\t" in line
    ]
    return branches, None


def init_repository(repo_dir: Path, args: argparse.Namespace) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    if not (repo_dir / ".git").exists():
        run_git(["init", "--initial-branch", args.branch], cwd=repo_dir)
    else:
        run_git(["checkout", "-B", args.branch], cwd=repo_dir)
    run_git(["config", "user.name", args.user_name], cwd=repo_dir)
    run_git(["config", "user.email", args.user_email], cwd=repo_dir)
    run_git(["config", "commit.gpgsign", "false"], cwd=repo_dir)
    (repo_dir / ACTIVITY_FILE).touch()


def activity_line(commit: CommitPlan) -> str:
    record = {
        "date": commit.timestamp.isoformat(),
        "sequence": commit.sequence,
        "day_sequence": commit.day_sequence,
        "id": commit.identifier,
    }
    return json.dumps(record, ensure_ascii=False) + "\n"


def write_commits_porcelain(repo_dir: Path, plan: Plan, append_log: bool) -> None:
    """One `git add` + `git commit` per commit: readable, but ~50 commits/s."""
    activity_path = repo_dir / ACTIVITY_FILE
    base_env = os.environ.copy()
    total = len(plan.commits)
    mode = "a" if append_log else "w"

    for commit in plan.commits:
        stamp = commit.timestamp.isoformat()
        with activity_path.open(mode, encoding="utf-8") as handle:
            handle.write(activity_line(commit))

        env = base_env.copy()
        env["GIT_AUTHOR_DATE"] = stamp
        env["GIT_COMMITTER_DATE"] = stamp
        run_git(["add", "--", ACTIVITY_FILE], cwd=repo_dir, env=env)
        run_git(
            ["commit", "--quiet", "--date", stamp, "--message", commit.message],
            cwd=repo_dir,
            env=env,
        )

        if commit.sequence % 200 == 0 or commit.sequence == total:
            print(f"  committed {commit.sequence}/{total}", flush=True)


def _fast_import_data(payload: bytes) -> bytes:
    """Length-prefixed block: fast-import never parses the payload."""
    return b"data %d\n" % len(payload) + payload + b"\n"


def _fast_import_identity(name: str, email: str) -> bytes:
    return f"{name} <{email}>".encode()


def _fast_import_timestamp(moment: datetime) -> bytes:
    offset = moment.utcoffset() or timedelta(0)
    total = int(offset.total_seconds())
    sign = "+" if total >= 0 else "-"
    hours, minutes = divmod(abs(total) // 60, 60)
    return f"{int(moment.timestamp())} {sign}{hours:02d}{minutes:02d}".encode()


def fast_import_stream(plan: Plan, name: str, email: str, branch: str, append_log: bool):
    """Yield a `git fast-import` stream, one chunk per commit.

    fast-import takes the current branch tip as the parent of each new commit,
    so emitting commits in order is enough to build a linear history.
    """
    identity = _fast_import_identity(name, email)
    ref = f"refs/heads/{branch}".encode()
    accumulated: list[str] = []

    for commit in plan.commits:
        line = activity_line(commit)
        if append_log:
            accumulated.append(line)
            content = "".join(accumulated).encode()
        else:
            content = line.encode()

        stamp = _fast_import_timestamp(commit.timestamp)
        yield b"".join(
            (
                b"commit ", ref, b"\n",
                b"mark :", str(commit.sequence).encode(), b"\n",
                b"author ", identity, b" ", stamp, b"\n",
                b"committer ", identity, b" ", stamp, b"\n",
                _fast_import_data(commit.message.encode()),
                b"M 100644 inline ", ACTIVITY_FILE.encode(), b"\n",
                _fast_import_data(content),
                b"\n",
            )
        )
    yield b"done\n"


def write_commits_fast_import(
    repo_dir: Path, plan: Plan, args: argparse.Namespace
) -> None:
    """Stream the whole history into git in one process: ~10k commits/s."""
    total = len(plan.commits)
    process = subprocess.Popen(
        ["git", "fast-import", "--quiet", "--done"],
        cwd=str(repo_dir),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    assert process.stdin is not None and process.stderr is not None

    written = 0
    try:
        stream = fast_import_stream(
            plan, args.user_name, args.user_email, args.branch, args.append_log
        )
        for chunk in stream:
            process.stdin.write(chunk)
            written += 1
            if written % 5000 == 0:
                print(f"  streamed {written}/{total}", flush=True)
    except BrokenPipeError:
        pass  # git died early; its stderr below explains why
    finally:
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass

    # stdin is closed, so git is finishing: draining stderr cannot deadlock.
    stderr = process.stderr.read()
    process.stderr.close()
    if process.wait() != 0:
        raise GitError(
            "git fast-import failed:\n" + stderr.decode("utf-8", "replace").strip()
        )

    print(f"  streamed {total}/{total}", flush=True)
    run_git(["reset", "--hard", args.branch], cwd=repo_dir, timeout=600)


def write_commits(repo_dir: Path, plan: Plan, args: argparse.Namespace) -> None:
    if args.backend == "fast-import":
        write_commits_fast_import(repo_dir, plan, args)
    else:
        write_commits_porcelain(repo_dir, plan, args.append_log)


@dataclass(frozen=True)
class HistoryEntry:
    sha: str
    parents: tuple[str, ...]
    author_ts: int
    committer_ts: int


def read_history(repo_dir: Path, branch: str) -> list[HistoryEntry]:
    """Every commit of `branch`, oldest first, straight from git."""
    result = run_git(
        ["log", "--reverse", "--format=%H|%P|%at|%ct", branch], cwd=repo_dir, timeout=600
    )
    entries: list[HistoryEntry] = []
    for line in result.stdout.splitlines():
        sha, parents, author_ts, committer_ts = line.split("|")
        entries.append(
            HistoryEntry(
                sha=sha,
                parents=tuple(parents.split()) if parents else (),
                author_ts=int(author_ts),
                committer_ts=int(committer_ts),
            )
        )
    return entries


def verify_chain(entries: Sequence[HistoryEntry]) -> None:
    """Strict monotonicity, equal author/committer dates, linear parentage.

    `entries` must be ordered oldest first.
    """
    previous: HistoryEntry | None = None
    for entry in entries:
        if entry.author_ts != entry.committer_ts:
            raise GitError(
                f"commit {entry.sha[:12]} has author date {entry.author_ts} but "
                f"committer date {entry.committer_ts}"
            )
        if previous is None:
            if entry.parents:
                raise GitError(f"the root commit {entry.sha[:12]} has parents")
        else:
            if entry.author_ts <= previous.author_ts:
                raise GitError(
                    f"commit {entry.sha[:12]} ({entry.author_ts}) is not strictly "
                    f"after its parent {previous.sha[:12]} ({previous.author_ts})"
                )
            if entry.parents != (previous.sha,):
                raise GitError(
                    f"commit {entry.sha[:12]} does not descend linearly from "
                    f"{previous.sha[:12]} (parents: {entry.parents})"
                )
        previous = entry


def verify_history(repo_dir: Path, plan: Plan, branch: str) -> None:
    """Check the written history before anything leaves the machine."""
    entries = read_history(repo_dir, branch)

    if len(entries) != len(plan.commits):
        raise GitError(
            f"history holds {len(entries)} commits but the plan had {len(plan.commits)}"
        )

    verify_chain(entries)

    for entry, commit in zip(entries, plan.commits):
        expected = int(commit.timestamp.timestamp())
        if entry.author_ts != expected:
            raise GitError(
                f"commit {entry.sha[:12]} is dated {entry.author_ts}, the plan said "
                f"{expected}"
            )

    head = run_git(["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    if head != entries[-1].sha:
        raise GitError(f"HEAD is {head[:12]}, not the newest commit {entries[-1].sha[:12]}")


def head_dates(repo_dir: Path) -> str:
    return run_git(
        ["log", "-1", "--format=%aI | %cI"], cwd=repo_dir
    ).stdout.strip()


def configure_remote(repo_dir: Path, url: str) -> None:
    existing = run_git(["remote"], cwd=repo_dir).stdout.split()
    if "origin" in existing:
        run_git(["remote", "set-url", "origin", url], cwd=repo_dir)
    else:
        run_git(["remote", "add", "origin", url], cwd=repo_dir)


def push_branch(
    repo_dir: Path,
    branch: str,
    remote_branches: list[str] | None,
    force: bool,
    warnings: list[str],
) -> list[str] | None:
    remote_is_empty = remote_branches is not None and not remote_branches

    if remote_branches is None:
        warnings.append("Remote state unknown; pushed without an emptiness check.")

    if remote_branches and not force:
        warnings.append(
            f"Remote already has branches ({', '.join(sorted(remote_branches))}); "
            "push skipped. Re-run with --force to replace the remote history."
        )
        print(
            "\nRefusing to push: the remote repository is not empty.\n"
            f"  Existing remote branches: {', '.join(sorted(remote_branches))}\n"
            "  Re-run with --force to overwrite the remote branch."
        )
        return None

    args = ["push"]
    if remote_branches and force:
        print(
            "\nWARNING: forcing the push will REPLACE the remote branch "
            f"'{branch}' and every commit it currently points to.\n"
            f"  Remote branches present: {', '.join(sorted(remote_branches))}"
        )
        lease = _lease_argument(repo_dir, branch)
        args.append(lease or "--force")
        if lease is None:
            warnings.append("--force-with-lease unavailable (no remote ref fetched); used --force.")
    elif remote_is_empty:
        args.append("--set-upstream")

    args += ["origin", f"{branch}:{branch}"]
    run_git(args, cwd=repo_dir, timeout=1800)
    return ["git", *args]


def _lease_argument(repo_dir: Path, branch: str) -> str | None:
    """--force-with-lease needs the remote tip, so fetch it first."""
    fetched = run_git(
        ["fetch", "--quiet", "origin", branch], cwd=repo_dir, check=False, timeout=600
    )
    if fetched.returncode != 0:
        return None
    resolved = run_git(
        ["rev-parse", "--verify", "--quiet", "FETCH_HEAD"], cwd=repo_dir, check=False
    )
    sha = resolved.stdout.strip()
    return f"--force-with-lease={branch}:{sha}" if sha else None


# --------------------------------------------------------------------------
# CLI and validation
# --------------------------------------------------------------------------

URL_RE = re.compile(r"^(?:https?|git|ssh)://[\w.\-]+(?::\d+)?/[\w.\-/~%+]+$")
SCP_RE = re.compile(r"^[\w.\-]+@[\w.\-]+:[\w.\-/~%+]+$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]*$")


def today() -> date:
    return datetime.now(TZ).date()


def parse_date(value: str) -> date:
    text = value.strip().lower()
    if text == "today":
        return today()
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid date {value!r}: use YYYY-MM-DD or 'today'"
        ) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="generate.py",
        description="Generate a backdated git history with a progressive activity ramp. "
        "The commits are synthetic and must not be presented as real work.",
    )
    parser.add_argument("--start-date", type=parse_date, default=DEFAULT_START)
    parser.add_argument("--end-date", type=parse_date, default=None, help="date or 'today'")
    parser.add_argument("--repository", help="remote URL (required unless --dry-run)")
    parser.add_argument("--user-name", help="git user.name (required unless --dry-run)")
    parser.add_argument("--user-email", help="git user.email (required unless --dry-run)")
    parser.add_argument("--seed", type=int, default=None, help="reproducible generation")
    parser.add_argument(
        "--target-commits",
        type=int,
        default=None,
        help="scale the whole profile so the total lands near this number (e.g. 100000)",
    )
    parser.add_argument(
        "--scale",
        type=float,
        default=1.0,
        help="manual multiplier applied to every active day (ignored with --target-commits)",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "porcelain", "fast-import"),
        default="auto",
        help=f"auto switches to fast-import above {FAST_IMPORT_THRESHOLD} commits",
    )
    parser.add_argument(
        "--append-log",
        action="store_true",
        help=f"accumulate every record in {ACTIVITY_FILE} instead of rewriting it "
        f"(quadratic; capped at {APPEND_LOG_LIMIT} commits)",
    )
    parser.add_argument("--branch", default="main")
    parser.add_argument("--output-directory", type=Path, default=Path("generated-activity"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true", help="allow deleting the output directory and force-pushing")
    parser.add_argument("--no-push", action="store_true")
    parser.add_argument("--keep-existing-directory", action="store_true")
    parser.add_argument("--allow-future", action="store_true")
    return parser


def validate(args: argparse.Namespace) -> list[str]:
    warnings: list[str] = []

    if args.end_date is None:
        args.end_date = today()
    if args.start_date > args.end_date:
        raise ValidationError(
            f"start date {args.start_date} is after end date {args.end_date}"
        )

    now = today()
    if args.end_date > now and not args.allow_future:
        raise ValidationError(
            f"end date {args.end_date} is in the future; pass --allow-future to accept it"
        )
    if args.start_date > now and not args.allow_future:
        raise ValidationError(
            f"start date {args.start_date} is in the future; pass --allow-future to accept it"
        )
    if args.end_date > now:
        warnings.append("End date is in the future (--allow-future).")

    if not BRANCH_RE.match(args.branch):
        raise ValidationError(f"invalid branch name: {args.branch!r}")

    if args.target_commits is not None and args.target_commits < 1:
        raise ValidationError("--target-commits must be at least 1")
    if args.scale <= 0:
        raise ValidationError("--scale must be greater than 0")
    if args.target_commits is not None and args.scale != 1.0:
        warnings.append("--scale is ignored because --target-commits was given.")

    if args.dry_run:
        return warnings

    for name, value in (("--repository", args.repository), ("--user-name", args.user_name), ("--user-email", args.user_email)):
        if not value or not value.strip():
            raise ValidationError(f"{name} is required (and must not be empty) unless --dry-run is used")

    if not EMAIL_RE.match(args.user_email.strip()):
        raise ValidationError(f"invalid email address: {args.user_email!r}")
    args.user_email = args.user_email.strip()

    # The fast-import identity line is `name <email> <ts> <tz>`: these
    # characters would break out of it.
    args.user_name = args.user_name.strip()
    if any(char in args.user_name for char in "<>\n\r"):
        raise ValidationError("--user-name must not contain '<', '>' or newlines")

    url = args.repository.strip()
    if not (URL_RE.match(url) or SCP_RE.match(url)):
        raise ValidationError(
            f"repository URL does not look valid: {url!r}\n"
            "expected e.g. https://github.com/USER/REPO.git or git@github.com:USER/REPO.git"
        )
    args.repository = url

    if args.seed is None:
        warnings.append("No --seed given; this run is not reproducible.")
    return warnings


def resolve_backend(args: argparse.Namespace, total_commits: int) -> list[str]:
    """Pick the commit backend and reject combinations that cannot scale."""
    warnings: list[str] = []

    if args.backend == "auto":
        args.backend = (
            "fast-import" if total_commits > FAST_IMPORT_THRESHOLD else "porcelain"
        )

    if args.append_log and total_commits > APPEND_LOG_LIMIT:
        raise ValidationError(
            f"--append-log rewrites {ACTIVITY_FILE} on every commit, so {total_commits} "
            f"commits would produce roughly {total_commits ** 2 * 100 // 2 // 1_000_000_000} GB "
            f"of data. Drop --append-log (each commit then rewrites the file with its own "
            f"record), or stay under {APPEND_LOG_LIMIT} commits."
        )

    if args.backend == "porcelain" and total_commits > FAST_IMPORT_THRESHOLD:
        warnings.append(
            f"--backend porcelain with {total_commits} commits: expect roughly "
            f"{total_commits // 50 // 60} minutes. --backend fast-import is far faster."
        )
    return warnings


def estimate_runtime_seconds(total_commits: int, backend: str) -> float:
    rate = 8000.0 if backend == "fast-import" else 45.0
    return total_commits / rate


def prepare_output_directory(path: Path, force: bool, keep_existing: bool) -> None:
    if not path.exists():
        return
    if keep_existing:
        if not path.is_dir():
            raise ValidationError(f"{path} exists and is not a directory")
        return
    if not force:
        raise ValidationError(
            f"output directory {path} already exists; pass --force to delete it "
            "or --keep-existing-directory to reuse it"
        )
    if not path.is_dir():
        raise ValidationError(f"{path} exists and is not a directory")
    print(f"Removing existing directory {path} (--force)")
    shutil.rmtree(path)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        warnings = validate(args)
    except ValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        scale = resolve_scale(
            args.start_date, args.end_date, args.seed, args.target_commits, args.scale
        )
        plan = build_plan(args.start_date, args.end_date, args.seed, scale)
        enforce_commit_limit(len(plan.commits))
        warnings += resolve_backend(args, len(plan.commits))
    except ValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        print_dry_run_report(plan, scale, args.backend)
        print("\nDry run: no directory, repository, commit or push was created.")
        return 0

    if not plan.commits:
        print("error: the plan contains no commits; nothing to do", file=sys.stderr)
        return 1

    try:
        version = ensure_git_available()
        print(f"Using {version}")

        repo_dir = args.output_directory.expanduser().resolve()
        prepare_output_directory(repo_dir, args.force, args.keep_existing_directory)

        remote_branches: list[str] | None = None
        if not args.no_push:
            print(f"Checking remote {args.repository} ...")
            remote_branches, error = remote_head_branches(args.repository)
            if error:
                warnings.append(f"Could not read the remote: {error}")
                print(f"warning: could not read the remote: {error}")
            elif remote_branches:
                print(f"Remote is NOT empty: {', '.join(sorted(remote_branches))}")
            else:
                print("Remote is empty.")

        print(f"Creating repository in {repo_dir}")
        init_repository(repo_dir, args)
        eta = estimate_runtime_seconds(len(plan.commits), args.backend)
        print(
            f"Writing {len(plan.commits)} commits across {len(plan.active_days)} "
            f"active days via {args.backend} (~{eta / 60:.1f} min) ..."
        )
        write_commits(repo_dir, plan, args)

        print("Verifying the written history ...")
        verify_history(repo_dir, plan, args.branch)
        print(f"  chronology OK, HEAD dates: {head_dates(repo_dir)}")

        configure_remote(repo_dir, args.repository)

        push_command: list[str] | None = None
        if args.no_push:
            warnings.append("Push skipped (--no-push).")
            print("\nSkipping push (--no-push).")
        else:
            push_command = push_branch(
                repo_dir, args.branch, remote_branches, args.force, warnings
            )
    except (ValidationError, GitError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print_final_report(plan, args, repo_dir, push_command, warnings, head_dates(repo_dir))
    print(
        "\nNote: these commits are synthetic. Do not present the resulting "
        "contribution graph as proof of real professional activity."
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted by user.", file=sys.stderr)
        sys.exit(130)
