import re
import runpy
import sys
import types
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.management import get_commands
from django.test import SimpleTestCase, TestCase, override_settings

DAG_FILE = Path(settings.BASE_DIR) / "dags" / "geodom.py"


class FakeOperator:
    def __init__(self, task_id, **kwargs):
        self.task_id, self.kwargs, self.downstream = task_id, kwargs, []
        FakeDag.current.tasks.append(self)

    def __rshift__(self, other):
        self.downstream.append(other)
        return other


class FakeDag:
    current = None

    def __init__(self, dag_id, **kwargs):
        self.dag_id, self.kwargs, self.tasks = dag_id, kwargs, []

    def __enter__(self):
        FakeDag.current = self
        return self

    def __exit__(self, *exc):
        FakeDag.current = None


def load_dags():
    """Airflow не работает под Windows, поэтому файл читается с подставными классами: проверяется расписание и связи."""
    modules = {name: types.ModuleType(name) for name in
               ("airflow", "airflow.operators", "airflow.operators.bash", "airflow.operators.trigger_dagrun")}
    modules["airflow"].DAG = FakeDag
    modules["airflow.operators.bash"].BashOperator = type("BashOperator", (FakeOperator,), {})
    modules["airflow.operators.trigger_dagrun"].TriggerDagRunOperator = type("TriggerDagRunOperator", (FakeOperator,), {})
    modules["pendulum"] = types.SimpleNamespace(datetime=lambda *args, **kwargs: (args, kwargs))
    with mock.patch.dict(sys.modules, modules):
        found = runpy.run_path(str(DAG_FILE))
    return {v.dag_id: v for v in found.values() if isinstance(v, FakeDag)}


class DagFileTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.dags = load_dags()

    def test_all_flows_of_section_7_exist_on_schedule(self):
        self.assertEqual({k: d.kwargs["schedule"] for k, d in self.dags.items()}, {
            "ingest_listings": "0 2 * * *", "clean_listings": None, "external_data": "0 1 * * *", "build_marts": None,
            "quality_report": "0 5 * * *", "train_models": "0 3 * * 0", "forecast": "0 4 1 * *", "train_chat": None})

    def test_retries_with_backoff_and_no_catchup(self):
        for dag in self.dags.values():
            self.assertEqual(dag.kwargs["default_args"]["retries"], 3)
            self.assertTrue(dag.kwargs["default_args"]["retry_exponential_backoff"])
            self.assertEqual(dag.kwargs["default_args"]["retry_delay"], timedelta(minutes=5))
            self.assertFalse(dag.kwargs["catchup"])

    def test_every_step_calls_an_existing_command(self):
        commands = get_commands()
        for dag in self.dags.values():
            for task in dag.tasks:
                if "bash_command" in task.kwargs:
                    name = re.search(r"manage\.py (\w+)", task.kwargs["bash_command"]).group(1)
                    self.assertIn(name, commands, f"{dag.dag_id}: нет команды {name}")

    def test_flows_start_each_other_in_order(self):
        def starts(dag_id):
            return [t.kwargs["trigger_dag_id"] for t in self.dags[dag_id].tasks if "trigger_dag_id" in t.kwargs]
        self.assertEqual(starts("ingest_listings"), ["clean_listings"])
        self.assertEqual(starts("clean_listings"), ["build_marts"])
        self.assertEqual(starts("train_models"), ["forecast"])

    def test_collection_is_skipped_without_enabled_sources(self):
        ingest = next(t for t in self.dags["ingest_listings"].tasks if t.task_id == "ingest")
        self.assertIn('[ -n "$GEODOM_SOURCES" ] ||', ingest.kwargs["bash_command"])
        self.assertIn("exit 99", ingest.kwargs["bash_command"])
        for dag_id, dag in self.dags.items():
            if dag_id != "ingest_listings":
                self.assertFalse([t for t in dag.tasks if "manage.py ingest" in t.kwargs.get("bash_command", "")])


class GuestPageCacheTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    @override_settings(PAGE_CACHE_SECONDS=300)
    def test_guests_get_cached_page_until_data_changes(self):
        from realty import maps
        with mock.patch("realty.views.maps.build", wraps=maps.build) as build:
            self.client.get("/map/")
            self.client.get("/map/")
            self.assertEqual(build.call_count, 1)
            maps.invalidate()
            self.client.get("/map/")
            self.assertEqual(build.call_count, 2)

    @override_settings(PAGE_CACHE_SECONDS=300)
    def test_signed_in_users_always_get_fresh_page(self):
        from django.contrib.auth.models import User
        from realty import maps
        self.client.force_login(User.objects.create_user("u", password="x"))
        with mock.patch("realty.views.maps.build", wraps=maps.build) as build:
            self.client.get("/map/")
            self.client.get("/map/")
            self.assertEqual(build.call_count, 2)
