#!/usr/bin/env python3
"""Deterministic acceptance of a pinned scheduler copy; no external effects."""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import importlib
import io
import json
from pathlib import Path
import platform
import sys
import unittest

SCHEDULER = None
MODE = None
OBSERVATIONS = {}


def relations(tasks, forbidden=()):
    result = {task["id"]: {other["id"]: 2 for other in tasks} for task in tasks}
    for left, right in forbidden:
        result[left][right] = 1
        result[right][left] = 1
    return result


def schedule(tasks, conflicts, capacity):
    with contextlib.redirect_stdout(io.StringIO()):
        return SCHEDULER(tasks, conflicts, capacity)


class SchedulerAcceptance(unittest.TestCase):
    def test_golden_schedule_and_invariants(self):
        tasks = [{"id": name, "duration": duration} for name, duration in
                 (("T1", 12), ("T2", 8), ("T3", 7), ("T4", 5), ("T5", 4))]
        conflicts = relations(tasks, (("T1", "T2"), ("T3", "T4")))
        original = copy.deepcopy((tasks, conflicts))
        result = schedule(tasks, conflicts, 20)
        ids = [[task["id"] for task in slot] for slot in result]
        loads = [sum(task["duration"] for task in slot) for slot in result]
        self.assertEqual(ids, [["T1", "T3"], ["T2", "T4", "T5"]])
        self.assertEqual(loads, [19, 17])
        self.assertEqual(sorted(task["id"] for slot in result for task in slot),
                         sorted(task["id"] for task in tasks))
        self.assertEqual(sum(len(slot) for slot in result), len(tasks))
        for slot in result:
            self.assertLessEqual(sum(task["duration"] for task in slot), 20)
            for index, left in enumerate(slot):
                for right in slot[index + 1:]:
                    self.assertNotEqual(conflicts[left["id"]][right["id"]], 1)
                    self.assertNotEqual(conflicts[right["id"]][left["id"]], 1)
        self.assertEqual((tasks, conflicts), original)
        OBSERVATIONS["golden_schedule"] = ids
        OBSERVATIONS["golden_loads"] = loads

    def test_empty_workload(self):
        self.assertEqual(schedule([], {}, 20), [])

    def test_exact_capacity_boundary(self):
        tasks = [{"id": "T1", "duration": 20}]
        self.assertEqual(schedule(tasks, relations(tasks), 20), [tasks])

    def test_oversized_task_contract(self):
        tasks = [{"id": "T1", "duration": 21}]
        conflicts = relations(tasks)
        before = copy.deepcopy((tasks, conflicts))
        if MODE == "baseline":
            result = schedule(tasks, conflicts, 20)
            self.assertEqual(result, [tasks])
            self.assertGreater(sum(task["duration"] for task in result[0]), 20)
            OBSERVATIONS["oversized_task"] = {
                "capacity": 20, "duration": 21, "returned_bin_load": 21,
                "known_limit_reproduced": True, "rejected": False,
            }
        else:
            with self.assertRaisesRegex(ValueError, "^task duration exceeds bin capacity$"):
                schedule(tasks, conflicts, 20)
            OBSERVATIONS["oversized_task"] = {
                "capacity": 20, "duration": 21,
                "known_limit_reproduced": False, "rejected": True,
            }
        self.assertEqual((tasks, conflicts), before)


def main():
    global SCHEDULER, MODE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--mode", choices=("baseline", "fixed"), required=True)
    args = parser.parse_args()
    workspace = args.workspace.resolve(strict=True)
    if not workspace.is_dir() or args.workspace.is_symlink():
        raise RuntimeError("Expected a regular project directory")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(workspace))
    module = importlib.import_module("schedule_MLA_measurment_taks")
    if Path(module.__file__).resolve() != workspace / "schedule_MLA_measurment_taks.py":
        raise RuntimeError("Scheduler was not imported from the selected workspace")
    for name in ("can_place_MLA_task", "print_Generated_conflicts"):
        if Path(sys.modules[name].__file__).resolve().parent != workspace:
            raise RuntimeError("Scheduler dependency escaped the selected workspace")
    SCHEDULER = module.schedule_measurement_tasks
    MODE = args.mode
    log = io.StringIO()
    result = unittest.TextTestRunner(stream=log, verbosity=2).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(SchedulerAcceptance))
    report = {
        "format_version": 1, "mode": MODE, "passed": result.wasSuccessful(),
        "tests_run": result.testsRun, "failures": len(result.failures),
        "errors": len(result.errors), "skipped": len(result.skipped),
        "python": platform.python_version(),
        "scheduler_sha256": hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest(),
        "capacity_contract_satisfied": MODE == "fixed" and result.wasSuccessful(),
        "baseline_is_characterization_not_capacity_acceptance": MODE == "baseline",
        "observations": OBSERVATIONS,
        "test_log": log.getvalue(),
    }
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
