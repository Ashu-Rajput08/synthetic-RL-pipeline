"""Build accepted benchmark tasks and an auditable candidate rejection ledger."""
from __future__ import annotations

import hashlib
import itertools
import json
import platform
from collections import Counter
from pathlib import Path

from pipeline.mutator import GENERATOR_VERSION, candidate_for_sites, candidates
from pipeline.patch_utils import apply_unified_patch
from pipeline.sandbox_runner import IMAGE, build_image, run_candidate, run_reference

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "output" / "benchmark_v3"
PROTECTED_DIRS = (ROOT / "target_repo", ROOT / "tests")
TARGETS = (ROOT / "target_repo" / "app.py", ROOT / "target_repo" / "fetch_data.py")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_inventory() -> dict[str, str]:
    inventory = {}
    for folder in PROTECTED_DIRS:
        for path in sorted(folder.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                inventory[path.relative_to(ROOT).as_posix()] = _sha(path.read_bytes())
    return inventory


def _suite_hashes() -> dict:
    supplied = {path.relative_to(ROOT).as_posix(): _sha(path.read_bytes()) for path in sorted((ROOT / "tests").rglob("*.py")) if "__pycache__" not in path.parts}
    generated = {path.relative_to(ROOT).as_posix(): _sha(path.read_bytes()) for path in sorted((ROOT / "pipeline" / "verification_tests").rglob("*.py"))}
    return {"supplied": supplied, "generated": generated}


def _run_summary(result) -> dict:
    return result.public()


def _failure_evidence(result, target_file: str, baseline_nodeids: set[str]) -> dict:
    audit = result.audit
    reports = audit.get("test_reports", [])
    calls = [entry for entry in reports if entry.get("when") == "call" and entry.get("outcome") == "failed"]
    setup_errors = [entry for entry in reports if entry.get("when") in {"setup", "teardown"} and entry.get("outcome") == "failed"]
    if target_file.endswith("app.py"):
        relevant_markers = ("test_analysis.py", "test_backend_contract.py")
    else:
        relevant_markers = ("test_fetch_data_contract.py",)
    relevant = [entry for entry in calls if any(marker in entry["nodeid"] for marker in relevant_markers)]
    collected = set(audit.get("collected_nodeids", []))
    return {
        "clean_collection": not audit.get("protocol_error") and not audit.get("collection_errors") and not audit.get("internal_errors") and not setup_errors and collected == baseline_nodeids,
        "protocol_error": audit.get("protocol_error"),
        "collection_errors": audit.get("collection_errors", []),
        "internal_errors": audit.get("internal_errors", []),
        "setup_errors": setup_errors,
        "collected_nodeids": sorted(collected),
        "failed_call_nodeids": sorted({entry["nodeid"] for entry in calls}),
        "relevant_failure_nodeids": sorted({entry["nodeid"] for entry in relevant}),
        "all_failures_relevant": {entry["nodeid"] for entry in calls}.issubset({entry["nodeid"] for entry in relevant}),
        "failure_types": sorted({entry.get("exception_type") or "unknown" for entry in relevant}),
        "test_reports": reports,
    }


def _is_assertion_only(evidence: dict) -> bool:
    return bool(evidence["relevant_failure_nodeids"]) and set(evidence["failure_types"]) == {"AssertionError"}


def _known_crash(evidence: dict) -> bool:
    crash_types = {"TypeError", "KeyError", "ZeroDivisionError", "ValueError", "AttributeError", "IndexError", "RuntimeError"}
    return bool(set(evidence["failure_types"]) & crash_types)


def _prompt(mutations: list[dict], target_file: str) -> str:
    behaviors = []
    kinds = {mutation["kind"] for mutation in mutations}
    if "boundary_comparison" in kinds:
        behaviors.append("Values exactly at a publication or selection boundary must be handled consistently with the inclusive cutoff contract.")
    if "timezone_constant" in kinds:
        behaviors.append("Delivery dates and day-ahead decisions must follow the backend's London civil-time convention, including seasonal offset changes.")
    if "arithmetic_offset" in kinds:
        behaviors.append("Day-ahead offsets and forecast-versus-actual calculations must preserve their documented direction and units.")
    if "equality_guard" in kinds:
        behaviors.append("Filtering and zero-value handling must retain the intended equality semantics.")
    if "none_guard" in kinds:
        behaviors.append("Optional values must be handled only when present, without changing valid non-empty results.")
    if "column_key" in kinds:
        behaviors.append("The input records must be joined and aggregated using the backend's established time and generation fields.")
    if target_file.endswith("fetch_data.py"):
        behaviors.append("Retries and exported source/comparison files must remain deterministic and consistent with the checked-in data contract.")
    details = " ".join(behaviors)
    return (f"Repair the regression in {target_file}. {details} Preserve the existing function signatures, public API shape, "
            "data formats, and unrelated behavior. Use the supplied and generated verification suites as the behavioral contract.")


def _store_candidate(output: Path, item: dict) -> Path:
    suffix = Path(item["target_file"]).name
    folder = output / "candidates" / item["candidate_id"]
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"broken_{suffix}"
    path.write_text(item["broken_code"], encoding="utf-8", newline="")
    return path


def _record_jsonl(path: Path, records: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for record in records:
            stream.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")


def _split_suite_outcomes(run: dict) -> dict:
    return {
        "supplied_suite": [r for r in run.get("audit", {}).get("test_reports", []) if "tests_supplied/" in r["nodeid"]],
        "generated_suite": [r for r in run.get("audit", {}).get("test_reports", []) if "tests_generated/" in r["nodeid"]],
    }


def main() -> int:
    if OUTPUT.exists():
        raise FileExistsError(f"Refusing to overwrite existing audit output: {OUTPUT}")
    protected_before = _file_inventory()
    suite_hashes = _suite_hashes()
    image_build = build_image()
    OUTPUT.mkdir(parents=True)
    (OUTPUT / "patches").mkdir()
    (OUTPUT / "harnesses").mkdir()
    provenance = {
        "schema_version": 1,
        "generator_version": GENERATOR_VERSION,
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "image_build": image_build,
        "image": image_build.get("image"),
        "image_id": image_build.get("image_id"),
        "requirements_sha256": _sha((ROOT / "requirements.txt").read_bytes()),
        "protected_input_sha256": protected_before,
        "test_suites": suite_hashes,
    }
    if image_build["returncode"] != 0 or not image_build.get("image_id"):
        provenance["generation_status"] = "failed_image_build"
        (OUTPUT / "provenance.json").write_text(json.dumps(provenance, indent=2), encoding="utf-8")
        _record_jsonl(OUTPUT / "accepted_tasks.jsonl", [])
        _record_jsonl(OUTPUT / "rejected_candidates.jsonl", [])
        return 2

    reference_run = run_reference()
    reference = reference_run.public()
    baseline_nodes = set(reference_run.audit.get("collected_nodeids", []))
    baseline_ok = reference_run.returncode == 0 and not reference_run.audit.get("protocol_error") and not reference_run.audit.get("collection_errors") and not reference_run.audit.get("internal_errors") and bool(baseline_nodes)
    provenance["reference_run"] = reference
    provenance["generation_status"] = "evaluating" if baseline_ok else "failed_reference_gate"
    if not baseline_ok:
        _record_jsonl(OUTPUT / "accepted_tasks.jsonl", [])
        _record_jsonl(OUTPUT / "rejected_candidates.jsonl", [])
        (OUTPUT / "provenance.json").write_text(json.dumps(provenance, indent=2), encoding="utf-8")
        return 2

    catalog = []
    for target in TARGETS:
        catalog.extend(candidates(target))
    singles = [item for item in catalog if len(item["mutations"]) == 1]
    composites = [item for item in catalog if len(item["mutations"]) > 1]
    candidate_paths = {item["candidate_id"]: _store_candidate(OUTPUT, item) for item in catalog}

    accepted: list[dict] = []
    rejected: list[dict] = []
    single_evidence: dict[str, dict] = {}
    accepted_task_index = 0

    def evaluate_single(item: dict) -> tuple[dict, bool, str | None]:
        candidate_path = candidate_paths[item["candidate_id"]]
        run = run_candidate(candidate_path, item["target_file"])
        evidence = _failure_evidence(run, item["target_file"], baseline_nodes)
        reasons = []
        if not evidence["clean_collection"]:
            reasons.append("collection_or_setup_environment_error")
        if run.returncode == 0:
            reasons.append("no_behavioral_failure")
        if run.returncode != 0 and not evidence["relevant_failure_nodeids"]:
            reasons.append("no_relevant_test_failure")
        if run.returncode != 0 and not evidence["all_failures_relevant"]:
            reasons.append("unrelated_test_failure_also_present")
        if not reasons and not (_known_crash(evidence) or _is_assertion_only(evidence)):
            reasons.append("failure_type_not_classifiable")
        outcome = {"candidate_id": item["candidate_id"], "run": run.public(), "evidence": evidence}
        return outcome, not reasons, ";".join(reasons) if reasons else None

    for item in singles:
        mutation = item["mutations"][0]
        candidate_path = candidate_paths[item["candidate_id"]]
        outcome, broken_ok, reason = evaluate_single(item)
        golden_run_data = None
        patched_path = None
        if broken_ok:
            try:
                patched = apply_unified_patch(item["broken_code"], item["golden_patch"])
                clean = (ROOT / item["target_file"]).read_text(encoding="utf-8")
                if patched != clean:
                    reason = "golden_patch_does_not_restore_exact_clean_source"
                else:
                    patched_path = OUTPUT / "candidates" / item["candidate_id"] / f"golden_{Path(item['target_file']).name}"
                    patched_path.write_text(patched, encoding="utf-8", newline="")
                    golden_run = run_candidate(patched_path, item["target_file"])
                    golden_evidence = _failure_evidence(golden_run, item["target_file"], baseline_nodes)
                    golden_run_data = {"run": golden_run.public(), "evidence": golden_evidence}
                    if golden_run.returncode != 0 or not golden_evidence["clean_collection"]:
                        reason = "golden_patch_state_did_not_pass_cleanly"
            except Exception as exc:
                reason = f"golden_patch_application_failed:{type(exc).__name__}:{exc}"
        if reason:
            rejected.append({"candidate_id": item["candidate_id"], "candidate_code_path": candidate_paths[item["candidate_id"]].relative_to(OUTPUT).as_posix(), "target_file": item["target_file"], "mutations": item["mutations"], "candidate_sha256": item["broken_sha256"], "accepted": False, "rejection_reason": reason, "broken_verification": outcome, "golden_verification": golden_run_data})
            single_evidence[mutation["site_id"]] = {"accepted": False, "reason": reason, "broken": outcome, "golden": golden_run_data}
            continue

        difficulty = "easy_crash" if _known_crash(outcome["evidence"]) else "medium_silent_logic"
        accepted_task_index += 1
        task_id = f"task-{accepted_task_index:05d}"
        patch_path = OUTPUT / "patches" / f"{task_id}.patch"
        patch_path.write_text(item["golden_patch"], encoding="utf-8", newline="")
        verification = {
            "supplied_suite": {"files": suite_hashes["supplied"], "nodeids": [node for node in sorted(baseline_nodes) if "tests_supplied/" in node]},
            "generated_suite": {"files": suite_hashes["generated"], "nodeids": [node for node in sorted(baseline_nodes) if "tests_generated/" in node]},
            "broken": {"run": outcome["run"], "evidence": outcome["evidence"], "suite_outcomes": _split_suite_outcomes(outcome["run"])},
            "golden": golden_run_data,
            "ablation": [],
        }
        task = {"schema_version": 1, "task_id": task_id, "candidate_id": item["candidate_id"], "target_file": item["target_file"], "difficulty": difficulty,
                "mutations_applied": item["mutations"], "prompt": _prompt(item["mutations"], item["target_file"]), "broken_code": item["broken_code"], "candidate_code_path": candidate_path.relative_to(OUTPUT).as_posix(),
                "golden_patch": item["golden_patch"], "patch_path": patch_path.relative_to(OUTPUT).as_posix(), "candidate_sha256": item["broken_sha256"],
                "clean_source_sha256": item["clean_sha256"], "verification": verification, "environment": {"image": IMAGE, "image_id": image_build["image_id"], "python_version": image_build["python_version"], "requirements_sha256": provenance["requirements_sha256"]}}
        harness_path = OUTPUT / "harnesses" / f"{task_id}.json"
        harness_path.write_text(json.dumps({"task_id": task_id, "candidate_id": item["candidate_id"], "verification": verification}, indent=2), encoding="utf-8")
        task["verification_harness"] = harness_path.relative_to(OUTPUT).as_posix()
        accepted.append(task)
        single_evidence[mutation["site_id"]] = {"accepted": True, "task_id": task_id, "difficulty": difficulty, "broken": outcome, "golden": golden_run_data}

    # Pair only singleton sites that have independently passed their relevant tests.
    per_file_candidates = {}
    for item in singles:
        mutation = item["mutations"][0]
        evidence = single_evidence.get(mutation["site_id"])
        if evidence and evidence["accepted"] and _is_assertion_only(evidence["broken"]["evidence"]):
            per_file_candidates.setdefault(item["target_file"], []).append((item, evidence))
    for target_file, eligible in sorted(per_file_candidates.items()):
        eligible.sort(key=lambda entry: entry[0]["mutations"][0]["site_id"])
        pair_count = 0
        for (left_item, left_evidence), (right_item, right_evidence) in itertools.combinations(eligible, 2):
            left_failures = set(left_evidence["broken"]["evidence"]["relevant_failure_nodeids"])
            right_failures = set(right_evidence["broken"]["evidence"]["relevant_failure_nodeids"])
            if not left_failures or not right_failures or left_failures == right_failures:
                continue
            target_path = ROOT / target_file
            composite = candidate_for_sites(target_path, [left_item["mutations"][0]["site_id"], right_item["mutations"][0]["site_id"]])
            if composite["candidate_id"] in candidate_paths:
                continue
            composites.append(composite)
            candidate_paths[composite["candidate_id"]] = _store_candidate(OUTPUT, composite)
            catalog.append(composite)
            pair_count += 1
            if pair_count >= 10:
                break
    for item in composites:
        mutation_ids = [mutation["site_id"] for mutation in item["mutations"]]
        ablation = [single_evidence.get(site_id) for site_id in mutation_ids]
        reason = None
        if any(entry is None for entry in ablation):
            reason = "single_mutation_ablation_candidate_missing"
        elif any(not entry["accepted"] for entry in ablation):
            reason = "single_mutation_ablation_not_independently_verified"
        if reason:
            rejected.append({"candidate_id": item["candidate_id"], "candidate_code_path": candidate_paths[item["candidate_id"]].relative_to(OUTPUT).as_posix(), "target_file": item["target_file"], "mutations": item["mutations"], "candidate_sha256": item["broken_sha256"], "accepted": False, "rejection_reason": reason,
                             "ablation": [{"site_id": site_id, "result": entry} for site_id, entry in zip(mutation_ids, ablation)]})
            continue

        a, b = ablation
        failures_a = set(a["broken"]["evidence"]["relevant_failure_nodeids"])
        failures_b = set(b["broken"]["evidence"]["relevant_failure_nodeids"])
        if not failures_a or not failures_b:
            reason = "single_mutation_ablation_has_no_relevant_failure"
        elif failures_a == failures_b:
            reason = "single_mutation_ablation_failure_sets_are_identical"
        elif not (_is_assertion_only(a["broken"]["evidence"]) and _is_assertion_only(b["broken"]["evidence"])):
            reason = "hard_task_ablation_is_not_silent_assertion_failure"
        if reason:
            rejected.append({"candidate_id": item["candidate_id"], "candidate_code_path": candidate_paths[item["candidate_id"]].relative_to(OUTPUT).as_posix(), "target_file": item["target_file"], "mutations": item["mutations"], "candidate_sha256": item["broken_sha256"], "accepted": False, "rejection_reason": reason,
                             "ablation": [{"site_id": site_id, "result": entry} for site_id, entry in zip(mutation_ids, ablation)]})
            continue

        candidate_path = candidate_paths[item["candidate_id"]]
        combo_run = run_candidate(candidate_path, item["target_file"])
        combo_evidence = _failure_evidence(combo_run, item["target_file"], baseline_nodes)
        required_failures = failures_a | failures_b
        combo_failures = set(combo_evidence["relevant_failure_nodeids"])
        if not combo_evidence["clean_collection"]:
            reason = "combined_state_collection_or_setup_environment_error"
        elif combo_run.returncode == 0 or not combo_failures:
            reason = "combined_state_has_no_relevant_failure"
        elif not combo_evidence["all_failures_relevant"]:
            reason = "combined_state_has_unrelated_test_failure"
        elif not required_failures.issubset(combo_failures) or combo_failures == failures_a or combo_failures == failures_b:
            reason = "combined_failure_set_is_redundant_with_single_mutation"
        elif not _is_assertion_only(combo_evidence):
            reason = "combined_state_is_not_silent_logic_failure"
        else:
            reason = None

        golden_run_data = None
        if reason is None:
            try:
                patched = apply_unified_patch(item["broken_code"], item["golden_patch"])
                clean = (ROOT / item["target_file"]).read_text(encoding="utf-8")
                if patched != clean:
                    reason = "golden_patch_does_not_restore_exact_clean_source"
                else:
                    patched_path = OUTPUT / "candidates" / item["candidate_id"] / f"golden_{Path(item['target_file']).name}"
                    patched_path.write_text(patched, encoding="utf-8", newline="")
                    golden_run = run_candidate(patched_path, item["target_file"])
                    golden_evidence = _failure_evidence(golden_run, item["target_file"], baseline_nodes)
                    golden_run_data = {"run": golden_run.public(), "evidence": golden_evidence}
                    if golden_run.returncode != 0 or not golden_evidence["clean_collection"]:
                        reason = "golden_patch_state_did_not_pass_cleanly"
            except Exception as exc:
                reason = f"golden_patch_application_failed:{type(exc).__name__}:{exc}"

        ablation_records = [{"site_id": site_id, "single_mutation_result": entry["broken"], "single_mutation_task_id": entry.get("task_id")} for site_id, entry in zip(mutation_ids, ablation)]
        if reason:
            rejected.append({"candidate_id": item["candidate_id"], "candidate_code_path": candidate_path.relative_to(OUTPUT).as_posix(), "target_file": item["target_file"], "mutations": item["mutations"], "candidate_sha256": item["broken_sha256"], "accepted": False, "rejection_reason": reason,
                             "ablation": ablation_records, "combined_verification": {"run": combo_run.public(), "evidence": combo_evidence}, "golden_verification": golden_run_data})
            continue

        accepted_task_index += 1
        task_id = f"task-{accepted_task_index:05d}"
        patch_path = OUTPUT / "patches" / f"{task_id}.patch"
        patch_path.write_text(item["golden_patch"], encoding="utf-8", newline="")
        verification = {
            "supplied_suite": {"files": suite_hashes["supplied"], "nodeids": [node for node in sorted(baseline_nodes) if "tests_supplied/" in node]},
            "generated_suite": {"files": suite_hashes["generated"], "nodeids": [node for node in sorted(baseline_nodes) if "tests_generated/" in node]},
            "broken": {"run": combo_run.public(), "evidence": combo_evidence, "suite_outcomes": _split_suite_outcomes(combo_run.public())},
            "golden": golden_run_data,
            "ablation": ablation_records,
        }
        harness_path = OUTPUT / "harnesses" / f"{task_id}.json"
        harness_path.write_text(json.dumps({"task_id": task_id, "candidate_id": item["candidate_id"], "verification": verification}, indent=2), encoding="utf-8")
        accepted.append({"schema_version": 1, "task_id": task_id, "candidate_id": item["candidate_id"], "target_file": item["target_file"], "difficulty": "hard_multi_bug_silent",
                         "mutations_applied": item["mutations"], "prompt": _prompt(item["mutations"], item["target_file"]), "broken_code": item["broken_code"], "candidate_code_path": candidate_path.relative_to(OUTPUT).as_posix(), "golden_patch": item["golden_patch"],
                         "patch_path": patch_path.relative_to(OUTPUT).as_posix(), "candidate_sha256": item["broken_sha256"], "clean_source_sha256": item["clean_sha256"], "verification": verification,
                         "verification_harness": harness_path.relative_to(OUTPUT).as_posix(), "environment": {"image": IMAGE, "image_id": image_build["image_id"], "python_version": image_build["python_version"], "requirements_sha256": provenance["requirements_sha256"]}})

    after = _file_inventory()
    protected_unchanged = protected_before == after
    generated_tests_unchanged = suite_hashes == _suite_hashes()
    provenance["protected_inputs_unchanged"] = protected_unchanged
    provenance["generated_verification_tests_unchanged"] = generated_tests_unchanged
    provenance["generation_status"] = "complete" if protected_unchanged and generated_tests_unchanged else "input_or_harness_changed"
    provenance["candidate_count"] = len(catalog)
    provenance["accepted_count"] = len(accepted)
    provenance["rejected_count"] = len(rejected)
    provenance["difficulty_counts"] = dict(Counter(task["difficulty"] for task in accepted))
    _record_jsonl(OUTPUT / "accepted_tasks.jsonl", accepted)
    _record_jsonl(OUTPUT / "rejected_candidates.jsonl", rejected)
    (OUTPUT / "provenance.json").write_text(json.dumps(provenance, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Docker image: {image_build['image']} ({image_build['image_id']})")
    print(f"Reference suite: passed ({len(baseline_nodes)} collected tests)")
    print(f"Candidates evaluated: {len(catalog)}")
    print(f"Accepted tasks: {len(accepted)}")
    print(f"Rejected candidates: {len(rejected)}")
    print(f"Protected source/test inputs unchanged: {protected_unchanged}")
    print(f"Generated verification tests unchanged: {generated_tests_unchanged}")
    for tier, count in sorted(Counter(task["difficulty"] for task in accepted).items()):
        print(f"  {tier}: {count}")
    return 0 if protected_unchanged and generated_tests_unchanged else 3


if __name__ == "__main__":
    raise SystemExit(main())
