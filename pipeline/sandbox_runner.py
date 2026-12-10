"""Read-only, network-isolated Docker execution with structured pytest evidence."""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, asdict
from pathlib import Path

IMAGE = "synthetic-rl-eval:local"
ROOT = Path(__file__).resolve().parents[1]
SUPPLIED_TESTS = "/workspace/tests_supplied"
GENERATED_TESTS = "/workspace/tests_generated"
TEST_PATHS = [SUPPLIED_TESTS, GENERATED_TESTS]


@dataclass
class RunResult:
    argv: list[str]
    cwd: str
    returncode: int
    stdout: str
    stderr: str
    audit: dict

    def public(self) -> dict:
        return asdict(self)


def build_image() -> dict:
    argv = ["docker", "build", "--pull=false", "-t", IMAGE, str(ROOT)]
    result = subprocess.run(argv, cwd=ROOT, text=True, capture_output=True)
    image_id = None
    image_details = {}
    python_version = None
    if result.returncode == 0:
        inspected = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", IMAGE], cwd=ROOT, text=True, capture_output=True)
        if inspected.returncode == 0:
            image_id = inspected.stdout.strip()
        details = subprocess.run(["docker", "image", "inspect", "--format", "{{json .}}", IMAGE], cwd=ROOT, text=True, capture_output=True)
        if details.returncode == 0:
            try:
                data = json.loads(details.stdout)
                image_details = {"architecture": data.get("Architecture"), "os": data.get("Os"), "repo_digests": data.get("RepoDigests", [])}
            except json.JSONDecodeError:
                image_details = {"inspection_error": details.stdout + details.stderr}
        python_probe = subprocess.run(["docker", "run", "--rm", "--network", "none", "--read-only", IMAGE, "python", "--version"], cwd=ROOT, text=True, capture_output=True)
        if python_probe.returncode == 0:
            python_version = (python_probe.stdout + python_probe.stderr).strip()
    return {"argv": argv, "returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr, "image": IMAGE, "image_id": image_id, "image_details": image_details, "python_version": python_version}


def _parse_audit(stdout: str) -> dict:
    marker = "__RL_AUDIT_JSON__"
    lines = [line for line in stdout.splitlines() if marker in line]
    if not lines:
        return {"protocol_error": "pytest audit plugin did not emit a result record", "collected_nodeids": [], "collection_errors": [], "internal_errors": [], "test_reports": []}
    try:
        return json.loads(lines[-1].split(marker, 1)[1])
    except json.JSONDecodeError as exc:
        return {"protocol_error": f"invalid pytest audit JSON: {exc}", "collected_nodeids": [], "collection_errors": [], "internal_errors": [], "test_reports": []}


def pytest_run(mutant_path: Path | None = None, target_file: str | None = None) -> RunResult:
    argv = [
        "docker", "run", "--rm", "--network", "none", "--read-only",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m",
        "--env", "PYTHONDONTWRITEBYTECODE=1",
    ]
    if mutant_path is not None:
        if target_file not in {"target_repo/app.py", "target_repo/fetch_data.py"}:
            raise ValueError(f"Unsupported mutation target: {target_file}")
        filename = Path(target_file).name
        source = str(mutant_path.resolve())
        argv += ["-v", f"{source}:/backend/{filename}:ro", "-v", f"{source}:/workspace/target_repo/{filename}:ro"]
    argv += [
        IMAGE, "python", "-m", "pytest", "-q", "-p", "no:cacheprovider",
        "-p", "pipeline.pytest_audit", *TEST_PATHS,
    ]
    result = subprocess.run(argv, cwd=ROOT, text=True, capture_output=True)
    return RunResult(argv=argv, cwd=str(ROOT), returncode=result.returncode, stdout=result.stdout, stderr=result.stderr, audit=_parse_audit(result.stdout))


def run_reference() -> RunResult:
    return pytest_run()


def run_candidate(candidate_path: Path, target_file: str) -> RunResult:
    return pytest_run(candidate_path, target_file)
