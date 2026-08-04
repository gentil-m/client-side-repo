#!/usr/bin/env python3
"""Unit tests for generate.py (standard library unittest only)."""

from __future__ import annotations

import argparse
import functools
import io
import random
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import generate


FULL_START = date(2024, 12, 21)
FULL_END = date(2026, 8, 4)


def phase_groups(plan: generate.Plan) -> dict[str, list[generate.DayPlan]]:
    groups: dict[str, list[generate.DayPlan]] = {}
    for day in plan.days:
        groups.setdefault(day.phase, []).append(day)
    return groups


def active_ratio(days: list[generate.DayPlan]) -> float:
    return sum(1 for day in days if day.active) / len(days)


def mean_active_commits(days: list[generate.DayPlan]) -> float:
    active = [day.commits for day in days if day.active]
    return sum(active) / len(active) if active else 0.0


class ParseDateTests(unittest.TestCase):
    def test_parses_iso_date(self) -> None:
        self.assertEqual(generate.parse_date("2025-03-09"), date(2025, 3, 9))

    def test_today_keyword(self) -> None:
        self.assertEqual(generate.parse_date("today"), generate.today())
        self.assertEqual(generate.parse_date("TODAY"), generate.today())

    def test_rejects_garbage(self) -> None:
        for value in ("2025-13-01", "09/03/2025", "yesterday", "", "2025-02-30"):
            with self.subTest(value=value):
                with self.assertRaises(argparse.ArgumentTypeError):
                    generate.parse_date(value)

    def test_end_date_defaults_to_today(self) -> None:
        args = generate.build_parser().parse_args(["--dry-run"])
        generate.validate(args)
        self.assertEqual(args.end_date, generate.today())
        self.assertEqual(args.start_date, generate.DEFAULT_START)


class IntensityProgressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = generate.build_plan(FULL_START, FULL_END, seed=42)
        self.groups = phase_groups(self.plan)

    def test_all_phases_present(self) -> None:
        self.assertEqual(len(self.groups), len(generate.PHASES))

    def test_active_ratio_increases_across_phases(self) -> None:
        ratios = [active_ratio(self.groups[phase.name]) for phase in generate.PHASES]
        for earlier, later in zip(ratios, ratios[1:]):
            self.assertLess(earlier, later, ratios)

    def test_mean_volume_increases_across_phases(self) -> None:
        means = [mean_active_commits(self.groups[phase.name]) for phase in generate.PHASES]
        for earlier, later in zip(means, means[1:]):
            self.assertLess(earlier, later, means)

    def test_active_ratio_matches_the_specified_bands(self) -> None:
        # Bands from the specification, not from the internal parameters.
        spec = {
            "phase-1-very-light": (0.20, 0.35),
            "phase-2-light-medium": (0.35, 0.55),
            "phase-3-medium-strong": (0.60, 0.75),
            "phase-4-strong": (0.75, 0.88),
            "phase-5-very-strong": (0.85, 0.95),
        }
        tolerance = 0.04  # a phase is a finite sample, not an infinite one
        for seed in (1, 7, 42, 99, 2026):
            groups = phase_groups(generate.build_plan(FULL_START, FULL_END, seed=seed))
            for name, (low, high) in spec.items():
                ratio = active_ratio(groups[name])
                with self.subTest(seed=seed, phase=name):
                    self.assertGreaterEqual(ratio, low - tolerance)
                    self.assertLessEqual(ratio, high + tolerance)

    def test_every_phase_keeps_empty_days(self) -> None:
        for phase in generate.PHASES:
            days = self.groups[phase.name]
            with self.subTest(phase=phase.name):
                self.assertTrue(any(not day.active for day in days))

    def test_early_phase_has_multi_day_gaps(self) -> None:
        days = self.groups[generate.PHASES[0].name]
        longest = current = 0
        for day in days:
            current = 0 if day.active else current + 1
            longest = max(longest, current)
        self.assertGreaterEqual(longest, 3)

    def test_small_counts_dominate_first_phase(self) -> None:
        counts = [d.commits for d in self.groups[generate.PHASES[0].name] if d.active]
        small = sum(1 for c in counts if c <= 2)
        self.assertGreater(small / len(counts), 0.5)


class CommitCountBoundsTests(unittest.TestCase):
    def test_counts_respect_phase_ceilings(self) -> None:
        for seed in (0, 1, 42, 2026):
            plan = generate.build_plan(FULL_START, FULL_END, seed=seed)
            for day in plan.days:
                phase = generate.phase_for(day.day)
                with self.subTest(seed=seed, day=day.day):
                    self.assertGreaterEqual(day.commits, 0)
                    self.assertLessEqual(day.commits, phase.hard_max)

    def test_active_days_have_at_least_one_commit(self) -> None:
        plan = generate.build_plan(FULL_START, FULL_END, seed=7)
        self.assertTrue(all(day.commits >= 1 for day in plan.active_days))

    def test_last_phase_reaches_high_days_and_keeps_calm_days(self) -> None:
        plan = generate.build_plan(FULL_START, FULL_END, seed=42)
        last = [d.commits for d in phase_groups(plan)[generate.PHASES[-1].name] if d.active]
        self.assertTrue(any(c >= 17 for c in last), "no high-volume day in the last phase")
        self.assertTrue(any(c <= 4 for c in last), "no calm day in the last phase")

    def test_commit_totals_match_day_plans(self) -> None:
        plan = generate.build_plan(FULL_START, FULL_END, seed=3)
        self.assertEqual(len(plan.commits), sum(day.commits for day in plan.days))


class WeekendTests(unittest.TestCase):
    def test_weekends_are_less_active_but_not_empty(self) -> None:
        plan = generate.build_plan(FULL_START, FULL_END, seed=42)
        weekend = [d for d in plan.days if d.day.weekday() >= 5]
        weekday = [d for d in plan.days if d.day.weekday() < 5]

        self.assertLess(active_ratio(weekend), active_ratio(weekday))
        self.assertLess(mean_active_commits(weekend), mean_active_commits(weekday))
        # Weekends stay clearly populated: this is a slowdown, not a blackout.
        self.assertGreater(active_ratio(weekend), 0.35)

    def test_weekend_reduction_holds_across_seeds(self) -> None:
        for seed in (1, 2, 3, 4, 5):
            plan = generate.build_plan(date(2025, 6, 1), date(2026, 8, 4), seed=seed)
            weekend = [d for d in plan.days if d.day.weekday() >= 5]
            weekday = [d for d in plan.days if d.day.weekday() < 5]
            with self.subTest(seed=seed):
                self.assertLess(active_ratio(weekend), active_ratio(weekday))


class TimestampTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = generate.build_plan(FULL_START, FULL_END, seed=42)

    def test_timestamps_are_strictly_increasing(self) -> None:
        stamps = [commit.timestamp for commit in self.plan.commits]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(len(set(stamps)), len(stamps))

    def test_sequences_are_contiguous(self) -> None:
        self.assertEqual(
            [c.sequence for c in self.plan.commits],
            list(range(1, len(self.plan.commits) + 1)),
        )

    def test_timestamps_use_utc_plus_two(self) -> None:
        offsets = {c.timestamp.utcoffset() for c in self.plan.commits}
        self.assertEqual(offsets, {timedelta(hours=2)})
        self.assertTrue(self.plan.commits[0].timestamp.isoformat().endswith("+02:00"))

    def test_hours_follow_the_expected_profile(self) -> None:
        hours = [c.timestamp.hour for c in self.plan.commits]
        total = len(hours)
        daytime = sum(1 for h in hours if 8 <= h <= 23) / total
        evening = sum(1 for h in hours if 18 <= h <= 23) / total
        late_night = sum(1 for h in hours if h < 3) / total
        early = sum(1 for h in hours if 5 <= h < 8) / total

        self.assertGreater(daytime, 0.80)
        self.assertGreater(evening, 0.30)
        self.assertGreater(early, 0.02)
        self.assertLess(late_night, 0.05)
        self.assertEqual(sum(1 for h in hours if 3 <= h < 5), 0)

    def test_no_commit_after_23_30(self) -> None:
        for commit in self.plan.commits:
            if commit.timestamp.hour == 23:
                self.assertLessEqual(commit.timestamp.minute, 30)

    def test_day_times_are_unique_even_when_crowded(self) -> None:
        rng = random.Random(1)
        times = generate.build_day_times(rng, date(2026, 5, 4), 30)
        self.assertEqual(len(times), 30)
        self.assertEqual(len(set(times)), 30)
        self.assertEqual(times, sorted(times))

    def test_messages_vary(self) -> None:
        messages = [c.message for c in self.plan.commits[:200]]
        self.assertGreater(len(set(messages)), 3)
        for earlier, later in zip(messages, messages[1:]):
            self.assertNotEqual(earlier, later)

    def test_newest_commit_lands_on_the_end_date(self) -> None:
        self.assertEqual(self.plan.commits[-1].timestamp.date(), self.plan.end)


class ReproducibilityTests(unittest.TestCase):
    def test_same_seed_gives_identical_output(self) -> None:
        first = generate.build_plan(FULL_START, FULL_END, seed=42)
        second = generate.build_plan(FULL_START, FULL_END, seed=42)
        self.assertEqual(first.days, second.days)
        self.assertEqual(first.commits, second.commits)

    def test_different_seed_gives_different_output(self) -> None:
        first = generate.build_plan(FULL_START, FULL_END, seed=42)
        second = generate.build_plan(FULL_START, FULL_END, seed=43)
        self.assertNotEqual(first.days, second.days)

    def test_distribution_is_not_uniform(self) -> None:
        rng = random.Random(0)
        phase = generate.PHASES[0]
        counts = [generate.sample_daily_commits(rng, phase, False, False) for _ in range(4000)]
        ones = counts.count(1) / len(counts)
        fours = counts.count(4) / len(counts)
        self.assertGreater(ones, 0.30)  # small numbers dominate
        self.assertLess(fours, 0.12)  # 4 stays rare


class ValidationTests(unittest.TestCase):
    def _args(self, *extra: str) -> argparse.Namespace:
        return generate.build_parser().parse_args(list(extra))

    def test_rejects_start_after_end(self) -> None:
        args = self._args("--dry-run", "--start-date", "2025-06-01", "--end-date", "2025-01-01")
        with self.assertRaises(generate.ValidationError):
            generate.validate(args)

    def test_rejects_future_end_date(self) -> None:
        future = (generate.today() + timedelta(days=30)).isoformat()
        args = self._args("--dry-run", "--end-date", future)
        with self.assertRaises(generate.ValidationError):
            generate.validate(args)

    def test_allows_future_with_flag(self) -> None:
        future = (generate.today() + timedelta(days=30)).isoformat()
        args = self._args("--dry-run", "--end-date", future, "--allow-future")
        warnings = generate.validate(args)
        self.assertTrue(any("future" in w.lower() for w in warnings))

    def test_requires_repository_and_identity_without_dry_run(self) -> None:
        with self.assertRaises(generate.ValidationError):
            generate.validate(self._args("--user-name", "A", "--user-email", "a@b.co"))

    def test_rejects_empty_email(self) -> None:
        args = self._args(
            "--repository", "https://github.com/u/r.git", "--user-name", "A", "--user-email", "   "
        )
        with self.assertRaises(generate.ValidationError):
            generate.validate(args)

    def test_rejects_malformed_email(self) -> None:
        args = self._args(
            "--repository", "https://github.com/u/r.git", "--user-name", "A", "--user-email", "not-an-email"
        )
        with self.assertRaises(generate.ValidationError):
            generate.validate(args)

    def test_rejects_suspicious_repository_urls(self) -> None:
        for url in ("--upload-pack=touch /tmp/x", "; rm -rf /", "ftp://example.com/r.git", "not a url"):
            args = self._args(
                "--repository", url, "--user-name", "A", "--user-email", "a@b.co"
            )
            with self.subTest(url=url):
                with self.assertRaises(generate.ValidationError):
                    generate.validate(args)

    def test_accepts_https_and_scp_urls(self) -> None:
        for url in ("https://github.com/user/repo.git", "git@github.com:user/repo.git"):
            args = self._args("--repository", url, "--user-name", "A", "--user-email", "a@b.co")
            with self.subTest(url=url):
                generate.validate(args)

    def test_rejects_invalid_branch_name(self) -> None:
        # `--branch=<value>` is the only way to smuggle a leading dash past argparse.
        for branch in ("--upload-pack=evil", "main branch", "", "-main", "main;rm -rf /"):
            args = self._args("--dry-run", f"--branch={branch}")
            with self.subTest(branch=branch):
                with self.assertRaises(generate.ValidationError):
                    generate.validate(args)


class OutputDirectoryTests(unittest.TestCase):
    def test_refuses_existing_directory_without_force(self) -> None:
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "repo"
            target.mkdir()
            (target / "important.txt").write_text("keep me", encoding="utf-8")
            with self.assertRaises(generate.ValidationError):
                generate.prepare_output_directory(target, force=False, keep_existing=False)
            self.assertTrue((target / "important.txt").exists())

    def test_force_removes_directory(self) -> None:
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "repo"
            target.mkdir()
            (target / "old.txt").write_text("x", encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                generate.prepare_output_directory(target, force=True, keep_existing=False)
            self.assertFalse(target.exists())

    def test_keep_existing_leaves_directory_alone(self) -> None:
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "repo"
            target.mkdir()
            (target / "old.txt").write_text("x", encoding="utf-8")
            generate.prepare_output_directory(target, force=False, keep_existing=True)
            self.assertTrue((target / "old.txt").exists())

    def test_missing_directory_is_fine(self) -> None:
        with TemporaryDirectory() as tmp:
            generate.prepare_output_directory(Path(tmp) / "absent", force=False, keep_existing=False)

    def test_main_refuses_existing_directory_before_touching_git(self) -> None:
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "repo"
            target.mkdir()
            argv = [
                "--repository", "https://github.com/u/r.git",
                "--user-name", "A", "--user-email", "a@b.co",
                "--seed", "1", "--no-push",
                "--start-date", "2024-12-21", "--end-date", "2025-01-05",
                "--output-directory", str(target),
            ]
            with mock.patch.object(generate, "run_git") as run_git, \
                 mock.patch.object(generate, "ensure_git_available", return_value="git version test"), \
                 redirect_stdout(io.StringIO()):
                code = generate.main(argv)
            self.assertEqual(code, 1)
            run_git.assert_not_called()
            self.assertTrue(target.exists())


class DryRunTests(unittest.TestCase):
    def test_dry_run_touches_nothing(self) -> None:
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "should-not-exist"
            argv = [
                "--dry-run",
                "--start-date", "2024-12-21",
                "--end-date", "2026-08-04",
                "--allow-future",
                "--repository", "https://github.com/u/r.git",
                "--user-name", "A",
                "--user-email", "a@b.co",
                "--seed", "42",
                "--output-directory", str(target),
            ]
            buffer = io.StringIO()
            with mock.patch.object(generate, "run_git") as run_git, \
                 mock.patch.object(generate, "subprocess") as subproc, \
                 mock.patch.object(generate.shutil, "rmtree") as rmtree, \
                 redirect_stdout(buffer):
                code = generate.main(argv)

            self.assertEqual(code, 0)
            run_git.assert_not_called()
            subproc.run.assert_not_called()
            rmtree.assert_not_called()
            self.assertFalse(target.exists())
            self.assertEqual(list(Path(tmp).iterdir()), [])

            output = buffer.getvalue()
            self.assertIn("DRY RUN", output)
            self.assertIn("Total commits", output)
            self.assertIn("Monthly summary", output)
            self.assertIn("active days,", output)
            self.assertIn("Days covered", output)

    def test_dry_run_works_without_repository_arguments(self) -> None:
        with redirect_stdout(io.StringIO()) as buffer:
            code = generate.main(["--dry-run", "--end-date", "today", "--seed", "1"])
        self.assertEqual(code, 0)
        self.assertIn("Commits/active day", buffer.getvalue())

    def test_invalid_arguments_return_exit_code_two(self) -> None:
        with redirect_stdout(io.StringIO()):
            code = generate.main(["--dry-run", "--start-date", "2026-01-01", "--end-date", "2025-01-01"])
        self.assertEqual(code, 2)


@unittest.skipIf(generate.shutil.which("git") is None, "git is not installed")
class RemotePushTests(unittest.TestCase):
    """Exercises the push guard against a local bare repository (no network)."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        root = Path(self._tmp.name)
        self.remote = root / "remote.git"
        generate.run_git(["init", "--bare", "--initial-branch", "main", str(self.remote)])
        self.warnings: list[str] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _remote_tip_message(self) -> str:
        # --git-dir avoids safe.bareRepository=explicit setups.
        result = generate.run_git(["--git-dir", str(self.remote), "log", "-1", "--format=%s", "main"])
        return result.stdout.strip()

    def _make_source(self, name: str, content: str) -> Path:
        repo = Path(self._tmp.name) / name
        repo.mkdir()
        generate.run_git(["init", "--initial-branch", "main"], cwd=repo)
        generate.run_git(["config", "user.name", "T"], cwd=repo)
        generate.run_git(["config", "user.email", "t@example.com"], cwd=repo)
        (repo / generate.ACTIVITY_FILE).write_text(content, encoding="utf-8")
        generate.run_git(["add", "--", generate.ACTIVITY_FILE], cwd=repo)
        generate.run_git(["commit", "--quiet", "--message", content], cwd=repo)
        generate.configure_remote(repo, str(self.remote))
        return repo

    def test_detects_empty_then_populated_remote(self) -> None:
        branches, error = generate.remote_head_branches(str(self.remote))
        self.assertIsNone(error)
        self.assertEqual(branches, [])

        repo = self._make_source("first", "one")
        command = generate.push_branch(repo, "main", [], force=False, warnings=self.warnings)
        self.assertIsNotNone(command)
        self.assertEqual(generate.remote_head_branches(str(self.remote))[0], ["main"])

    def test_refuses_to_push_over_a_non_empty_remote(self) -> None:
        generate.push_branch(self._make_source("first", "one"), "main", [], False, self.warnings)
        second = self._make_source("second", "two")

        with redirect_stdout(io.StringIO()) as buffer:
            command = generate.push_branch(second, "main", ["main"], False, self.warnings)

        self.assertIsNone(command)
        self.assertIn("Refusing to push", buffer.getvalue())
        self.assertTrue(any("--force" in w for w in self.warnings))
        # The remote still points at the first history.
        log = self._remote_tip_message()
        self.assertEqual(log, "one")

    def test_force_replaces_the_remote_with_a_lease(self) -> None:
        generate.push_branch(self._make_source("first", "one"), "main", [], False, self.warnings)
        second = self._make_source("second", "two")

        with redirect_stdout(io.StringIO()) as buffer:
            command = generate.push_branch(second, "main", ["main"], True, self.warnings)

        self.assertIsNotNone(command)
        self.assertIn("will REPLACE the remote branch", buffer.getvalue())
        self.assertTrue(any(arg.startswith("--force-with-lease=") for arg in command))
        log = self._remote_tip_message()
        self.assertEqual(log, "two")


@functools.lru_cache(maxsize=None)
def scaled_plan(target: int) -> generate.Plan:
    """Cached: a 100k-commit plan costs a few seconds to build."""
    scale = generate.resolve_scale(FULL_START, FULL_END, 42, target, 1.0)
    return generate.build_plan(FULL_START, FULL_END, 42, scale)


class ScalingTests(unittest.TestCase):
    def _scaled(self, target: int) -> generate.Plan:
        return scaled_plan(target)

    def test_target_commits_is_reached_within_a_few_percent(self) -> None:
        for target in (10_000, 50_000, 100_000):
            total = len(self._scaled(target).commits)
            with self.subTest(target=target):
                self.assertAlmostEqual(total / target, 1.0, delta=0.03)

    def test_scaling_preserves_the_calendar(self) -> None:
        base = generate.build_plan(FULL_START, FULL_END, seed=42)
        scaled = self._scaled(100_000)
        self.assertEqual(
            [d.day for d in base.active_days], [d.day for d in scaled.active_days]
        )
        self.assertEqual([d.phase for d in base.days], [d.phase for d in scaled.days])

    def test_scaling_preserves_the_progression(self) -> None:
        groups = phase_groups(self._scaled(100_000))
        means = [mean_active_commits(groups[phase.name]) for phase in generate.PHASES]
        for earlier, later in zip(means, means[1:]):
            self.assertLess(earlier, later, means)

    def test_scaling_preserves_the_weekend_slowdown(self) -> None:
        plan = self._scaled(100_000)
        weekend = [d for d in plan.days if d.day.weekday() >= 5]
        weekday = [d for d in plan.days if d.day.weekday() < 5]
        self.assertLess(mean_active_commits(weekend), mean_active_commits(weekday))

    def test_scaled_days_are_not_exact_multiples(self) -> None:
        # Randomised rounding and jitter keep the profile from quantising.
        plan = self._scaled(100_000)
        counts = {d.commits for d in plan.active_days if d.phase == "phase-1-very-light"}
        self.assertGreater(len(counts), 10)

    def test_timestamps_stay_unique_at_scale(self) -> None:
        plan = self._scaled(100_000)
        stamps = [c.timestamp for c in plan.commits]
        self.assertEqual(len(set(stamps)), len(stamps))
        self.assertEqual(stamps, sorted(stamps))

    def test_day_cap_is_enforced(self) -> None:
        # Day plans only: materialising the commits of an absurd scale is pointless.
        rng = random.Random(42)
        days = generate.scale_day_plans(
            rng, generate.build_day_plans(rng, FULL_START, FULL_END), scale=100_000.0
        )
        self.assertEqual(
            max(d.commits for d in days), generate.MAX_COMMITS_PER_DAY
        )

    def test_scaling_is_reproducible(self) -> None:
        scale = generate.resolve_scale(FULL_START, FULL_END, 42, 20_000, 1.0)
        first = generate.build_plan(FULL_START, FULL_END, 42, scale)
        second = generate.build_plan(FULL_START, FULL_END, 42, scale)
        self.assertEqual(first.commits, second.commits)
        self.assertNotEqual(
            first.commits, generate.build_plan(FULL_START, FULL_END, 43, scale).commits
        )

    def test_rejects_non_positive_scale_and_target(self) -> None:
        for extra in (["--scale", "0"], ["--target-commits", "0"], ["--scale", "-2"]):
            args = generate.build_parser().parse_args(["--dry-run", *extra])
            with self.subTest(extra=extra):
                with self.assertRaises(generate.ValidationError):
                    generate.validate(args)


class BackendTests(unittest.TestCase):
    def _args(self, *extra: str) -> argparse.Namespace:
        return generate.build_parser().parse_args(["--dry-run", *extra])

    def test_auto_picks_porcelain_for_small_histories(self) -> None:
        args = self._args()
        generate.resolve_backend(args, 500)
        self.assertEqual(args.backend, "porcelain")

    def test_auto_picks_fast_import_for_large_histories(self) -> None:
        args = self._args()
        generate.resolve_backend(args, 100_000)
        self.assertEqual(args.backend, "fast-import")

    def test_explicit_backend_is_respected(self) -> None:
        args = self._args("--backend", "fast-import")
        generate.resolve_backend(args, 10)
        self.assertEqual(args.backend, "fast-import")

    def test_porcelain_at_scale_warns(self) -> None:
        warnings = generate.resolve_backend(self._args("--backend", "porcelain"), 100_000)
        self.assertTrue(any("porcelain" in w for w in warnings))

    def test_append_log_is_capped(self) -> None:
        with self.assertRaises(generate.ValidationError):
            generate.resolve_backend(self._args("--append-log"), 100_000)

    def test_append_log_allowed_below_the_cap(self) -> None:
        args = self._args("--append-log")
        generate.resolve_backend(args, 500)
        self.assertTrue(args.append_log)

    def test_rejects_identity_that_would_break_the_stream(self) -> None:
        for name in ("Bad <injected@example.com> 0 +0000", "line\nbreak"):
            args = generate.build_parser().parse_args(
                ["--repository", "https://github.com/u/r.git",
                 "--user-name", name, "--user-email", "a@b.co"]
            )
            with self.subTest(name=name):
                with self.assertRaises(generate.ValidationError):
                    generate.validate(args)


@unittest.skipIf(generate.shutil.which("git") is None, "git is not installed")
class FastImportTests(unittest.TestCase):
    """Streams a small history into a real repository and reads it back."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        self.args = generate.build_parser().parse_args(
            ["--user-name", "Test User", "--user-email", "test@example.com",
             "--repository", "https://github.com/u/r.git", "--branch", "main"]
        )
        self.repo.mkdir()
        generate.run_git(["init", "--initial-branch", "main"], cwd=self.repo)
        self.plan = generate.build_plan(date(2025, 6, 1), date(2025, 6, 20), seed=42, scale=4.0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _log(self, fmt: str) -> list[str]:
        out = generate.run_git(["log", f"--format={fmt}", "main"], cwd=self.repo).stdout
        return out.splitlines()

    def test_imports_every_commit_in_order(self) -> None:
        with redirect_stdout(io.StringIO()):
            generate.write_commits_fast_import(self.repo, self.plan, self.args)

        timestamps = [int(v) for v in self._log("%at")]
        self.assertEqual(len(timestamps), len(self.plan.commits))
        self.assertEqual(timestamps, sorted(timestamps, reverse=True))
        self.assertEqual(len(set(timestamps)), len(timestamps))
        self.assertEqual(
            timestamps[0], int(self.plan.commits[-1].timestamp.timestamp())
        )

    def test_author_and_committer_dates_match_the_plan(self) -> None:
        with redirect_stdout(io.StringIO()):
            generate.write_commits_fast_import(self.repo, self.plan, self.args)

        pairs = [line.split() for line in self._log("%at %ct")]
        self.assertTrue(all(a == c for a, c in pairs))
        identities = set(self._log("%an <%ae>"))
        self.assertEqual(identities, {"Test User <test@example.com>"})

    def test_working_tree_holds_the_last_record(self) -> None:
        with redirect_stdout(io.StringIO()):
            generate.write_commits_fast_import(self.repo, self.plan, self.args)

        content = (self.repo / generate.ACTIVITY_FILE).read_text(encoding="utf-8")
        self.assertEqual(
            content, generate.activity_line(self.plan.commits[-1])
        )
        self.assertEqual(generate.run_git(["status", "--short"], cwd=self.repo).stdout, "")

    def test_append_log_accumulates_records(self) -> None:
        self.args.append_log = True
        with redirect_stdout(io.StringIO()):
            generate.write_commits_fast_import(self.repo, self.plan, self.args)

        lines = (self.repo / generate.ACTIVITY_FILE).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), len(self.plan.commits))

    def test_messages_survive_the_stream(self) -> None:
        with redirect_stdout(io.StringIO()):
            generate.write_commits_fast_import(self.repo, self.plan, self.args)

        subjects = set(self._log("%s"))
        self.assertTrue(subjects.issubset(set(generate.COMMIT_MESSAGES)))
        self.assertGreater(len(subjects), 3)

    def test_timezone_offset_is_preserved(self) -> None:
        with redirect_stdout(io.StringIO()):
            generate.write_commits_fast_import(self.repo, self.plan, self.args)

        dates = generate.run_git(
            ["log", "--format=%ad", "--date=iso-strict", "main"], cwd=self.repo
        ).stdout.splitlines()
        self.assertTrue(all(value.endswith("+02:00") for value in dates), dates[:3])


class ChronologyGuardTests(unittest.TestCase):
    """The plan-level guard: no commit may be dated at or before its parent."""

    def _commit(self, seconds: int, sequence: int) -> generate.CommitPlan:
        return generate.CommitPlan(
            timestamp=datetime(2025, 6, 1, tzinfo=generate.TZ) + timedelta(seconds=seconds),
            sequence=sequence,
            day_sequence=sequence,
            message="Update project activity",
            identifier=f"{sequence:016x}",
        )

    def test_accepts_an_increasing_sequence(self) -> None:
        generate.assert_strictly_increasing(
            [self._commit(s, i) for i, s in enumerate((10, 20, 30), 1)]
        )

    def test_rejects_a_step_backwards(self) -> None:
        with self.assertRaises(generate.ValidationError) as caught:
            generate.assert_strictly_increasing(
                [self._commit(s, i) for i, s in enumerate((10, 30, 20), 1)]
            )
        self.assertIn("non-monotonic", str(caught.exception))

    def test_rejects_a_repeated_timestamp(self) -> None:
        with self.assertRaises(generate.ValidationError):
            generate.assert_strictly_increasing(
                [self._commit(s, i) for i, s in enumerate((10, 20, 20), 1)]
            )

    def test_generated_plans_pass_the_guard(self) -> None:
        for seed in (1, 42, 2026):
            plan = generate.build_plan(FULL_START, FULL_END, seed=seed)
            with self.subTest(seed=seed):
                generate.assert_strictly_increasing(plan.commits)
                self.assertEqual(plan.commits[0].timestamp, min(c.timestamp for c in plan.commits))
                self.assertEqual(plan.commits[-1].timestamp, max(c.timestamp for c in plan.commits))


class VerifyChainTests(unittest.TestCase):
    """The git-level checks, on synthetic entries."""

    def _entry(self, sha: str, parent: str | None, ts: int, ct: int | None = None):
        return generate.HistoryEntry(
            sha=sha,
            parents=(parent,) if parent else (),
            author_ts=ts,
            committer_ts=ts if ct is None else ct,
        )

    def test_accepts_a_linear_increasing_chain(self) -> None:
        generate.verify_chain(
            [self._entry("a", None, 100), self._entry("b", "a", 200), self._entry("c", "b", 300)]
        )

    def test_rejects_a_parent_newer_than_its_child(self) -> None:
        with self.assertRaises(generate.GitError) as caught:
            generate.verify_chain([self._entry("a", None, 300), self._entry("b", "a", 200)])
        self.assertIn("not strictly after its parent", str(caught.exception))

    def test_rejects_equal_timestamps(self) -> None:
        with self.assertRaises(generate.GitError):
            generate.verify_chain([self._entry("a", None, 100), self._entry("b", "a", 100)])

    def test_rejects_author_committer_mismatch(self) -> None:
        with self.assertRaises(generate.GitError) as caught:
            generate.verify_chain([self._entry("a", None, 100, ct=999)])
        self.assertIn("committer date", str(caught.exception))

    def test_rejects_a_broken_parent_link(self) -> None:
        with self.assertRaises(generate.GitError) as caught:
            generate.verify_chain(
                [self._entry("a", None, 100), self._entry("b", "zzz", 200)]
            )
        self.assertIn("descend linearly", str(caught.exception))

    def test_rejects_a_root_with_parents(self) -> None:
        with self.assertRaises(generate.GitError):
            generate.verify_chain([self._entry("a", "x", 100)])


@unittest.skipIf(generate.shutil.which("git") is None, "git is not installed")
class RealHistoryChronologyTests(unittest.TestCase):
    """Generates real repositories and walks the actual git chain."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _generate(self, backend: str) -> tuple[Path, generate.Plan]:
        repo = self.root / backend
        args = generate.build_parser().parse_args(
            ["--user-name", "Test User", "--user-email", "test@example.com",
             "--repository", "https://github.com/u/r.git",
             "--branch", "main", "--backend", backend,
             "--output-directory", str(repo)]
        )
        plan = generate.build_plan(date(2024, 12, 21), date(2025, 3, 15), seed=42)
        with redirect_stdout(io.StringIO()):
            generate.init_repository(repo, args)
            generate.write_commits(repo, plan, args)
        return repo, plan

    def test_fast_import_history_is_strictly_monotonic(self) -> None:
        repo, plan = self._generate("fast-import")
        generate.verify_history(repo, plan, "main")

    def test_porcelain_history_is_strictly_monotonic(self) -> None:
        repo, plan = self._generate("porcelain")
        generate.verify_history(repo, plan, "main")

    def test_both_backends_produce_the_same_dates(self) -> None:
        fast, _ = self._generate("fast-import")
        slow, _ = self._generate("porcelain")
        self.assertEqual(
            [e.author_ts for e in generate.read_history(fast, "main")],
            [e.author_ts for e in generate.read_history(slow, "main")],
        )

    def test_every_parent_predates_its_child(self) -> None:
        repo, _ = self._generate("fast-import")
        entries = generate.read_history(repo, "main")
        by_sha = {entry.sha: entry for entry in entries}
        self.assertGreater(len(entries), 10)
        for entry in entries:
            for parent in entry.parents:
                with self.subTest(commit=entry.sha[:8]):
                    self.assertLess(by_sha[parent].author_ts, entry.author_ts)

    def test_head_is_the_newest_commit_and_reports_the_end_date(self) -> None:
        repo, plan = self._generate("fast-import")
        newest = plan.commits[-1].timestamp

        head_sha = generate.run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()
        self.assertEqual(head_sha, generate.read_history(repo, "main")[-1].sha)
        self.assertEqual(newest.date(), plan.end)

        author_iso, committer_iso = generate.head_dates(repo).split(" | ")
        self.assertEqual(author_iso, newest.isoformat())
        self.assertEqual(committer_iso, newest.isoformat())

    def test_first_commit_is_the_oldest(self) -> None:
        repo, plan = self._generate("fast-import")
        oldest = generate.read_history(repo, "main")[0]
        self.assertEqual(oldest.parents, ())
        self.assertEqual(oldest.author_ts, int(plan.commits[0].timestamp.timestamp()))

    def test_verify_history_catches_a_truncated_history(self) -> None:
        repo, plan = self._generate("fast-import")
        shorter = replace(plan, commits=plan.commits[:-1])
        with self.assertRaises(generate.GitError) as caught:
            generate.verify_history(repo, shorter, "main")
        self.assertIn("but the plan had", str(caught.exception))

    def test_verify_history_catches_a_date_that_drifted(self) -> None:
        repo, plan = self._generate("fast-import")
        tampered = list(plan.commits)
        tampered[5] = replace(tampered[5], timestamp=tampered[5].timestamp + timedelta(days=400))
        with self.assertRaises(generate.GitError) as caught:
            generate.verify_history(repo, replace(plan, commits=tuple(tampered)), "main")
        self.assertIn("the plan said", str(caught.exception))


class CommitLimitTests(unittest.TestCase):
    def test_default_profile_stays_under_the_limit(self) -> None:
        for seed in (1, 42, 2026):
            total = len(generate.build_plan(FULL_START, FULL_END, seed=seed).commits)
            with self.subTest(seed=seed):
                self.assertLessEqual(total, generate.MAX_TOTAL_COMMITS)

    def test_limit_accepts_its_own_boundary(self) -> None:
        generate.enforce_commit_limit(generate.MAX_TOTAL_COMMITS)

    def test_limit_rejects_one_commit_too_many(self) -> None:
        with self.assertRaises(generate.ValidationError) as caught:
            generate.enforce_commit_limit(generate.MAX_TOTAL_COMMITS + 1)
        self.assertIn(str(generate.MAX_TOTAL_COMMITS), str(caught.exception))

    def test_main_refuses_an_oversized_target(self) -> None:
        buffer = io.StringIO()
        with mock.patch.object(generate, "run_git") as run_git, redirect_stdout(buffer):
            code = generate.main(["--dry-run", "--seed", "42", "--target-commits", "100000"])
        self.assertEqual(code, 2)
        run_git.assert_not_called()

    def test_main_accepts_a_target_under_the_limit(self) -> None:
        with redirect_stdout(io.StringIO()) as buffer:
            code = generate.main(["--dry-run", "--seed", "42", "--target-commits", "4500"])
        self.assertEqual(code, 0)
        self.assertIn("Total commits", buffer.getvalue())


class MonthlyReportTests(unittest.TestCase):
    def test_monthly_stats_sum_to_totals(self) -> None:
        plan = generate.build_plan(FULL_START, FULL_END, seed=42)
        stats = generate.monthly_stats(plan)
        self.assertEqual(sum(s.commits for s in stats.values()), len(plan.commits))
        self.assertEqual(sum(s.active_days for s in stats.values()), len(plan.active_days))

    def test_months_are_chronological(self) -> None:
        plan = generate.build_plan(FULL_START, FULL_END, seed=42)
        months = list(generate.monthly_stats(plan))
        self.assertEqual(months, sorted(months))


if __name__ == "__main__":
    unittest.main(verbosity=2)
