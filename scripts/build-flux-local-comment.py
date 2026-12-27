import glob
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

MAX_REPORT_BYTES = 48_000
SAFE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}")


def read_expected_comparisons():
    try:
        comparisons = json.loads(os.environ["EXPECTED_COMPARISONS"])
    except (KeyError, json.JSONDecodeError) as error:
        raise ValueError("EXPECTED_COMPARISONS must be a JSON array") from error

    if not isinstance(comparisons, list) or not comparisons:
        raise ValueError("EXPECTED_COMPARISONS must be a non-empty JSON array")

    expected = set()
    for comparison in comparisons:
        if not isinstance(comparison, dict):
            raise ValueError("Each expected comparison must be an object")
        cluster = comparison.get("cluster")
        resource = comparison.get("resource")
        if not isinstance(cluster, str) or not SAFE_LABEL.fullmatch(cluster):
            raise ValueError("Invalid expected cluster")
        if not isinstance(resource, str) or not SAFE_LABEL.fullmatch(resource):
            raise ValueError("Invalid expected resource")
        pair = (cluster, resource)
        if pair in expected:
            raise ValueError(f"Duplicate expected comparison: {cluster}/{resource}")
        expected.add(pair)
    return expected


def read_artifact(file_path):
    if file_path.stat().st_size > 10_000_000:
        raise ValueError(f"Diff artifact is too large: {file_path.name}")

    with file_path.open(encoding="utf-8") as handle:
        item = json.load(handle)
    if not isinstance(item, dict):
        raise ValueError(f"Invalid diff artifact object: {file_path.name}")

    cluster = item.get("cluster")
    resource = item.get("resource")
    base_ref = item.get("base_ref")
    outcome = item.get("outcome", "failure")
    diff = item.get("diff", "")

    for name, value in (("cluster", cluster), ("resource", resource), ("base_ref", base_ref)):
        if not isinstance(value, str) or not SAFE_LABEL.fullmatch(value):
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


def render_report(
    grouped,
    base_refs,
    expected_comparisons,
    missing_comparisons,
    unexpected_count,
    total_resources,
    total_changed,
    total_no_change,
    total_failed,
    commit_sha,
    run_url,
    excerpt_byte_budget,
):
    lines = []

    def add(line=""):
        lines.append(line)

    base_summary = ", ".join(f"`{ref[:7]}`" for ref in sorted(base_refs))
    add("## flux-local diff summary")
    add()
    add(
        f"Commit: `{commit_sha[:7]}` | Base: {base_summary} | "
        f"Clusters: {len(grouped)} | "
        f"Comparisons: {total_resources}/{len(expected_comparisons)}"
    )
    add(f"Changed: {total_changed} | No change: {total_no_change} | Failed: {total_failed}")
    add()

    if missing_comparisons:
        missing = ", ".join(
            f"`{cluster}/{resource}`"
            for cluster, resource in sorted(missing_comparisons)
        )
        add(
            f"⚠️ Incomplete diff report: {len(missing_comparisons)} expected "
            f"comparison(s) are missing; their results are unknown: {missing}."
        )
        add()
    if unexpected_count:
        add(
            f"⚠️ Ignored {unexpected_count} unexpected comparison(s) "
            "that were not part of the expected matrix."
        )
        add()

    if not grouped:
        add("No expected matrix diff artifacts were found.")
        add()
    elif (
        not missing_comparisons
        and not unexpected_count
        and total_changed == 0
        and total_failed == 0
    ):
        add("✅ No rendered changes relative to the baseline.")
        add()
    else:
        for cluster in sorted(grouped):
            entries = sorted(grouped[cluster], key=lambda entry: entry["resource"])
            changed = sum(1 for entry in entries if entry["status"] == "changed")
            no_change = sum(1 for entry in entries if entry["status"] == "no-change")
            failed = sum(1 for entry in entries if entry["status"] == "failed")

            if changed == 0 and failed == 0:
                if missing_comparisons:
                    add(f"- Cluster `{cluster}`: no updates in received comparisons.")
                else:
                    add(f"- Cluster `{cluster}`: ✅ no updates")
                add()
                continue

            add(
                f"### Cluster: `{cluster}` "
                f"({len(entries)} comparisons: {changed} changed, "
                f"{no_change} no-change, {failed} failed)"
            )
            add()

            for entry in entries:
                resource = entry["resource"]
                status = entry["status"]
                if status == "no-change":
                    add(f"- Resource `{resource}`: ✅ no updates")
                elif status == "failed":
                    add(f"<details><summary>Resource `{resource}`: ❌ diff failed</summary>")
                    add()
                    add("Please inspect workflow logs for the `flux-local diff` step.")
                    add()
                    add("</details>")
                else:
                    add(f"<details><summary>Resource `{resource}`: ⚠️ updates detected</summary>")
                    add()
                    diff_bytes = entry["diff"].encode("utf-8")
                    excerpt = (
                        diff_bytes[:excerpt_byte_budget]
                        .decode("utf-8", errors="ignore")
                        .rstrip()
                    )
                    longest_backtick_run = max(
                        (len(match.group()) for match in re.finditer(r"`+", excerpt)),
                        default=2,
                    )
                    fence = "`" * max(3, longest_backtick_run + 1)
                    add(f"{fence}diff")
                    add(excerpt)
                    add(fence)
                    if len(diff_bytes) > excerpt_byte_budget:
                        add("Diff truncated; download the full diff from the workflow artifacts.")
                    add()
                    add("</details>")
            add()

    if run_url:
        add(f"[Open workflow logs]({run_url})")
        add()
    add("<!-- flux-local/combined -->")
    return "\n".join(lines) + "\n"


def main():
    expected_comparisons = read_expected_comparisons()
    files = sorted(Path(path) for path in glob.glob("artifacts/**/*.json", recursive=True))
    grouped = defaultdict(list)
    base_refs = set()
    observed_comparisons = set()
    unexpected_comparisons = set()
    total_resources = 0
    total_changed = 0
    total_no_change = 0
    total_failed = 0

    for file_path in files:
        item = read_artifact(file_path)
        cluster = item["cluster"]
        resource = item["resource"]
        comparison = (cluster, resource)
        if comparison in observed_comparisons or comparison in unexpected_comparisons:
            raise ValueError(f"Duplicate diff artifact comparison: {cluster}/{resource}")
        if comparison not in expected_comparisons:
            unexpected_comparisons.add(comparison)
            continue

        observed_comparisons.add(comparison)
        base_refs.add(item["base_ref"])
        status = item["status"]
        grouped[cluster].append({
            "resource": resource,
            "status": status,
            "diff": item["diff"],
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
    missing_comparisons = expected_comparisons - observed_comparisons
    run_url = os.environ.get("RUN_URL", "")

    def render(excerpt_byte_budget):
        return render_report(
            grouped,
            base_refs,
            expected_comparisons,
            missing_comparisons,
            len(unexpected_comparisons),
            total_resources,
            total_changed,
            total_no_change,
            total_failed,
            commit_sha,
            run_url,
            excerpt_byte_budget,
        )

    if len(render(0).encode("utf-8")) > MAX_REPORT_BYTES:
        raise ValueError("Diff report metadata exceeds the 48,000-byte limit")

    low = 0
    high = MAX_REPORT_BYTES
    while low < high:
        midpoint = (low + high + 1) // 2
        if len(render(midpoint).encode("utf-8")) <= MAX_REPORT_BYTES:
            low = midpoint
        else:
            high = midpoint - 1

    report = render(low)
    if len(report.encode("utf-8")) > MAX_REPORT_BYTES:
        raise ValueError("Diff report exceeds the 48,000-byte limit")
    sys.stdout.write(report)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"Unable to build flux-local diff comment: {error}", file=sys.stderr)
        sys.exit(1)
