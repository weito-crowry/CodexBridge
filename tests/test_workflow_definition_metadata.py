from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from codex_bridge.workflows.definitions import (
    DefinitionMetadataConflict,
    WorkflowDefinitionRepository,
)
from tests.test_workflow_definitions import VALID_YAML


def _create(repository: WorkflowDefinitionRepository, name: str):
    return repository.create(
        mutation_request_id=f"metadata-create-{name}",
        source_yaml=VALID_YAML.replace("definition-test", name),
        max_live_codex_jobs=1,
    )


def test_metadata_updates_do_not_change_immutable_revision_and_survive_restart(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "workflow-state"
    repository = WorkflowDefinitionRepository(state_root)
    saved = _create(repository, "metadata-stable")

    updated = repository.update_metadata(
        saved.definition_id,
        project_id="removed-project-key",
        title="  Named workflow  ",
        expected_version=0,
    )

    assert updated.project_id == "removed-project-key"
    assert updated.title == "Named workflow"
    assert updated.version == 1
    assert repository.get(saved.definition_id) == saved
    assert repository.get(saved.definition_id).etag == saved.etag
    assert not (state_root / "definition_metadata.sqlite").samefile(
        state_root / "definitions.sqlite"
    )
    with pytest.raises(DefinitionMetadataConflict):
        repository.update_metadata(
            saved.definition_id,
            project_id="another-project",
            title="Other title",
            expected_version=0,
        )

    restarted = WorkflowDefinitionRepository(state_root)
    assert restarted.get_metadata(saved.definition_id) == updated


def test_project_filter_applies_before_paging_and_unknown_projects_are_unassigned(
    tmp_path: Path,
) -> None:
    repository = WorkflowDefinitionRepository(tmp_path / "workflow-state")
    older = _create(repository, "metadata-oldest")
    removed = _create(repository, "metadata-removed")
    unlinked = _create(repository, "metadata-unlinked")
    repository.update_metadata(
        older.definition_id,
        project_id="active-project",
        title=None,
        expected_version=0,
    )
    repository.update_metadata(
        removed.definition_id,
        project_id="removed-project-key",
        title="Retained title",
        expected_version=0,
    )

    project_page = repository.list(
        limit=1,
        project_id="active-project",
        known_project_ids=("active-project",),
    )
    unassigned_page = repository.list(
        limit=2,
        unassigned=True,
        known_project_ids=("active-project",),
    )

    assert [item.definition_id for item in project_page.items] == [older.definition_id]
    assert {item.definition_id for item in unassigned_page.items} == {
        removed.definition_id,
        unlinked.definition_id,
    }
    removed_summary = next(
        item for item in unassigned_page.items if item.definition_id == removed.definition_id
    )
    assert removed_summary.project_id == "removed-project-key"
    assert removed_summary.title == "Retained title"


def test_metadata_compare_and_swap_allows_only_one_concurrent_writer(tmp_path: Path) -> None:
    repository = WorkflowDefinitionRepository(tmp_path / "workflow-state")
    saved = _create(repository, "metadata-race")
    barrier = Barrier(2)

    def update(title: str) -> str:
        barrier.wait()
        try:
            result = repository.update_metadata(
                saved.definition_id,
                project_id=None,
                title=title,
                expected_version=0,
            )
            return f"saved:{result.title}"
        except DefinitionMetadataConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(update, ("first", "second")))

    assert sum(item.startswith("saved:") for item in results) == 1
    assert results.count("conflict") == 1
