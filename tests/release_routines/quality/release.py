from __future__ import annotations

import configparser
import os
import pathlib
import shlex
import subprocess

import pytest
from release_routines.lib import artifact_smoke, check_docs_links, python_support
from release_routines.lib.check_minimum_constraints import validate_minimum_constraints
from release_routines.lib.project_metadata import load_project

from tests._support.paths import REPO_ROOT
from tests.release_routines._support.install_targets import editable_extras


def _write_sql_function_doc(path: pathlib.Path, name: str, signature: str) -> None:
    path.write_text(
        f"[SQL functions index](index.md)\n\n# {name}\n\n```python\n{signature}\n```\n",
        encoding="utf-8",
    )


def test_sql_function_signature_check_accepts_exact_multiline_signature(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    def sample_sql_api(value: str, *, enabled: bool = True) -> str | None:
        return value if enabled else None

    monkeypatch.setattr(check_docs_links, "SQL_FUNCTIONS_ROOT", tmp_path)
    monkeypatch.setattr(
        check_docs_links.sql,
        "sample_sql_api",
        sample_sql_api,
        raising=False,
    )
    _write_sql_function_doc(
        tmp_path / "sample.md",
        "sample_sql_api",
        "sample_sql_api(\n    value: 'str',\n    *,\n"
        "    enabled: 'bool' = True,\n) -> 'str | None'",
    )
    failures: list[str] = []

    check_docs_links.check_sql_function_signatures(failures)

    assert failures == []


@pytest.mark.parametrize(
    "signature",
    [
        "sample_sql_api(value: 'str') -> 'str | None'",
        "sample_sql_api(*, enabled: 'bool' = True, value: 'str') -> 'str | None'",
        "sample_sql_api(value: 'str', *, enabled: 'bool' = False) -> 'str | None'",
        "sample_sql_api(value: 'str', *, enabled: 'bool' = True) -> 'str'",
    ],
)
def test_sql_function_signature_check_reports_contract_drift(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    signature: str,
) -> None:
    def sample_sql_api(value: str, *, enabled: bool = True) -> str | None:
        return value if enabled else None

    monkeypatch.setattr(check_docs_links, "SQL_FUNCTIONS_ROOT", tmp_path)
    monkeypatch.setattr(check_docs_links.sql, "sample_sql_api", sample_sql_api, raising=False)
    _write_sql_function_doc(tmp_path / "sample.md", "sample_sql_api", signature)
    failures: list[str] = []

    check_docs_links.check_sql_function_signatures(failures)

    assert len(failures) == 1
    assert "signature differs" in failures[0]


def test_sql_function_signature_check_reports_missing_export_and_malformed_block(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    def sample_sql_api(value: str) -> str:
        return value

    monkeypatch.setattr(check_docs_links, "SQL_FUNCTIONS_ROOT", tmp_path)
    monkeypatch.setattr(check_docs_links.sql, "sample_sql_api", sample_sql_api, raising=False)
    _write_sql_function_doc(tmp_path / "missing.md", "missing_sql_api", "missing_sql_api()")
    _write_sql_function_doc(tmp_path / "malformed.md", "sample_sql_api", "sample_sql_api(")
    failures: list[str] = []

    check_docs_links.check_sql_function_signatures(failures)

    assert any("not exported" in failure for failure in failures)
    assert any("invalid documented signature" in failure for failure in failures)


def test_repository_minimum_constraints_match_runtime_dependencies() -> None:
    project = load_project(REPO_ROOT / "pyproject.toml")
    dependencies = [str(requirement) for requirement in project["dependencies"]]
    constraints = (REPO_ROOT / "constraints" / "py310-min.txt").read_text(encoding="utf-8")

    assert validate_minimum_constraints(dependencies, constraints) == []


def test_github_test_matrix_installs_optional_tui_dependencies() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "compatibility.yml").read_text(
        encoding="utf-8"
    )

    assert workflow.count('-e "${{ matrix.install_target }}"') == 2
    policy = python_support.load_policy(REPO_ROOT)
    rows = python_support.compatibility_matrix(policy)["include"]
    required_extras = {"tui", "datalens", "clickhouse-native"}
    assert all(required_extras <= editable_extras(row["install_target"]) for row in rows)
    fast = (REPO_ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
    assert "tox -e coverage" in fast
    tox = (REPO_ROOT / "tox.ini").read_text(encoding="utf-8")
    configuration = configparser.ConfigParser(interpolation=None)
    configuration.read_string(tox)
    commands = configuration["testenv:coverage"]["commands_pre"].splitlines()
    editable_targets = [
        tokens[index + 1]
        for line in commands
        for tokens in [shlex.split(line)]
        for index, token in enumerate(tokens[:-1])
        if token in {"-e", "--editable"}
    ]
    assert any(required_extras <= editable_extras(target) for target in editable_targets)


def test_auth_integration_jobs_keep_mcp_out_of_airflow_environment() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "sql-integration.yml").read_text(
        encoding="utf-8"
    )
    auth_and_fault = workflow.split("  auth:", 1)[1].split("  stress:", 1)[0]
    auth_requirements = (REPO_ROOT / "integration" / "requirements-auth.txt").read_text(
        encoding="utf-8"
    )

    assert "integration/requirements-auth.txt" in auth_and_fault
    assert "agent_tools/requirements-mcp.txt" not in auth_and_fault
    assert "python -m pip check" in auth_and_fault
    assert "pytest-timeout>=2.4,<3" in auth_requirements


def test_minimum_constraint_validation_accepts_equivalent_zero_components() -> None:
    failures = validate_minimum_constraints(
        ["fsspec>=2024.2", "pyarrow>=14,<23"],
        "fsspec==2024.2.0\npyarrow==14.0.0\n",
    )

    assert failures == []


def test_minimum_constraint_validation_reports_missing_duplicate_mismatch_and_extra() -> None:
    failures = validate_minimum_constraints(
        ["alpha>=1.2,<2", "bravo>=3", "charlie>=4"],
        "alpha==1.3\nbravo==3\nbravo==3.0\ndelta==5\n",
    )

    assert "minimum constraint for 'alpha' is '1.3', expected lower bound '1.2'" in failures
    assert "runtime dependency 'bravo' must have exactly one minimum constraint" in "\n".join(
        failures
    )
    assert "minimum constraint is missing for runtime dependency 'charlie'" in failures
    assert "constraint 'delta' is not a direct runtime dependency" in failures


@pytest.mark.parametrize(
    "requirement",
    ["package<2", "package==1.0", "package>=1,>=2"],
)
def test_minimum_constraint_validation_requires_one_inclusive_lower_bound(
    requirement: str,
) -> None:
    failures = validate_minimum_constraints([requirement], "package==1\n")

    assert "must declare exactly one inclusive lower bound" in failures[0]


def test_minimum_constraint_validation_rejects_non_exact_constraint_lines() -> None:
    failures = validate_minimum_constraints(["package>=1"], "package>=1\n")

    assert "must be an exact name==version pin" in failures[0]
    assert "minimum constraint is missing" in failures[1]


def test_select_artifacts_requires_one_wheel_and_one_sdist(tmp_path: pathlib.Path) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "package-1.0.tar.gz").touch()
    (dist_dir / "package-1.0-py3-none-any.whl").touch()

    wheel, sdist = artifact_smoke._select_artifacts(dist_dir)

    assert wheel.name == "package-1.0-py3-none-any.whl"
    assert sdist.name == "package-1.0.tar.gz"

    (dist_dir / "unexpected.zip").touch()
    with pytest.raises(artifact_smoke.ArtifactSmokeError, match="unexpected"):
        artifact_smoke._select_artifacts(dist_dir)


def test_copy_project_source_excludes_local_and_generated_state(tmp_path: pathlib.Path) -> None:
    source = tmp_path / "project"
    source.mkdir()
    (source / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (source / ".connections").write_text("secret", encoding="utf-8")
    (source / ".git").mkdir()
    (source / ".git" / "config").write_text("ignored", encoding="utf-8")
    (source / "package.egg-info").mkdir()
    destination = tmp_path / "copy"

    artifact_smoke._copy_project_source(source, destination)

    assert (destination / "pyproject.toml").is_file()
    assert not (destination / ".connections").exists()
    assert not (destination / ".git").exists()
    assert not (destination / "package.egg-info").exists()


def test_run_artifact_smoke_publishes_only_checked_artifacts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    (project_root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    output_dir = tmp_path / "verified"
    commands: list[tuple[str, ...]] = []
    installed: list[str] = []

    def fake_run(
        command: list[str],
        *,
        cwd: pathlib.Path,
        capture_output: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del capture_output
        normalized = tuple(str(part) for part in command)
        commands.append(normalized)
        if normalized[1:3] == ("-m", "build"):
            dist_dir = pathlib.Path(normalized[normalized.index("--outdir") + 1])
            (dist_dir / "package-1.0-py3-none-any.whl").touch()
            (dist_dir / "package-1.0.tar.gz").touch()
        return subprocess.CompletedProcess(normalized, 0, stdout="", stderr="")

    monkeypatch.setattr(artifact_smoke, "_run", fake_run)
    monkeypatch.setattr(
        artifact_smoke,
        "_verify_installed_artifact",
        lambda artifact, workspace: installed.append(artifact.name),
    )

    artifacts = artifact_smoke.run_artifact_smoke(
        project_root=project_root,
        output_dir=output_dir,
    )

    assert artifacts == ["package-1.0-py3-none-any.whl", "package-1.0.tar.gz"]
    assert installed == artifacts
    assert sorted(path.name for path in output_dir.iterdir()) == sorted(artifacts)
    assert any(command[1:3] == ("-m", "twine") for command in commands)
    assert any(command[1:3] == ("-m", "check_wheel_contents") for command in commands)
    assert any(command[3:5] == ("--toplevel", "analytics_toolkit,atk") for command in commands)


def test_run_artifact_smoke_rejects_nonempty_output_before_build(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    output_dir = tmp_path / "dist"
    output_dir.mkdir()
    (output_dir / "old.whl").touch()
    called = False

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(artifact_smoke, "_run", fake_run)

    with pytest.raises(artifact_smoke.ArtifactSmokeError, match="must be empty"):
        artifact_smoke.run_artifact_smoke(
            project_root=tmp_path,
            output_dir=output_dir,
        )
    assert called is False


def test_verify_installed_artifact_checks_imports_pip_and_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    commands: list[tuple[str, ...]] = []

    def fake_run(
        command: list[str | pathlib.Path],
        *,
        cwd: pathlib.Path,
        capture_output: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del cwd, capture_output
        normalized = tuple(str(part) for part in command)
        commands.append(normalized)
        stdout = ""
        if normalized[-1] == "--help":
            stdout = f"usage: {pathlib.Path(normalized[0]).stem} [-h]"
        elif normalized[-2:] == ("sql", "support-matrix"):
            stdout = "Backend Dialect\ngp postgres"
        return subprocess.CompletedProcess(normalized, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(artifact_smoke, "_run", fake_run)

    artifact_smoke._verify_installed_artifact(tmp_path / "package.whl", tmp_path)

    command_text = "\n".join(" ".join(command) for command in commands)
    assert "-m pip install" in command_text
    assert "--no-cache-dir" not in command_text
    assert "-m pip check" in command_text
    assert "analytics_toolkit.ab_utils" in command_text
    assert "analytics_toolkit.sql_explorer" in command_text
    assert "package.whl[tui]" in command_text
    assert "package.whl[datalens]" in command_text
    assert "datalens_sdk" in command_text
    assert "bootstrap.ps1" in command_text
    assert "analytics_toolkit.sql_explorer.app" in command_text
    assert "'atk'" in command_text
    assert "analytics-toolkit --help" in command_text
    assert "atk --help" in command_text
    assert "atk tui --help" in command_text
    assert "analytics-toolkit sql support-matrix" in command_text


def test_precommit_matrix_rejects_invalid_parallelism_before_tool_setup(
    tmp_path: pathlib.Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_tox = bin_dir / "tox"
    fake_tox.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_tox.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "PRECOMMIT_PARALLELISM": "0",
    }

    result = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "release_routines" / "pre_commit_checks.sh"),
            "--matrix",
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 2
    assert "PRECOMMIT_PARALLELISM must be a positive integer" in result.stderr
