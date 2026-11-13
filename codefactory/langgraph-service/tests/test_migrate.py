from pathlib import Path
from unittest.mock import MagicMock

import pytest

from langgraph_service.storage.migrate import (
    INFERENCE_COMPUTE_SELECTION_MIGRATION_FILES,
    INFERENCE_CPU_REQUEST_MIGRATION_FILES,
    INFERENCE_UNSCHEDULABLE_MEMORY_MIGRATION_FILES,
    AGENT_ROSTER_INSTANCE_ASSIGNMENTS_MIGRATION_FILES,
    INFERENCE_CONTEXT_SIZE_MIGRATION_FILES,
    INFERENCE_MEMORY_REQUEST_MIGRATION_FILES,
    INFERENCE_RESOURCE_SELECTION_MIGRATION_FILES,
    GLOBAL_MODEL_DOWNLOADS_MIGRATION_FILES,
    INFERENCE_INSTANCE_LIFECYCLE_MIGRATION_FILES,
    INFERENCE_MODEL_APPLY_MIGRATION_FILES,
    INFERENCE_WORKLOAD_LIFECYCLE_SETUP_MIGRATION_FILES,
    INFERENCE_WORKLOAD_LIFECYCLE_MIGRATION_FILES,
    INCREMENTAL_MIGRATION_FILES,
    MIGRATION_FILES,
    MULTIPLE_INFERENCE_INSTANCES_MIGRATION_FILES,
    _apply_migrations,
    _migration_files,
)


def _migration_directory(tmp_path, filenames):
    for filename in filenames:
        (tmp_path / filename).touch()
    return tmp_path


def test_full_profile_selects_all_migrations_in_fresh_install_order(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert tuple(path.name for path in _migration_files("full", directory)) == (
        MIGRATION_FILES
    )


def test_incremental_profile_selects_only_migrations_009_through_012(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("inference-009-012", directory))
        == INCREMENTAL_MIGRATION_FILES
    )


def test_multiple_instance_profile_selects_only_migration_012(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert tuple(
        path.name for path in _migration_files("inference-012", directory)
    ) == (MULTIPLE_INFERENCE_INSTANCES_MIGRATION_FILES)


def test_inference_workload_lifecycle_profile_selects_only_migration_016(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("inference-016", directory))
        == INFERENCE_WORKLOAD_LIFECYCLE_MIGRATION_FILES
    )


def test_inference_workload_lifecycle_setup_profile_selects_migrations_015_then_016(
    tmp_path,
):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("inference-015-016", directory))
        == INFERENCE_WORKLOAD_LIFECYCLE_SETUP_MIGRATION_FILES
    )


def test_inference_runtime_options_profile_selects_only_migration_017(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert tuple(
        path.name for path in _migration_files("inference-017", directory)
    ) == ("017_inference_runtime_options.sql",)


def test_inference_compute_selection_profile_selects_only_migration_018(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("inference-018", directory))
        == INFERENCE_COMPUTE_SELECTION_MIGRATION_FILES
    )


def test_inference_resource_selection_profile_selects_only_migration_019(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("inference-019", directory))
        == INFERENCE_RESOURCE_SELECTION_MIGRATION_FILES
    )


def test_inference_context_size_profile_selects_only_migration_020(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("inference-020", directory))
        == INFERENCE_CONTEXT_SIZE_MIGRATION_FILES
    )


def test_inference_memory_request_profile_selects_only_migration_021(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("inference-021", directory))
        == INFERENCE_MEMORY_REQUEST_MIGRATION_FILES
    )


def test_inference_context_without_profile_cap_selects_only_migration_022(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert tuple(
        path.name for path in _migration_files("inference-022", directory)
    ) == ("022_inference_context_without_profile_cap.sql",)


def test_inference_cpu_request_profile_selects_only_migration_023(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("inference-023", directory))
        == INFERENCE_CPU_REQUEST_MIGRATION_FILES
    )


def test_cpu_request_migration_removes_only_cpu_profile_thread_cap():
    migration = (
        Path(__file__).parents[1] / "migrations" / "023_inference_cpu_request.sql"
    ).read_text(encoding="utf-8")

    assert "threads >= 1" in migration
    assert "gpu_count = 0 OR threads <= 8" in migration
    assert "Insufficient CPU is available on eligible nodes." in migration


def test_context_migration_keeps_only_the_positive_minimum():
    migration = (
        Path(__file__).parents[1]
        / "migrations"
        / "022_inference_context_without_profile_cap.sql"
    ).read_text(encoding="utf-8")

    assert "DROP CONSTRAINT inference_instance_context_size_check" in migration
    assert "CHECK (context_size >= 512)" in migration
    assert "2147483647" not in migration


def test_resource_selection_migration_preserves_existing_compute_settings():
    migration = (
        Path(__file__).parents[1]
        / "migrations"
        / "019_inference_resource_selections.sql"
    ).read_text(encoding="utf-8")

    assert "SET cpu_enabled = compute_type = 'cpu'" in migration
    assert (
        "threads = CASE WHEN compute_type = 'cpu' THEN threads ELSE NULL END"
        in migration
    )
    assert migration.index("SET cpu_enabled = compute_type = 'cpu'") < migration.index(
        "DROP COLUMN compute_type"
    )


def test_fresh_inference_configuration_migration_does_not_seed_instances():
    migration = (
        Path(__file__).parents[1] / "migrations" / "009_inference_instance_config.sql"
    )

    assert "INSERT INTO langgraph_service.inference_instance_config" not in (
        migration.read_text(encoding="utf-8")
    )


def test_global_model_downloads_profile_selects_only_migration_013(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("inference-013", directory))
        == GLOBAL_MODEL_DOWNLOADS_MIGRATION_FILES
    )


def test_inference_model_apply_profile_selects_only_migration_014(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("inference-014", directory))
        == INFERENCE_MODEL_APPLY_MIGRATION_FILES
    )


def test_inference_instance_lifecycle_profile_selects_only_migration_015(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("inference-015", directory))
        == INFERENCE_INSTANCE_LIFECYCLE_MIGRATION_FILES
    )


def test_migration_profile_fails_before_execution_if_a_file_is_missing(tmp_path):
    directory = _migration_directory(tmp_path, INCREMENTAL_MIGRATION_FILES[:-1])

    with pytest.raises(FileNotFoundError, match="012_multiple_inference_instances.sql"):
        _migration_files("inference-009-012", directory)


def test_migration_profile_rejects_an_invalid_registered_order(tmp_path):
    directory = _migration_directory(tmp_path, INCREMENTAL_MIGRATION_FILES)

    with pytest.raises(ValueError, match="migration order is invalid"):
        _migration_files(
            "inference-009-012",
            directory,
            registered_files=tuple(reversed(INCREMENTAL_MIGRATION_FILES)),
        )


def test_each_migration_is_applied_in_its_own_transaction(monkeypatch, tmp_path):
    migrations = tuple(tmp_path / filename for filename in INCREMENTAL_MIGRATION_FILES)
    applied = []
    monkeypatch.setattr(
        "langgraph_service.storage.migrate._apply_sql_file",
        lambda _connection, path: applied.append(path),
    )
    connection = MagicMock()

    _apply_migrations(connection, migrations)

    assert connection.transaction.call_count == len(migrations)
    assert applied == list(migrations)


def test_human_feedback_reply_migration_follows_review_event_migration():
    review_event_index = MIGRATION_FILES.index("005_github_review_event.sql")

    assert (
        MIGRATION_FILES[review_event_index + 1] == "006_github_human_feedback_reply.sql"
    )


def test_agent_repair_request_migration_follows_feedback_reply_migration():
    feedback_reply_index = MIGRATION_FILES.index("006_github_human_feedback_reply.sql")

    assert (
        MIGRATION_FILES[feedback_reply_index + 1]
        == "007_github_agent_repair_requested.sql"
    )


def test_inference_instance_and_rollout_migrations_are_registered_in_order():
    assert MIGRATION_FILES[-18:] == (
        "008_langgraph_model_profile.sql",
        "009_inference_instance_config.sql",
        "010_inference_model_downloads.sql",
        "011_inference_model_rollouts.sql",
        "012_multiple_inference_instances.sql",
        "013_global_model_downloads.sql",
        "014_inference_model_apply.sql",
        "015_inference_instance_lifecycle.sql",
        "016_inference_workload_lifecycle.sql",
        "017_inference_runtime_options.sql",
        "018_explicit_inference_compute.sql",
        "019_inference_resource_selections.sql",
        "020_large_inference_context.sql",
        "021_inference_memory_request.sql",
        "022_inference_context_without_profile_cap.sql",
        "023_inference_cpu_request.sql",
        "024_inference_unschedulable_memory.sql",
        "025_agent_roster_instance_assignments.sql",
    )


def test_inference_unschedulable_memory_profile_selects_only_migration_024(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("inference-024", directory))
        == INFERENCE_UNSCHEDULABLE_MEMORY_MIGRATION_FILES
    )


def test_agent_roster_profile_selects_only_migration_025(tmp_path):
    directory = _migration_directory(tmp_path, MIGRATION_FILES)

    assert (
        tuple(path.name for path in _migration_files("agent-roster-025", directory))
        == AGENT_ROSTER_INSTANCE_ASSIGNMENTS_MIGRATION_FILES
    )


def test_agent_roster_migration_only_adds_a_missing_empty_instance_map():
    migration = (
        Path(__file__).parents[1]
        / "migrations"
        / "025_agent_roster_instance_assignments.sql"
    ).read_text(encoding="utf-8")

    assert "jsonb_set(" in migration
    assert "'{instance_assignments}'" in migration
    assert "'{}'::jsonb" in migration
    assert "NOT (roster_document ? 'instance_assignments')" in migration
    assert "revision =" not in migration
