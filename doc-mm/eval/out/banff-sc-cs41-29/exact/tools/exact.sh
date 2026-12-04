#!/bin/bash
# Diagnostic: main / large / hybrid with every expert at exactly R rows
# (/tmp/exact_bench.py). Usage: bash /tmp/exact.sh NAME GPUS WORLD MODEL E TOPK ROUTING R...
#   e.g. bash /tmp/exact.sh ep4_v4_exact 0,1,2,3 4 DeepSeek-V4-Flash 256 6 exact 128 256
# Output: $OUT/exact/NAME.{log,csv,cases} (cases are extend:n, n = ceil(E*R/(WORLD*TOPK))).
# EXTRA: more bench args (e.g. --configs main large).
# shellcheck source=/dev/null
source /sgl-workspace/aiter/doc-mm/eval/common.sh
D=$OUT/exact
mkdir -p "$D"
name=$1 gpus=$2 world=$3 model=$4 E=$5 K=$6 routing=$7
shift 7
cases=()
for R in "$@"; do
    if [[ $routing == src0 ]]; then  # rank 0 sends all: n = E*R/TOPK, the others 2
        n=$(((E * R + K - 1) / K))
        rest=$(printf ',2%.0s' $(seq $((world - 1))))
        cases+=("extend:$n$rest")
    else
        cases+=("extend:$(((E * R + world * K - 1) / (world * K)))")
    fi
done
busy=$(busy_pids "$gpus")
if [[ -n $busy ]]; then
    echo "$(date +%T) exact $name -> refused: pid(s) $busy" | tee -a "$D/runs.log"
    exit 75
fi
printf '%s\n' "$@" >"$D/$name.rows"
printf '%s\n' "${cases[@]}" >"$D/$name.cases"
start=$(date +%s)
# shellcheck disable=SC2086
(cd "$REPO" && HIP_VISIBLE_DEVICES=$gpus CUDA_VISIBLE_DEVICES=$gpus CU_NUM=$CU_NUM \
    PYTHONPATH=$(pypath 053) timeout --signal=INT --kill-after=60 "$RUN_TIMEOUT" \
    python3 ${SCRIPT:-/tmp/exact_bench.py} --world "$world" --model "$model" --routing "$routing" \
    --configs ${CONFIGS:-main large hybrid} --rounds 3 --layers ${LAYERS:-8} --mtp 0 \
    --copies 4 ${EXTRA:-} --cases "${cases[@]}" --csv "$D/$name.csv") >"$D/$name.log" 2>&1
rc=$?
echo "$(date +%T) exact $name -> rc=$rc $(($(date +%s) - start))s" | tee -a "$D/runs.log"
exit $rc
