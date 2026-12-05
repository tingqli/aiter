#!/bin/bash
# rocprofv3 on bench_mega_moe_gfx942.py (uniform routing), one config per run.
# Usage: bash prof2.sh NAME GPUS WORLD CONFIG MODE ROWS...   MODE: trace | pmcA | pmcB
# -> /tmp/roof/out/NAME_CONFIG_MODE/ and .sum
# shellcheck source=/dev/null
source /sgl-workspace/aiter/doc-mm/eval/common.sh
name=$1 gpus=$2 world=$3 cfg=$4 mode=$5
shift 5
cases=()
for n in "$@"; do cases+=("extend:$n"); done
busy=$(busy_pids "$gpus")
if [[ -n $busy ]]; then
    echo "$(date +%T) prof2 $name $cfg $mode -> refused: pid(s) $busy"
    exit 75
fi
dir=/tmp/roof/out/${name}_${cfg}_$mode
rm -rf "$dir"; mkdir -p /tmp/roof/out
case $mode in
trace) prof=(--kernel-trace) ;;
pmcA) prof=(--pmc FETCH_SIZE SQ_VALU_MFMA_BUSY_CYCLES GRBM_GUI_ACTIVE --kernel-include-regex "${KRE:-megamoe_(ep|large|hybrid)}") ;;
pmcC) prof=(--pmc SQ_INSTS_VALU SQ_INSTS_MFMA SQ_ACTIVE_INST_VALU SQ_INSTS_VALU_CVT SQ_WAVE_CYCLES GRBM_GUI_ACTIVE --kernel-include-regex "${KRE:-megamoe_(ep|large|hybrid)}") ;;
pmcB) prof=(--pmc WRITE_SIZE SQ_BUSY_CU_CYCLES --kernel-include-regex "${KRE:-megamoe_(ep|large|hybrid)}") ;;
esac
(cd "$REPO" && HIP_VISIBLE_DEVICES=$gpus CUDA_VISIBLE_DEVICES=$gpus CU_NUM=$CU_NUM \
    PYTHONPATH=$(pypath 053) timeout --signal=INT --kill-after=60 900 \
    rocprofv3 "${prof[@]}" --output-format csv -d "$dir" -o %pid% -- \
    python3 op_tests/multigpu_tests/bench_mega_moe_gfx942.py --world "$world" \
    --model DeepSeek-V4.1-Flash --routing uniform --configs "$cfg" --rounds 1 \
    --layers 4 --mtp 0 --copies 2 --cases "${cases[@]}" ${EXTRA:-}) >"$dir.log" 2>&1
rc=$?
echo "$(date +%T) prof2 $name $cfg $mode -> rc=$rc"
if [[ $mode == trace ]]; then
    python3 /tmp/profsum.py "$dir" "$#" 4 > "$dir.sum"
else
    python3 /tmp/pmcsum.py "$dir" "$#" 4 > "$dir.sum"
fi
