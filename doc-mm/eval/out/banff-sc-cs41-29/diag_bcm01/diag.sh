#!/bin/bash
# Diagnostic (not part of the eval): main / large / hybrid with the hybrid kernel's
# 128-row main tasks built with W cache modifiers DIAG_BCM1 / DIAG_BCM2 (default 0 / 1,
# what the main path uses past big_tokens; the hybrid path ships 2 / 2 = nt).
# Own FlyDSL cache dir, outputs in $OUT/diag_bcm<B1><B2>/. Usage: bash /tmp/diag.sh
# shellcheck source=/dev/null
source /sgl-workspace/aiter/doc-mm/eval/common.sh
B1=${DIAG_BCM1:-0} B2=${DIAG_BCM2:-1}
D=$OUT/diag_bcm$B1$B2
mkdir -p "$D"
G4=0,1,2,3 G8=0,1,2,3,4,5,6,7
UNI=uniform RAND=dist:$EVAL/data/random100k.pt
d() {
    local name=$1 gpus=$2 world=$3 model=$4 routing=$5 busy start rc
    shift 5
    busy=$(busy_pids "$gpus")
    if [[ -n $busy ]]; then
        echo "$(date +%T) diag $name -> refused: pid(s) $busy" | tee -a "$D/runs.log"
        return 75
    fi
    printf '%s\n' "$@" >"$D/$name.cases"
    start=$(date +%s)
    (cd "$REPO" && HIP_VISIBLE_DEVICES=$gpus CUDA_VISIBLE_DEVICES=$gpus CU_NUM=$CU_NUM \
        DIAG_BCM1=$B1 DIAG_BCM2=$B2 FLYDSL_RUNTIME_CACHE_DIR=/tmp/flydsl-diag \
        PYTHONPATH=$(pypath 053) timeout --signal=INT --kill-after=60 "$RUN_TIMEOUT" \
        python3 /tmp/diag_bench.py --world "$world" --model "$model" --routing "$routing" \
        --configs main large hybrid --rounds 3 --layers 8 --mtp 0 --copies 4 \
        --cases "$@" --csv "$D/$name.csv") >"$D/$name.log" 2>&1
    rc=$?
    echo "$(date +%T) diag $name -> rc=$rc $(($(date +%s) - start))s" | tee -a "$D/runs.log"
}
d ep4_v4_uniform $G4 4 DeepSeek-V4-Flash $UNI extend:256 extend:3072 extend:4096 extend:8192
d ep4_mimo_uniform $G4 4 MiMo-V2.6-Flash $UNI extend:3072 extend:4096,4096,4096,2
d ep4_v41_random $G4 4 DeepSeek-V4.1-Flash "$RAND" extend:2048 extend:4096 extend:4096,2,2,2
d ep8_v41_random $G8 8 DeepSeek-V4.1-Flash "$RAND" extend:256 extend:4096 \
    extend:4096,4096,4096,4096,4096,4096,4096,2
echo "$(date +%T) diag.sh done" | tee -a "$D/runs.log"
