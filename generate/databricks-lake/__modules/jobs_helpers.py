"""Job planning helpers for Databricks bundle job template payloads."""

from __future__ import annotations

import heapq
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path
from typing import Any

from datam8.model import Model

from metadata_utils import MetadataResolver


def _safe_name(value: str, *, lower: bool = False) -> str:
    """
    Produce a filesystem-safe token by replacing non-alphanumeric characters with underscores.

    Args:
        value: Arbitrary input string.
        lower: When True, force the result to lowercase.

    Returns:
        A sanitized identifier suitable for task/job keys.
    """
    if not value:
        return "default"
    name = re.sub(r"[^A-Za-z0-9]+", "_", value)
    name = re.sub(r"_+", "_", name).strip("_")
    return name.lower() if lower else name


def _slug(value: str) -> str:
    """Shortcut to `_safe_name` that always returns lowercase tokens."""
    return _safe_name(value, lower=True)


def _zone_title(zone_name: str) -> str:
    """Convert a zone name such as `core_sales` into a human-friendly label."""
    if not zone_name:
        return "Zone"
    return zone_name.replace("_", " ").title()


@dataclass
class EntityJobInfo:
    """Aggregated metadata required to emit create/load tasks for a single entity."""

    entity_id: int
    locator: Any
    name: str
    display_name: str
    zone_name: str
    zone_folder: str
    zone_display: str
    product_dir: str
    product_display: str
    module_dirs: tuple[str, ...]
    module_display: str
    subfolders: tuple[str, ...]
    job_value: str | None
    job_config: dict[str, Any] | None
    ddl_notebook: str
    dml_notebook: str
    raw_sources: list[dict[str, Any]]
    dependencies: set[int]
    load_dependencies: set[int]


@dataclass
class ModuleGroup:
    """
    Container holding all entities for a zone/product/module combination.

    Grouping keeps the model hierarchy intact while zone tasks are assembled.
    """

    zone_name: str
    zone_folder: str
    zone_display: str
    product_dir: str
    product_display: str
    module_dirs: tuple[str, ...]
    module_display: str
    entities: list[EntityJobInfo] = field(default_factory=list)


@dataclass
class LoadJobGroup:
    """Typed container for entities sharing the same load job value."""

    job_value: str
    job_config: dict[str, Any] | None
    entities: list[EntityJobInfo] = field(default_factory=list)


class JobsPlanner:
    """
    Prepare job metadata (create/load) for the Databricks lake generator.

    The planner shapes raw model metadata into hierarchical structures (module, zone, global)
    that the payload layer later renders as YAML job definitions.
    """

    ZONE_ORDER = ["raw", "stage", "core", "curated"]

    def __init__(self, model: Model, resolver: MetadataResolver, *, modelled_zones: set[str]):
        """Initialise the planner with the DM8 model and metadata resolver."""
        self.model = model
        self.resolver = resolver
        self.modelled_zones = modelled_zones
        raw_zone = resolver.zone_by_name("raw")
        if raw_zone:
            self.raw_zone_folder = resolver.zone_folder_name(raw_zone)
            self.raw_zone_display = raw_zone.display_name or _zone_title(raw_zone.name)
        else:
            self.raw_zone_folder = "raw"
            self.raw_zone_display = _zone_title("raw")

    # ------------------------------------------------------------------ public
    def build(self) -> dict[str, Any]:
        """Return the complete create/load plan with zone and orchestration jobs."""
        modules = self._group_modules()
        create_plan = self._build_create_plan(modules)
        load_plan = self._build_load_plan(modules)
        return {
            "create_all": create_plan.get("create_all"),
            "create_zones": create_plan.get("create_zones", []),
            "load_all": load_plan.get("load_all"),
            "load_jobs": load_plan.get("load_jobs", []),
        }

    # ----------------------------------------------------------- build helpers
    def _group_modules(self) -> dict[tuple[str, str, tuple[str, ...]], ModuleGroup]:
        """Bucket entities by zone/product/module to simplify downstream planning."""
        modules: dict[tuple[str, str, tuple[str, ...]], ModuleGroup] = {}
        for info in self._collect_entities():
            module_key = (info.zone_name, info.product_dir, info.module_dirs)
            module = modules.get(module_key)
            if module is None:
                module = ModuleGroup(
                    zone_name=info.zone_name,
                    zone_folder=info.zone_folder,
                    zone_display=info.zone_display,
                    product_dir=info.product_dir,
                    product_display=info.product_display,
                    module_dirs=info.module_dirs,
                    module_display=info.module_display,
                )
                modules[module_key] = module
            module.entities.append(info)
        return modules

    def _collect_entities(self) -> list[EntityJobInfo]:
        """Expand model entities and their raw sources into job-friendly descriptors."""
        entities: list[EntityJobInfo] = []
        seen_raw_tables: set[tuple[str, tuple[str, ...], str]] = set()
        raw_entity_counter = 10_000_000
        for locator, wrapper in self.model.modelEntities.items():
            if not locator.folders:
                continue

            zone_meta = self.resolver.zone_from_folder(locator.folders[0])
            if zone_meta is None or zone_meta.name not in self.modelled_zones:
                continue

            entity = wrapper.entity
            entity_id = getattr(entity, "id", None)
            if entity_id is None:
                continue

            zone_folder = self.resolver.zone_folder_name(zone_meta)
            zone_display = zone_meta.display_name or _zone_title(zone_meta.name)

            subfolders = tuple(locator.folders[1:])
            product_dir = subfolders[0] if subfolders else "General"
            product_info = (
                self.resolver.folder_info(tuple(locator.folders[:2]))
                if len(locator.folders) >= 2
                else None
            )
            product_display = product_info.name if product_info else product_dir

            module_dirs = subfolders[1:] if len(subfolders) > 1 else ()
            module_info = (
                self.resolver.folder_info(tuple(locator.folders[:3]))
                if len(locator.folders) >= 3
                else None
            )
            module_display = module_info.name if module_info else (module_dirs[-1] if module_dirs else "General")

            job_value = self.resolver.resolve_property(locator, wrapper.entity, "jobs")
            job_config = self.resolver.job_definition(job_value) if job_value else None

            ddl_notebook = self._notebook_path(zone_folder, "ddl", subfolders, f"{locator.entityName}.py")
            dml_notebook = self._notebook_path(zone_folder, "dml", subfolders, f"{locator.entityName}.py")
            raw_sources = self.resolver.raw_sources(locator, wrapper.entity)
            dependencies = set(self.resolver.entity_dependencies(wrapper.entity))
            load_dependencies = set(self.resolver.entity_load_dependencies(wrapper.entity))

            entities.append(
                EntityJobInfo(
                    entity_id=entity_id,
                    locator=locator,
                    name=entity.name,
                    display_name=entity.displayName or entity.name,
                    zone_name=zone_meta.name,
                    zone_folder=zone_folder,
                    zone_display=zone_display,
                    product_dir=product_dir,
                    product_display=product_display,
                    module_dirs=module_dirs,
                    module_display=module_display,
                    subfolders=subfolders,
                    job_value=job_value,
                    job_config=job_config,
                    ddl_notebook=ddl_notebook,
                    dml_notebook=dml_notebook,
                    raw_sources=raw_sources,
                    dependencies=dependencies,
                    load_dependencies=load_dependencies,
                )
            )

            if not raw_sources or zone_meta.name == "raw":
                continue

            for index, raw_source in enumerate(raw_sources, start=1):
                raw_table_name = raw_source.get("table_name")
                if not raw_table_name:
                    continue
                raw_key = (product_dir, module_dirs, raw_table_name)
                if raw_key in seen_raw_tables:
                    continue
                seen_raw_tables.add(raw_key)
                raw_entity_counter += 1
                raw_display = raw_source.get("display_name") or raw_table_name
                entities.append(
                    EntityJobInfo(
                        entity_id=raw_entity_counter,
                        locator=locator,
                        name=raw_table_name,
                        display_name=raw_display,
                        zone_name="raw",
                        zone_folder=self.raw_zone_folder,
                        zone_display=self.raw_zone_display,
                        product_dir=product_dir,
                        product_display=product_display,
                        module_dirs=module_dirs,
                        module_display=module_display,
                        subfolders=subfolders,
                        job_value=None,
                        job_config=None,
                        ddl_notebook=self._notebook_path(
                            self.raw_zone_folder,
                            "ddl",
                            subfolders,
                            f"{raw_table_name}.py",
                        ),
                        dml_notebook=self._notebook_path(
                            self.raw_zone_folder,
                            "dml",
                            subfolders,
                            f"{raw_table_name}.py",
                        ),
                        raw_sources=[],
                        dependencies=set(),
                        load_dependencies=set(),
                    )
                )
        return entities

    # -------------------------------------------------------------- create plan
    def _build_create_plan(self, modules: dict[tuple[str, str, tuple[str, ...]], ModuleGroup]) -> dict[str, Any]:
        """Derive model-dependent entity tasks and the ordered zone creation job."""
        zone_map: dict[str, list[ModuleGroup]] = defaultdict(list)
        for module in modules.values():
            zone_map[module.zone_name].append(module)

        create_zones: list[dict[str, Any]] = []
        create_all = self.resolver.job_definition("create_all") or {}
        create_cluster = create_all.get("cluster") or {}
        default_cluster_variable = (
            None if create_cluster.get("serverless") else create_cluster.get("variable_name")
        )
        if not create_cluster:
            default_cluster_variable = self.resolver.default_cluster_variable_name()

        for zone_name in self.ZONE_ORDER:
            zone_modules = zone_map.get(zone_name, [])
            if not zone_modules:
                continue

            zone_modules.sort(key=lambda module: (module.product_display.lower(), module.module_display.lower()))

            zone_tasks: list[dict[str, Any]] = []
            for module in zone_modules:
                for entity in sorted(module.entities, key=lambda item: item.display_name.lower()):
                    zone_tasks.append(
                        {
                            "task_key": self._task_key([entity.zone_name, entity.product_dir, *entity.module_dirs, entity.name]),
                            "notebook_path": entity.ddl_notebook,
                        }
                    )

            zone_job_key = self._job_key(["Create", zone_name, "tables"])
            zone_folder_dir = zone_modules[0].zone_folder.lower()
            zone_output_path = Path("jobs", zone_folder_dir, f"Create_{_slug(zone_name)}.yml")

            create_zones.append(
                {
                    "job_key": zone_job_key,
                    "job_name": f"Create {zone_modules[0].zone_display} Tables",
                    "zone_name": zone_name,
                    "tasks": zone_tasks,
                    "cluster_variable": default_cluster_variable,
                    "serverless": bool(create_cluster.get("serverless")),
                    "environment_version": create_cluster.get("environment_version", "6"),
                    "output_path": zone_output_path,
                }
            )

        create_all = None
        if create_zones:
            tasks = []
            previous_zone_job = None
            for zone_job in create_zones:
                task = {
                    "task_key": zone_job["job_key"],
                    "job_ref": zone_job["job_key"],
                }
                if previous_zone_job:
                    task["depends_on"] = [previous_zone_job]
                tasks.append(task)
                previous_zone_job = zone_job["job_key"]

            create_display = (self.resolver.job_definition("create_all") or {}).get("display_name", "Create All")
            create_all = {
                "job_key": "Create_All_Tables",
                "job_name": create_display,
                "tasks": tasks,
                "output_path": Path("jobs", "create_all_tables.yml"),
            }

        return {
            "create_all": create_all,
            "create_zones": create_zones,
        }

    # --------------------------------------------------------------- load plan
    def _build_load_plan(self, modules: dict[tuple[str, str, tuple[str, ...]], ModuleGroup]) -> dict[str, Any]:
        """Build one layer-spanning load job per modeled jobs property value."""
        all_entities = [entity for module in modules.values() for entity in module.entities if entity.job_value]
        entity_map = {entity.entity_id: entity for entity in all_entities}
        raw_owners: dict[str, str] = {}
        for entity in all_entities:
            if entity.zone_name != "stage":
                continue
            for raw_source in entity.raw_sources:
                table_name = raw_source.get("table_name") or entity.name
                raw_key = self._raw_notebook_path(entity, table_name)
                owner = raw_owners.setdefault(raw_key, entity.job_value)
                if owner != entity.job_value:
                    raise ValueError(f"{raw_key}: external raw data is assigned to multiple model jobs; model the source in one job and reference its modeled dataset from other jobs")
        job_groups: dict[str, LoadJobGroup] = {}
        for entity in all_entities:
            group = job_groups.get(entity.job_value)
            if group is None:
                group = LoadJobGroup(job_value=entity.job_value, job_config=entity.job_config)
                job_groups[entity.job_value] = group
            group.entities.append(entity)

        job_keys = {
            job_value: self._job_key(["Load", job_value])
            for job_value in job_groups
        }
        load_jobs: list[dict[str, Any]] = []
        for job_value in sorted(job_groups):
            group = job_groups[job_value]
            entities = group.entities
            if not entities:
                continue

            job_config = group.job_config or self.resolver.job_definition(job_value) or {}
            job_display = job_config.get("display_name", job_value)
            cluster_variable = None
            cluster_data = job_config.get("cluster") if job_config else None
            if cluster_data:
                cluster_variable = None if cluster_data.get("serverless") else cluster_data.get("variable_name")
            else:
                cluster_variable = self.resolver.default_cluster_variable_name()
            schedule_info = job_config.get("schedule") or {}
            cron_expression = self._format_cron(schedule_info.get("cron"))

            job = self._build_load_job(
                job_value=job_value,
                job_display=job_display,
                entities=entities,
                cluster_variable=cluster_variable,
                entity_map=entity_map,
                job_keys=job_keys,
            )
            if not job:
                continue
            job["serverless"] = bool(cluster_data and cluster_data.get("serverless"))
            job["environment_version"] = (cluster_data or {}).get("environment_version", "6")

            job["job_key"] = job_keys[job_value]
            job["schedule"] = (
                {"cron_expression": cron_expression, "timezone_id": "Europe/Amsterdam"}
                if cron_expression else None
            )
            job["output_path"] = Path("jobs", f"load_{_slug(job_value)}.yml")
            job["upstream_job_dependencies"] = sorted(job["upstream_job_dependencies"])
            load_jobs.append(job)

        return {
            "load_jobs": load_jobs,
        }

    def _build_load_job(
        self,
        *,
        job_value: str,
        job_display: str,
        entities: list[EntityJobInfo],
        cluster_variable: str | None,
        entity_map: dict[int, EntityJobInfo],
        job_keys: dict[str, str],
    ) -> dict[str, Any] | None:
        """Build the task graph for a specific job value, including raw prerequisites."""
        entity_task_keys: dict[int, str] = {}
        for entity in entities:
            key_parts = [
                entity.zone_name,
                entity.product_dir,
                *entity.module_dirs,
                entity.name,
            ]
            entity_task_keys[entity.entity_id] = self._task_key(key_parts)

        raw_tasks: list[dict[str, Any]] = []
        raw_task_lookup: dict[int, list[str]] = defaultdict(list)
        seen_raw_keys: set[str] = set()

        upstream_job_values = {
            entity_map[parent].job_value
            for entity in entities
            for parent in entity.load_dependencies
            if parent in entity_map and entity_map[parent].job_value != job_value
        }
        for entity in entities:
            if entity.zone_name != "stage":
                continue
            for raw_source in sorted(entity.raw_sources, key=lambda src: (src.get("table_name") or entity.name).lower()):
                table_name = raw_source.get("table_name") or entity.name
                raw_key = self._task_key(["raw", entity.name, table_name])
                if raw_key in seen_raw_keys:
                    raw_task_lookup[entity.entity_id].append(raw_key)
                    continue
                seen_raw_keys.add(raw_key)
                raw_tasks.append(
                    {
                        "task_key": raw_key,
                        "notebook_path": self._raw_notebook_path(entity, table_name),
                        "depends_on": ["Start_Load"],
                        "job_cluster_key": cluster_variable,
                    }
                )
                raw_task_lookup[entity.entity_id].append(raw_key)

        ordered_entities = self._topological_sort(entities)

        entity_tasks: list[dict[str, Any]] = []
        complete_dependencies: list[str] = []

        for entity in ordered_entities:
            task_key = entity_task_keys[entity.entity_id]
            dependency_keys = [
                entity_task_keys[dep]
                for dep in sorted(entity.load_dependencies)
                if dep in entity_task_keys
            ]
            depends_on = self._unique(
                ["Start_Load", *raw_task_lookup.get(entity.entity_id, []), *dependency_keys]
            )

            entity_tasks.append(
                {
                    "task_key": task_key,
                    "notebook_path": entity.dml_notebook,
                    "depends_on": depends_on,
                    "job_cluster_key": cluster_variable,
                }
            )
            complete_dependencies.append(task_key)

        if not (entity_tasks or raw_tasks):
            return None

        return {
            "job_key": self._job_key(["Load", job_value]),
            "job_name": job_display,
            "job_value": job_value,
            "cluster_variable": cluster_variable,
            "raw_tasks": raw_tasks,
            "upstream_job_dependencies": {job_keys[value] for value in upstream_job_values},
            "entity_tasks": entity_tasks,
            "complete_dependencies": complete_dependencies,
        }

    # --------------------------------------------------------------- utilities
    def _notebook_path(self, zone_folder: str, category: str, subfolders: tuple[str, ...], name: str) -> str:
        """Return the workspace-relative path for an entity notebook (without the workspace prefix)."""
        stem = Path(name).stem if name else ""
        parts = [zone_folder, category, *subfolders, stem]
        return "/".join(part for part in parts if part)

    def _raw_notebook_path(self, entity: EntityJobInfo, table_name: str) -> str:
        """Return the relative path for a raw ingestion notebook."""
        stem = Path(table_name).stem if table_name else ""
        parts = [self.raw_zone_folder, "dml", *entity.subfolders, stem]
        return "/".join(part for part in parts if part)

    def _job_key(self, parts: list[str]) -> str:
        """Compose a deterministic job key from the provided fragments."""
        return "_".join(_safe_name(part) for part in parts if part)

    def _task_key(self, parts: list[str]) -> str:
        """Compute a unique task key derived from meaningful path fragments."""
        tokens = [_slug(part) for part in parts if part]
        return "_".join(tokens) if tokens else "task"

    def _format_cron(self, cron_value: Any) -> str | None:
        """Translate a two-part cron expression into Quartz format when needed."""
        if not cron_value:
            return None
        cron = str(cron_value).strip()
        if not cron:
            return None
        parts = cron.split()
        if len(parts) == 2:
            minute, hour = parts
            return f"0 {minute} {hour} * * ?"
        return cron

    @staticmethod
    def _unique(values: Iterable[str]) -> list[str]:
        """Return the values without duplicates while preserving encounter order."""
        seen: set[str] = set()
        result: list[str] = []
        for value in values:
            if not value:
                continue
            if value in seen:
                continue
            seen.add(value)
            result.append(value)
        return result

    def _topological_sort(self, entities: list[EntityJobInfo]) -> list[EntityJobInfo]:
        """Order entities so dependencies run first; reject cyclic models."""
        if len(entities) <= 1:
            return entities

        entity_map = {entity.entity_id: entity for entity in entities}
        indegree = {entity.entity_id: 0 for entity in entities}
        adjacency = {entity.entity_id: set() for entity in entities}

        for entity in entities:
            for dep in entity.load_dependencies:
                if dep in adjacency:
                    adjacency[dep].add(entity.entity_id)
                    indegree[entity.entity_id] += 1

        sort_keys = {eid: (entity.zone_name, entity.display_name.lower()) for eid, entity in entity_map.items()}
        # The previous stable sort kept equally ranked entities in ready-queue
        # insertion order. Use an increasing ticket, not the entity ID, for ties.
        ticket = count()
        ready = [(sort_keys[eid], next(ticket), eid) for eid, degree in indegree.items() if degree == 0]
        heapq.heapify(ready)

        ordered: list[EntityJobInfo] = []
        while ready:
            _, _, current_id = heapq.heappop(ready)
            ordered.append(entity_map[current_id])
            for neighbour in sorted(adjacency[current_id], key=sort_keys.__getitem__):
                indegree[neighbour] -= 1
                if indegree[neighbour] == 0:
                    heapq.heappush(ready, (sort_keys[neighbour], next(ticket), neighbour))

        if len(ordered) != len(entities):
            raise ValueError("Cycle in modeled load dependencies")
        return ordered
