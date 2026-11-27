# AGENTS.md

## Scope

Follow [SKILL.md](SKILL.md) when running `ma`. Use [pipeline.yaml](pipeline.yaml) for stages and policy, [rules/infer.pl](rules/infer.pl) for inference, and [scripts/autonomy/](scripts/autonomy/) for execution and validation. Keep each rule in the layer that can enforce it.

## Reflect and correct

- At each handoff and after an unexpected result, compare the next action with the latest owner instructions, the frozen contract, and the current work order and stage.
- If you find a mismatch, record the rule, the observed action or output, and the consequence. Correct the affected work in the same turn before relying on it. Keep independent authorized work moving.
- Fix execution when the rule was clear. Clarify `SKILL.md` and its reuse mirror when the instructions were missing or ambiguous. Fix the runner when it issued or accepted the wrong action. Exercise the case that exposed the gap after the change; for runner defects, add a regression that would fail before the fix when existing coverage cannot catch it.
- Treat a repeated order for evidence that cannot yet exist as a dependency defect. Check eligibility and prerequisites before asking for the same evidence again. Checks of a new artifact belong after implementation; checks requiring separate permission stay on hold.

## Confirm and verify

- Audit the draft against the owner's words and any previously confirmed form yourself. Highlight inferred or changed terms and genuine owner decisions above the exact form. Keep technical decisions in work orders. Relay actual acceptance of the displayed text; do not require a magic phrase or infer approval from silence.
- Derive normal, boundary, and failure paths from the contract and the real state transitions. For each material path, name its trigger, visible result, and recovery. Start with isolated fixtures or a mock. Report what still needs the live system and obtain separate permission before exercising it.
- Start with `scripts/bootstrap --dry-run` if the environment needs setup. Run the narrowest relevant check from this repository. Runner changes use `.venv/bin/python -m unittest discover -s tests -p test_pipeline.py` with isolated PostgreSQL fixture credentials. Record the observed result after the last code edit. Use `ma verify` to report task readiness separately from a successful command.

## Version and publish

- Commit verified changes in this repository without mixing unrelated work. Keep credentials, database contents, task transcripts, personal paths, and private fixtures out of public history. Publish only the authorized, reviewed snapshot.
