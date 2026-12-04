#!/usr/bin/env bash
# Run benchmark workloads, then summarize and report each run (BENCH-013B).
#
# Used by .github/workflows/benchmark.yml; runs the same way on a workstation
# from the root of the checkout, with $CLOUDFS_EXTENSION (or a build of the
# checkout) and $CLOUDFS_AGENT (or Go) available. Settings, all optional:
#
#   BENCH_PROFILE    smoke, standard or stress (default: smoke)
#   BENCH_WORKLOADS  comma-separated workload IDs (default: parquet-full-scan)
#   BENCH_SCENARIO   scenario of benchmarks/runner/default.toml (default: vfs-local)
#   BENCH_PATHS      comma-separated access paths; empty for the scenario's
#                    (default: local,cloudfs-vfs)
#   BENCH_FAULTS     fault rules file for a vfs-local scenario
#   BENCH_DATA       dataset directory; the profile's dataset is generated
#                    there when it has no manifest.json (default: bench-data/<profile>)
#   BENCH_RESULTS    where the run directories go (default: results)
#   BENCH_BASELINE   a directory of earlier run directories: each run is
#                    compared with the latest one of the same workload
#
# When $GITHUB_STEP_SUMMARY is set, a table of the runs is appended to it.
#
# Exit status: 0 when every run is valid, 1 when any run is invalid or failed
# (each is still summarized and reported), 2 for a bad setting. No number is
# ever compared with a threshold: a comparison that is refused or shows a
# difference never changes the exit status.
set -uo pipefail

profile=${BENCH_PROFILE:-smoke}
workloads=${BENCH_WORKLOADS:-parquet-full-scan}
scenario=${BENCH_SCENARIO:-vfs-local}
paths=${BENCH_PATHS-local,cloudfs-vfs}
faults=${BENCH_FAULTS:-}
data=${BENCH_DATA:-bench-data/$profile}
results=${BENCH_RESULTS:-results}
baseline=${BENCH_BASELINE:-}
python=${PYTHON:-python}

valid_name='^[a-z0-9][a-z0-9-]*$'
for value in "$profile" "$scenario"; do
    if ! [[ $value =~ $valid_name ]]; then
        echo "error: invalid profile or scenario name: $value" >&2
        exit 2
    fi
done
IFS=',' read -r -a workload_ids <<<"$workloads"
for w in "${workload_ids[@]}"; do
    if ! [[ $w =~ $valid_name ]]; then
        echo "error: invalid workload ID: '$w'" >&2
        exit 2
    fi
done
if [ -n "$baseline" ] && [ ! -d "$baseline" ]; then
    echo "error: BENCH_BASELINE $baseline is not a directory" >&2
    exit 2
fi

if [ ! -f "$data/manifest.json" ]; then
    echo "::group::Generate the $profile dataset in $data"
    "$python" -m benchmarks.datasets generate --profile "$profile" --out "$data" || exit 1
    echo "::endgroup::"
fi

# The latest run directory under $baseline whose run.json has workload $1.
baseline_for() {
    "$python" - "$baseline" "$1" <<'EOF'
import json, os, sys
root, workload = sys.argv[1], sys.argv[2]
found = []
for dirpath, _, files in os.walk(root):
    if "run.json" in files:
        try:
            with open(os.path.join(dirpath, "run.json"), encoding="utf-8") as f:
                run = json.load(f)
        except (OSError, ValueError):
            continue
        if run.get("workload_id") == workload:
            found.append((run.get("run_id") or "", dirpath))
if found:
    print(max(found)[1])
EOF
}

classification() {
    "$python" -c 'import json, sys; print(json.load(open(sys.argv[1]))["classification"])' "$1/summary.json" 2>/dev/null ||
        echo unknown
}

status=0
rows=()
for w in "${workload_ids[@]}"; do
    echo "::group::Run $w ($profile, $scenario)"
    args=(--scenario "$scenario" --profile "$profile" --dataset "$data" --workload "$w" --results-dir "$results")
    [ -n "$paths" ] && args+=(--path "$paths")
    [ -n "$faults" ] && args+=(--faults "$faults")
    before=$(ls -1 "$results" 2>/dev/null)
    out=$("$python" -m benchmarks run "${args[@]}")
    rc=$?
    echo "$out"
    echo "::endgroup::"
    # run prints its directory, except when the run stopped on an exception;
    # then it is the directory that did not exist before.
    run_dir=$(printf '%s\n' "$out" | tail -n 1)
    if [ ! -f "$run_dir/run.json" ]; then
        run_dir=""
        for candidate in "$results"/*/; do
            candidate=${candidate%/}
            if [ -f "$candidate/run.json" ] && ! grep -qxF "$(basename "$candidate")" <<<"$before"; then
                run_dir=$candidate
            fi
        done
    fi
    if [ "$rc" -ne 0 ]; then
        status=1
    fi
    if [ -z "$run_dir" ] || [ ! -f "$run_dir/run.json" ]; then
        echo "::error::$w: no run directory (exit status $rc)"
        rows+=("| \`$w\` | none | failed (exit status $rc) | |")
        status=1
        continue
    fi
    "$python" -m benchmarks summarize "$run_dir" >/dev/null || status=1
    compared="no baseline"
    report_args=("$run_dir")
    if [ -n "$baseline" ]; then
        base_dir=$(baseline_for "$w")
        if [ -n "$base_dir" ]; then
            report_args+=(--baseline "$base_dir")
            compared="with $(basename "$base_dir")"
        else
            compared="no baseline run of $w"
        fi
    fi
    if ! "$python" -m benchmarks report "${report_args[@]}" >/dev/null; then
        # 1: the run is not valid (already counted) or the comparison was refused.
        if [ "${#report_args[@]}" -gt 1 ] && grep -q "refused" "$run_dir/report.md"; then
            compared="refused (see report.md)"
        fi
    fi
    kind=$(classification "$run_dir")
    if [ "$kind" != valid ]; then
        echo "::error::$w: run $(basename "$run_dir") is $kind"
        status=1
    fi
    rows+=("| \`$w\` | \`$(basename "$run_dir")\` | $kind | $compared |")
done

if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    {
        echo "### Benchmark: profile \`$profile\`, scenario \`$scenario\`"
        echo
        echo "Each run directory has run.json, samples.jsonl, environment.json, summary.json and report.md;"
        echo "they are in the artifact. A failure here is an integrity or functional error, never a number."
        echo
        echo "| Workload | Run | Classification | Comparison |"
        echo "| --- | --- | --- | --- |"
        printf '%s\n' "${rows[@]}"
    } >>"$GITHUB_STEP_SUMMARY"
fi
printf '%s\n' "${rows[@]}"
exit "$status"
