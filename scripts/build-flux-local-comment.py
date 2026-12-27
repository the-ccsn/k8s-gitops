import glob
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path


def read_artifact(file_path):
    if file_path.stat().st_size > 10_000_000:
        raise ValueError(f"Diff artifact is too large: {file_path.name}")

    with file_path.open(encoding="utf-8") as handle:
        item = json.load(handle)

    cluster = item.get("cluster")
    resource = item.get("resource")
    base_ref = item.get("base_ref")
    outcome = item.get("outcome", "failure")
    diff = item.get("diff", "")

    safe_label = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}")
    for name, value in (("cluster", cluster), ("resource", resource), ("base_ref", base_ref)):
        if not isinstance(value, str) or not safe_label.fullmatch(value):
            raise ValueError(f"Invalid {name} in diff artifact: {file_path.name}")
    if not isinstance(outcome, str) or len(outcome) > 32:
        raise ValueError(f"Invalid outcome in diff artifact: {file_path.name}")
    if not isinstance(diff, str):
        raise ValueError(f"Invalid diff in diff artifact: {file_path.name}")

    status = "failed"
    if outcome == "success":
        status = "changed" if diff.strip() else "no-change"

    return {
        "cluster": cluster,
        "resource": resource,
        "base_ref": base_ref,
        "status": status,
        "diff": diff,
    }


def main():
    files = sorted(Path(path) for path in glob.glob("artifacts/**/*.json", recursive=True))
    grouped = defaultdict(list)
    base_refs = set()
    total_resources = 0
    total_changed = 0
    total_no_change = 0
    total_failed = 0

    for file_path in files:
        item = read_artifact(file_path)
        cluster = item["cluster"]
        resource = item["resource"]
        base_refs.add(item["base_ref"])
        status = item["status"]
        diff = item["diff"]
        grouped[cluster].append({
            "resource": resource,
            "status": status,
            "diff": diff,
        })

        total_resources += 1
        if status == "changed":
            total_changed += 1
        elif status == "no-change":
            total_no_change += 1
        else:
            total_failed += 1

    commit_sha = os.environ.get("COMMIT_SHA", "")
    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", commit_sha):
        raise ValueError("COMMIT_SHA must be a commit SHA")

    base_summary = ", ".join(f"`{ref[:7]}`" for ref in sorted(base_refs))
    diff_byte_budget = 48000 // max(1, total_changed)
    print("## flux-local diff summary")
    print()
    print(
        f"Commit: `{commit_sha[:7]}` | Base: {base_summary} | "
        f"Clusters: {len(grouped)} | Comparisons: {total_resources}"
    )
    print(f"Changed: {total_changed} | No change: {total_no_change} | Failed: {total_failed}")
    print()

    if not grouped:
        print("No matrix diff artifacts were found.")
        print()
    elif total_changed == 0 and total_failed == 0:
        print("✅ No rendered changes relative to the baseline.")
        print()
    else:
        for cluster in sorted(grouped):
            entries = sorted(grouped[cluster], key=lambda entry: entry["resource"])
            changed = sum(1 for entry in entries if entry["status"] == "changed")
            no_change = sum(1 for entry in entries if entry["status"] == "no-change")
            failed = sum(1 for entry in entries if entry["status"] == "failed")

            if changed == 0 and failed == 0:
                print(f"- Cluster `{cluster}`: ✅ no updates")
                print()
                continue

            print(
                f"### Cluster: `{cluster}` "
                f"({len(entries)} comparisons: {changed} changed, "
                f"{no_change} no-change, {failed} failed)"
            )
            print()

            for entry in entries:
                resource = entry["resource"]
                status = entry["status"]
                if status == "no-change":
                    print(f"- Resource `{resource}`: ✅ no updates")
                elif status == "failed":
                    print(f"<details><summary>Resource `{resource}`: ❌ diff failed</summary>")
                    print()
                    print("Please inspect workflow logs for the `flux-local diff` step.")
                    print()
                    print("</details>")
                else:
                    print(f"<details><summary>Resource `{resource}`: ⚠️ updates detected</summary>")
                    print()
                    diff_bytes = entry["diff"].encode("utf-8")
                    excerpt = diff_bytes[:diff_byte_budget].decode("utf-8", errors="ignore").rstrip()
                    longest_backtick_run = max(
                        (len(match.group()) for match in re.finditer(r"`+", excerpt)),
                        default=2,
                    )
                    fence = "`" * max(3, longest_backtick_run + 1)
                    print(f"{fence}diff")
                    print(excerpt)
                    print(fence)
                    if len(diff_bytes) > diff_byte_budget:
                        print("Diff truncated; download the full diff from the workflow artifacts.")
                    print()
                    print("</details>")
            print()

    run_url = os.environ.get("RUN_URL", "")
    if run_url:
        print(f"[Open workflow logs]({run_url})")
        print()
    print("<!-- flux-local/combined -->")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"Unable to build flux-local diff comment: {error}", file=sys.stderr)
        sys.exit(1)
