#!/bin/bash
# Optimization runs: ob NAME GPUS WORLD MODEL ROUTING CONFIGS EXTRA CASES... (as bench.sh's b)
# into $OUT/bench (OUT = .../banff-sc-cs41-29/opt).
export OUT=/sgl-workspace/aiter/doc-mm/eval/out/banff-sc-cs41-29/opt
# shellcheck source=/dev/null
source /sgl-workspace/aiter/doc-mm/eval/common.sh
B=$OUT/bench
mkdir -p "$B"
UNI=uniform RAND=dist:$EVAL/data/random100k.pt LONG=dist:$EVAL/data/longbench.pt
V41=DeepSeek-V4.1-Flash V4=DeepSeek-V4-Flash MIMO=MiMo-V2.6-Flash
G4=${G4:-0,1,2,3} G8=0,1,2,3,4,5,6,7

ob() {
    local name=$1 gpus=$2 world=$3 model=$4 routing=$5 configs=$6 extra=$7
    shift 7
    printf '%s\n' "$@" >"$B/$name.cases"
    # shellcheck disable=SC2086
    run bench 053 "$gpus" "$B/$name.log" --world "$world" --model "$model" \
        --routing "$routing" --configs $configs --rounds 3 --layers 8 --mtp 0 \
        --copies 4 $extra --cases "$@" --csv "$B/$name.csv"
}

# ov NAME GPUS WORLD MODEL ROUTING CONFIGS EXTRA CASES...: as ob with python3 $SCRIPT
ov() {
    local name=$1 gpus=$2 world=$3 model=$4 routing=$5 configs=$6 extra=$7 busy start rc
    shift 7
    busy=$(busy_pids "$gpus")
    if [[ -n $busy ]]; then
        echo "$(date +%T) $SCRIPT $name -> refused: pid(s) $busy" | tee -a "$OUT/runs.log"
        return 75
    fi
    printf '%s\n' "$@" >"$B/$name.cases"
    start=$(date +%s)
    # shellcheck disable=SC2086
    (cd "$REPO" && HIP_VISIBLE_DEVICES=$gpus CUDA_VISIBLE_DEVICES=$gpus CU_NUM=$CU_NUM \
        PYTHONPATH=$(pypath 053):$REPO/op_tests/multigpu_tests timeout --signal=INT \
        --kill-after=60 "$RUN_TIMEOUT" python3 "$SCRIPT" --world "$world" --model "$model" \
        --routing "$routing" --configs $configs --rounds 3 --layers 8 --mtp 0 --copies 4 \
        $extra --cases "$@" --csv "$B/$name.csv") >"$B/$name.log" 2>&1
    rc=$?
    echo "$(date +%T) ${DIAG_VARIANT:-} $SCRIPT $name -> rc=$rc $(($(date +%s) - start))s" | tee -a "$OUT/runs.log"
    return $rc
}
