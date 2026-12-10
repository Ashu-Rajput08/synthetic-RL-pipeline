"""Standalone structural and behavioral validation for a benchmark output directory."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from pipeline.patch_utils import apply_unified_patch
from pipeline.sandbox_runner import IMAGE, run_candidate, run_reference

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = ROOT / "output" / "benchmark_v3"
PROTECTED = (ROOT / "target_repo", ROOT / "tests")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def input_inventory() -> dict[str, str]:
    result = {}
    for folder in PROTECTED:
        for path in sorted(folder.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                result[path.relative_to(ROOT).as_posix()] = sha(path.read_bytes())
    return result


def generated_test_inventory() -> dict[str, str]:
    folder = ROOT / "pipeline" / "verification_tests"
    return {path.relative_to(ROOT).as_posix(): sha(path.read_bytes()) for path in sorted(folder.rglob("*.py"))}


def load_jsonl(path: Path) -> list[dict]:
    result = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            raise ValueError(f"Blank JSONL record at {path.name}:{line_number}")
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON at {path.name}:{line_number}: {exc}") from exc
        if not isinstance(item, dict):
            raise ValueError(f"JSONL record is not an object at {path.name}:{line_number}")
        result.append(item)
    return result


def run_evidence(run, target_file: str, expected_nodes: set[str]) -> dict:
    audit = run.audit
    reports = audit.get("test_reports", [])
    calls = [item for item in reports if item.get("when") == "call" and item.get("outcome") == "failed"]
    setup = [item for item in reports if item.get("when") in {"setup", "teardown"} and item.get("outcome") == "failed"]
    markers = ("test_analysis.py", "test_backend_contract.py") if target_file.endswith("app.py") else ("test_fetch_data_contract.py",)
    relevant = [item for item in calls if any(marker in item["nodeid"] for marker in markers)]
    collected = set(audit.get("collected_nodeids", []))
    return {
        "clean_collection": not audit.get("protocol_error") and not audit.get("collection_errors") and not audit.get("internal_errors") and not setup and collected == expected_nodes,
        "all_failures_relevant": {x["nodeid"] for x in calls}.issubset({x["nodeid"] for x in relevant}),
        "failed_nodeids": sorted({x["nodeid"] for x in calls}),
        "relevant_failure_nodeids": sorted({x["nodeid"] for x in relevant}),
        "failure_types": sorted({x.get("exception_type") or "unknown" for x in relevant}),
        "collection_errors": audit.get("collection_errors", []),
        "setup_errors": setup,
        "protocol_error": audit.get("protocol_error"),
    }


def no_placeholder(value) -> bool:
    if isinstance(value, str):
        return "..." not in value
    if isinstance(value, list):
        return all(no_placeholder(item) for item in value)
    if isinstance(value, dict):
        return all(no_placeholder(item) for item in value.values())
    return True


def command_vectors(value) -> list[list[str]]:
    result = []
    if isinstance(value, dict):
        if isinstance(value.get("argv"), list):
            result.append(value["argv"])
        for key, child in value.items():
            if key != "argv":
                result.extend(command_vectors(child))
    elif isinstance(value, list):
        for child in value:
            result.extend(command_vectors(child))
    return result


def commands_are_exact(value) -> bool:
    commands = command_vectors(value)
    return bool(commands) and all(command and no_placeholder(command) for command in commands)


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def validate(dataset: Path) -> list[str]:
    errors: list[str] = []
    try:
        accepted = load_jsonl(dataset / "accepted_tasks.jsonl")
        rejected = load_jsonl(dataset / "rejected_candidates.jsonl")
        provenance = json.loads((dataset / "provenance.json").read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"Cannot read dataset inputs: {type(exc).__name__}: {exc}"]

    task_ids = [item.get("task_id") for item in accepted]
    expected_task_ids = [f"task-{index:05d}" for index in range(1, len(accepted) + 1)]
    if task_ids != expected_task_ids:
        errors.append("Accepted task IDs are not unique, sequential, and contiguous")
    candidate_ids = [item.get("candidate_id") for item in accepted + rejected]
    if len(candidate_ids) != len(set(candidate_ids)):
        errors.append("candidate_id values are not unique across accepted and rejected records")
    if len(accepted) + len(rejected) != provenance.get("candidate_count"):
        errors.append("Accepted plus rejected record count does not match provenance candidate_count")
    expected_fields = {"schema_version", "task_id", "candidate_id", "target_file", "difficulty", "mutations_applied", "prompt", "broken_code", "candidate_code_path", "golden_patch", "patch_path", "candidate_sha256", "clean_source_sha256", "verification", "verification_harness", "environment"}
    for row in accepted:
        if set(row) != expected_fields:
            errors.append(f"{row.get('task_id')}: accepted record schema mismatch: {sorted(set(row) ^ expected_fields)}")
        if not commands_are_exact(row):
            errors.append(f"{row.get('task_id')}: placeholder found in record")
    for row in rejected:
        required = {"candidate_id", "candidate_code_path", "target_file", "mutations", "candidate_sha256", "accepted", "rejection_reason"}
        if not required.issubset(row) or row.get("accepted") is not False or not row.get("rejection_reason"):
            errors.append(f"{row.get('candidate_id')}: rejected record is incomplete")
        has_outcome = bool(row.get("broken_verification") or row.get("combined_verification") or row.get("ablation"))
        if not has_outcome:
            errors.append(f"{row.get('candidate_id')}: rejected record has no test outcome or ablation evidence")
        if command_vectors(row) and not commands_are_exact(row):
            errors.append(f"{row.get('candidate_id')}: placeholder found in rejection record")

    expected_inputs = provenance.get("protected_input_sha256", {})
    actual_inputs = input_inventory()
    if actual_inputs != expected_inputs:
        errors.append("Protected target/test input hashes changed since generation")
    suite_hashes = provenance.get("test_suites", {})
    if generated_test_inventory() != suite_hashes.get("generated", {}):
        errors.append("Generated verification test hashes changed since generation")
    if not provenance.get("protected_inputs_unchanged") or not provenance.get("generated_verification_tests_unchanged"):
        errors.append("Generator did not record clean input and harness immutability checks")
    if provenance.get("generation_status") != "complete":
        errors.append(f"Generation status is {provenance.get('generation_status')!r}, not complete")

    accepted_candidate_ids = {item.get("candidate_id") for item in accepted}
    rejected_ids = {item.get("candidate_id") for item in rejected}
    patch_files = {p.name for p in (dataset / "patches").glob("*.patch")}
    expected_patch_names = {f"{task_id}.patch" for task_id in task_ids}
    if patch_files != expected_patch_names:
        errors.append("Patch directory does not exactly match accepted task IDs")

    # Ensure the runner is using the exact immutable image built for this dataset.
    import subprocess
    inspected = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", IMAGE], cwd=ROOT, text=True, capture_output=True)
    current_image_id = inspected.stdout.strip() if inspected.returncode == 0 else None
    expected_image_id = provenance.get("image_id")
    if not current_image_id or current_image_id != expected_image_id:
        errors.append("The verification Docker image is missing or does not match the recorded image ID")

    baseline = run_reference()
    baseline_nodes = set(baseline.audit.get("collected_nodeids", []))
    if baseline.returncode != 0 or not baseline_nodes or baseline.audit.get("collection_errors") or baseline.audit.get("protocol_error"):
        errors.append("Current clean reference suite does not pass with clean collection")

    task_by_id = {task["task_id"]: task for task in accepted}
    for task in accepted:
        task_id = task.get("task_id", "unknown")
        try:
            if task["candidate_id"] not in accepted_candidate_ids:
                errors.append(f"{task_id}: candidate ID missing from acceptance ledger")
            if sha(task["broken_code"].encode()) != task["candidate_sha256"]:
                errors.append(f"{task_id}: inline broken code hash mismatch")
            candidate_path = dataset / task["candidate_code_path"]
            if not _inside(candidate_path, dataset) or not candidate_path.is_file() or candidate_path.read_text(encoding="utf-8") != task["broken_code"]:
                errors.append(f"{task_id}: persisted broken candidate differs from task record")
            patch_path = dataset / task["patch_path"]
            if not _inside(patch_path, dataset) or not patch_path.is_file():
                errors.append(f"{task_id}: patch file is missing or escapes the dataset")
                continue
            patch_text = patch_path.read_text(encoding="utf-8")
            if patch_text != task["golden_patch"]:
                errors.append(f"{task_id}: manifest golden_patch differs from patch file")
            restored = apply_unified_patch(task["broken_code"], patch_text)
            clean_path = ROOT / task["target_file"]
            clean = clean_path.read_text(encoding="utf-8")
            if restored != clean or sha(restored.encode()) != task["clean_source_sha256"]:
                errors.append(f"{task_id}: patch does not restore the exact clean target source")
            changed = sum(1 for line in patch_text.splitlines() if (line.startswith("+") and not line.startswith("+++")) or (line.startswith("-") and not line.startswith("---")))
            if changed > 2 * len(task["mutations_applied"]):
                errors.append(f"{task_id}: patch contains more changed lines than its mutation count permits")
            if task["environment"].get("image_id") != expected_image_id:
                errors.append(f"{task_id}: task environment image ID differs from provenance")
            if task["environment"].get("python_version") != provenance.get("image_build", {}).get("python_version"):
                errors.append(f"{task_id}: Python version metadata mismatch")
            if not commands_are_exact(task["verification"]):
                errors.append(f"{task_id}: placeholder found in verification metadata")

            broken_run = run_candidate(candidate_path, task["target_file"])
            broken_evidence = run_evidence(broken_run, task["target_file"], baseline_nodes)
            if broken_run.returncode == 0 or not broken_evidence["clean_collection"] or not broken_evidence["all_failures_relevant"] or not broken_evidence["relevant_failure_nodeids"]:
                errors.append(f"{task_id}: broken state did not genuinely fail relevant tests with clean collection")

            golden_file = dataset / "candidates" / task["candidate_id"] / f"golden_{Path(task['target_file']).name}"
            if not _inside(golden_file, dataset) or not golden_file.is_file() or golden_file.read_text(encoding="utf-8") != clean:
                errors.append(f"{task_id}: persisted golden state is absent or differs from clean source")
            else:
                golden_run = run_candidate(golden_file, task["target_file"])
                golden_evidence = run_evidence(golden_run, task["target_file"], baseline_nodes)
                if golden_run.returncode != 0 or not golden_evidence["clean_collection"]:
                    errors.append(f"{task_id}: golden state did not pass all tests with clean collection")

            verification = task.get("verification", {})
            for stage in ("broken", "golden"):
                stored = verification.get(stage, {})
                run = stored.get("run", {})
                if not run.get("argv") or not run.get("cwd") or not no_placeholder(run["argv"]):
                    errors.append(f"{task_id}: {stage} verification lacks exact command arguments or contains a placeholder")
            harness = dataset / task["verification_harness"]
            if not _inside(harness, dataset) or not harness.is_file():
                errors.append(f"{task_id}: verification harness file is missing")

            if len(task["mutations_applied"]) > 1:
                ablations = verification.get("ablation", [])
                if len(ablations) != len(task["mutations_applied"]):
                    errors.append(f"{task_id}: multi-mutation record lacks one ablation per mutation")
                    continue
                single_failure_sets = []
                for entry in ablations:
                    single_id = entry.get("single_mutation_task_id")
                    single_task = task_by_id.get(single_id)
                    if not single_task or len(single_task.get("mutations_applied", [])) != 1:
                        errors.append(f"{task_id}: ablation does not reference an accepted single-mutation task")
                        continue
                    single_file = dataset / single_task["candidate_code_path"]
                    single_run = run_candidate(single_file, single_task["target_file"])
                    single_evidence = run_evidence(single_run, single_task["target_file"], baseline_nodes)
                    if single_run.returncode == 0 or not single_evidence["clean_collection"] or not single_evidence["all_failures_relevant"] or not single_evidence["relevant_failure_nodeids"]:
                        errors.append(f"{task_id}: mutation ablation {single_id} does not independently fail relevant tests")
                    if set(single_evidence["failure_types"]) != {"AssertionError"}:
                        errors.append(f"{task_id}: hard-task ablation {single_id} is not assertion-only")
                    single_failure_sets.append(set(single_evidence["relevant_failure_nodeids"]))
                if len(single_failure_sets) == 2:
                    if not single_failure_sets[0] or not single_failure_sets[1] or single_failure_sets[0] == single_failure_sets[1]:
                        errors.append(f"{task_id}: ablation outcomes do not demonstrate distinct failures")
                    combined = set(broken_evidence["relevant_failure_nodeids"])
                    if not (single_failure_sets[0] | single_failure_sets[1]).issubset(combined) or combined in single_failure_sets:
                        errors.append(f"{task_id}: combined failures are redundant with an individual mutation")
        except Exception as exc:
            errors.append(f"{task_id}: validation raised {type(exc).__name__}: {exc}")

    for row in rejected:
        try:
            candidate_path = dataset / row["candidate_code_path"]
            if not _inside(candidate_path, dataset) or not candidate_path.is_file():
                errors.append(f"{row['candidate_id']}: rejected candidate source is missing")
            elif sha(candidate_path.read_bytes()) != row["candidate_sha256"]:
                errors.append(f"{row['candidate_id']}: rejected candidate source hash mismatch")
            for key in ("broken_verification", "combined_verification"):
                if key in row and not row[key].get("run", {}).get("argv"):
                    errors.append(f"{row['candidate_id']}: {key} lacks exact command evidence")
        except Exception as exc:
            errors.append(f"{row.get('candidate_id')}: rejection ledger validation raised {type(exc).__name__}: {exc}")

    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    args = parser.parse_args()
    errors = validate(args.dataset.resolve())
    if errors:
        print(f"Validation FAILED: {len(errors)} issue(s)")
        for error in errors:
            print(f"- {error}")
        return 1
    print("Validation PASSED: schemas, IDs, patches, broken/fixed test states, ablations, hashes, and protected inputs verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
