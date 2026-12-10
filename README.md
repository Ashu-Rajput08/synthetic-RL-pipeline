# Deterministic RL Repair Benchmark

The generator creates repair tasks from the checked-in Wind Desk backend without changing the backend or its supplied tests. It uses deterministic, source-preserving Python AST mutations and runs verification in a pinned, network-disabled, read-only Docker container. No LLM APIs or cloud services are used.

## Inputs and generated tests

`target_repo/` and `tests/test_analysis.py` are treated as read-only inputs. Additional offline behavior tests live separately in `pipeline/verification_tests/`. Every verification record separates the supplied suite from the generated suite, including file hashes, collected node IDs, outcomes, and exact command arguments.

## Build and validate

```powershell
python -m pip install --no-cache-dir -r requirements.txt
python -m pipeline.build_dataset
python -m pipeline.validate_dataset
```

Docker must be installed and running. The builder writes a new, non-overwriting dataset to `output/benchmark_v3/`:

```text
output/benchmark_v3/
  accepted_tasks.jsonl
  rejected_candidates.jsonl
  provenance.json
  patches/
  harnesses/
  candidates/
```

`candidate_id` is a content-derived stable identifier. `task_id` is assigned sequentially only after a candidate passes every gate. Rejected candidates retain their source and exact reason; candidates that reach pytest also retain the structured test outcomes and actual Docker argv. Multi-mutation candidates are evaluated only after both singleton ablations independently fail relevant tests. The combined run must collect the same tests, fail on the union of distinct relevant test failures, and pass after the golden patch is applied.

The validator checks schemas, IDs, hashes, patch application, current broken-fail/golden-pass behavior, composite ablations, and unchanged protected inputs. It reruns the Docker verification suite for accepted tasks.
