"""Regression tests for Databricks generator metadata and job planning."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "generate/databricks-lake/__modules"))

from jobs_helpers import JobsPlanner  # noqa: E402
from metadata_utils import MetadataResolver  # noqa: E402


class TrackingEntities(dict):
    scans = 0

    def items(self):
        self.scans += 1
        return super().items()


class MetadataResolverTests(unittest.TestCase):
    def test_numeric_references_share_one_lazy_index_per_model_snapshot(self):
        old = SimpleNamespace(id=1)
        other = SimpleNamespace(id=2)
        entities = TrackingEntities({
            "original": SimpleNamespace(entity=old),
            "other": SimpleNamespace(entity=other),
        })
        model = SimpleNamespace(modelEntities=entities, solution=SimpleNamespace(modelPath="model"))
        with patch("metadata_utils.config.solution_folder_path", Path(".")):
            resolver = MetadataResolver(model)
            self.assertEqual(entities.scans, 0)
            self.assertEqual(resolver._resolve_model_entity_reference(2), ("other", other))
            self.assertEqual(resolver._resolve_model_entity_reference(1), ("original", old))
            for entity_id in (0, 3, 10_000):
                self.assertIsNone(resolver._resolve_model_entity_reference(entity_id))
            self.assertEqual(entities.scans, 1)

            new = SimpleNamespace(id=1)
            entities.pop("original")
            entities["renamed"] = SimpleNamespace(entity=new)
            self.assertEqual(MetadataResolver(model)._resolve_model_entity_reference(1), ("renamed", new))
            self.assertEqual(entities.scans, 2)


def job(entity_id, name, *parents, zone="core"):
    return SimpleNamespace(
        entity_id=entity_id, display_name=name, zone_name=zone, load_dependencies=set(parents)
    )


class JobsPlannerOrderTests(unittest.TestCase):
    def setUp(self):
        self.planner = JobsPlanner(None, SimpleNamespace(zone_by_name=lambda _name: None), modelled_zones=set())

    def test_preserves_case_insensitive_ready_order_and_dependencies(self):
        jobs = [
            job(51, "Same"),
            job(11, "same"),
            job(12, "Same", 9),
            job(90, "Upstream", zone="raw"),
            job(9, "Before"),
            job(5, "ZZZ", 11, 51, 51, 404),
            job(7, "Extra", zone="stage"),
        ]
        # 12 becomes ready before 51/11 run, but must follow already-queued ties.
        self.assertEqual([j.entity_id for j in self.planner._topological_sort(jobs)], [9, 51, 11, 12, 5, 90, 7])

    def test_preserves_sorting_for_neighbours_released_together(self):
        jobs = [job(8, "Beta", 40), job(6, "Alpha", 40), job(40, "Start"), job(50, "End", 6, 8)]
        self.assertEqual([j.entity_id for j in self.planner._topological_sort(jobs)], [40, 6, 8, 50])

    def test_cycle_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Cycle in modeled load dependencies"):
            self.planner._topological_sort([job(1, "First", 2), job(2, "Second", 1)])
