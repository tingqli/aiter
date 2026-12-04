#!/bin/bash
# Kernel trace of exact_bench runs, one config at a time.
# Usage: bash /tmp/prof.sh NAME GPUS WORLD MODEL E K ROUTING "CONFIGS" R...
# -> /tmp/prof/NAME_<config>/<pid>_kernel_trace.csv and a summary per config.
# shellcheck source=/dev/null
source /sgl-workspace/aiter/doc-mm/eval/common.sh
name=$1 gpus=$2 world=$3 model=$4 E=$5 K=$6 routing=$7 configs=$8
shift 8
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
LAYERS=${LAYERS:-4}
mkdir -p /tmp/prof
for cfg in $configs; do
    busy=$(busy_pids "$gpus")
    if [[ -n $busy ]]; then
        echo "$(date +%T) prof $name $cfg -> refused: pid(s) $busy"
        exit 75
    fi
    dir=/tmp/prof/${name}_$cfg
    rm -rf "$dir"
    (cd "$REPO" && HIP_VISIBLE_DEVICES=$gpus CUDA_VISIBLE_DEVICES=$gpus CU_NUM=$CU_NUM \
        PYTHONPATH=$(pypath 053) timeout --signal=INT --kill-after=60 900 \
        rocprofv3 --kernel-trace --output-format csv -d "$dir" -o %pid% -- \
        python3 /tmp/exact_bench.py --world "$world" --model "$model" \
        --routing "$routing" --configs "$cfg" --rounds 1 --layers "$LAYERS" --mtp 0 \
        --copies 2 --cases "${cases[@]}") >"$dir.log" 2>&1
    echo "$(date +%T) prof $name $cfg -> rc=$?"
    python3 /tmp/profsum.py "$dir" "$#" "$LAYERS" > "$dir.sum"
done
