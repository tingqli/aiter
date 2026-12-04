#!/bin/bash
# Hardware counters of the mega kernels (single pass), one config per run.
# Usage: bash /tmp/pmc.sh NAME GPUS WORLD MODEL E K ROUTING "CONFIGS" "COUNTERS" R...
# -> /tmp/pmc/NAME_<config>/ and /tmp/pmc/NAME_<config>.sum
# shellcheck source=/dev/null
source /sgl-workspace/aiter/doc-mm/eval/common.sh
name=$1 gpus=$2 world=$3 model=$4 E=$5 K=$6 routing=$7 configs=$8 counters=$9
shift 9
cases=()
for R in "$@"; do
    if [[ $routing == src0 ]]; then
        n=$(((E * R + K - 1) / K))
        rest=$(printf ',2%.0s' $(seq $((world - 1))))
        cases+=("extend:$n$rest")
    else
        cases+=("extend:$(((E * R + world * K - 1) / (world * K)))")
    fi
done
LAYERS=${LAYERS:-2}
mkdir -p /tmp/pmc
for cfg in $configs; do
    busy=$(busy_pids "$gpus")
    if [[ -n $busy ]]; then
        echo "$(date +%T) pmc $name $cfg -> refused: pid(s) $busy"
        exit 75
    fi
    dir=/tmp/pmc/${name}_$cfg
    rm -rf "$dir"
    # shellcheck disable=SC2086
    (cd "$REPO" && HIP_VISIBLE_DEVICES=$gpus CUDA_VISIBLE_DEVICES=$gpus CU_NUM=$CU_NUM \
        PYTHONPATH=$(pypath 053) timeout --signal=INT --kill-after=60 900 \
        rocprofv3 --pmc $counters --kernel-include-regex "megamoe_(ep|large|hybrid)" \
        --output-format csv -d "$dir" -o %pid% -- \
        python3 ${SCRIPT:-/tmp/exact_bench.py} --world "$world" --model "$model" \
        --routing "$routing" --configs "$cfg" --rounds 1 --layers "$LAYERS" --mtp 0 \
        --copies 2 --cases "${cases[@]}") >"$dir.log" 2>&1
    echo "$(date +%T) pmc $name $cfg -> rc=$?"
    python3 /tmp/pmcsum.py "$dir" "$#" "$LAYERS" > "$dir.sum"
done
