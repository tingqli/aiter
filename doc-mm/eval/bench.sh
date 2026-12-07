#!/bin/bash
# bench.sh [SECTION ...]: time per MoE call of main / large_M / hybrid
# (bench_mega_moe_gfx942.py, FlyDSL 0.5.3, 8 layers, 4 weight copies, 3 rounds, the
# slowest rank), one run at a time. Each run: $OUT/bench/<name>.{log,csv,cases}.
# Sections (default: all, in this order):
#   steps   extend steps of EP4 (G4) and EP8 (G8): DeepSeek-V4.1 with uniform,
#           random-ids and LongBench routing, DeepSeek-V4 and MiMo uniform
#   small   1 .. 512 rows per rank (calls that small_M does not take)
#   lheavy  DeepSeek-V4 experts of 168 / 192 / 240 rows: hybrid runs only large_M tasks
#   tail    hybrid's tail_min 128 / 160 / 192 / 224 against main
# REPEAT=N runs everything N times (names _r1 .. _rN).
# shellcheck source=common.sh
source "$(dirname "$0")/common.sh"
G4=${G4:-0,1,2,3} G8=${G8:-0,1,2,3,4,5,6,7}
B=$OUT/bench
mkdir -p "$B"
UNI=uniform RAND=dist:$EVAL/data/random100k.pt LONG=dist:$EVAL/data/longbench.pt
V41=DeepSeek-V4.1-Flash V4=DeepSeek-V4-Flash MIMO=MiMo-V2.6-Flash

# b NAME GPUS WORLD MODEL ROUTING CONFIGS EXTRA CASES...
b() {
    local name=$1 gpus=$2 world=$3 model=$4 routing=$5 configs=$6 extra=$7 r tag
    shift 7
    for r in $(seq "${REPEAT:-1}"); do
        tag=$name
        [[ ${REPEAT:-1} -gt 1 ]] && tag=${name}_r$r
        printf '%s\n' "$@" >"$B/$tag.cases"
        # shellcheck disable=SC2086  # CONFIGS / EXTRA: word lists
        run bench 053 "$gpus" "$B/$tag.log" --world "$world" --model "$model" \
            --routing "$routing" --configs $configs --rounds 3 --layers 8 --mtp 0 \
            --copies 4 $extra --cases "$@" --csv "$B/$tag.csv"
    done
}

# A case is extend:ROWS or extend:ROWS_RANK0,ROWS_RANK1,... (commas inside one word).
# shellcheck disable=SC2054
S4=(extend:256 extend:1024 extend:2048 extend:3072 extend:4096 extend:8192
    extend:4096,4096,4096,2 extend:4096,2,2,2)
# shellcheck disable=SC2054
S8=(extend:256 extend:1024 extend:2048 extend:4096 extend:8192
    extend:4096,4096,4096,4096,4096,4096,4096,2 extend:4096,2,2,2,2,2,2,2)
# shellcheck disable=SC2054
M4=(extend:1 extend:16 extend:64 extend:128 extend:256 extend:512 extend:256,2,2,2)
# shellcheck disable=SC2054
M8=(extend:1 extend:16 extend:64 extend:128 extend:256 extend:512
    extend:256,2,2,2,2,2,2,2)
# shellcheck disable=SC2054
T4=(extend:1024 extend:2048 extend:4096 extend:8192 extend:4096,2,2,2)
# shellcheck disable=SC2054
T8=(extend:1024 extend:2048 extend:4096 extend:8192 extend:4096,2,2,2,2,2,2,2)
# large_M runs only as the hybrid path's tasks now (no standalone path to compare)
ALL="main hybrid auto"

for section in "${@:-steps small lheavy tail}"; do
    for s in $section; do
        case $s in
        steps)
            b steps_ep4_v41_uniform "$G4" 4 $V41 $UNI "$ALL" "" "${S4[@]}"
            b steps_ep4_v41_random "$G4" 4 $V41 "$RAND" "$ALL" "" "${S4[@]}"
            b steps_ep4_v41_longbench "$G4" 4 $V41 "$LONG" "$ALL" "" "${S4[@]}"
            b steps_ep4_v4_uniform "$G4" 4 $V4 $UNI "$ALL" "" "${S4[@]}"
            b steps_ep4_mimo_uniform "$G4" 4 $MIMO $UNI "$ALL" "" "${S4[@]}"
            b steps_ep8_v41_uniform "$G8" 8 $V41 $UNI "$ALL" "" "${S8[@]}"
            b steps_ep8_v41_random "$G8" 8 $V41 "$RAND" "$ALL" "" "${S8[@]}"
            b steps_ep8_v41_longbench "$G8" 8 $V41 "$LONG" "$ALL" "" "${S8[@]}"
            b steps_ep8_v4_uniform "$G8" 8 $V4 $UNI "$ALL" "" "${S8[@]}"
            b steps_ep8_mimo_uniform "$G8" 8 $MIMO $UNI "$ALL" "" "${S8[@]}"
            ;;
        small)
            b small_ep4_v41_uniform "$G4" 4 $V41 $UNI "main hybrid" "" "${M4[@]}"
            b small_ep4_v41_random "$G4" 4 $V41 "$RAND" "main hybrid" "" "${M4[@]}"
            b small_ep8_v41_uniform "$G8" 8 $V41 $UNI "main hybrid" "" "${M8[@]}"
            b small_ep8_v4_uniform "$G8" 8 $V4 $UNI "main hybrid" "" "${M8[@]}"
            ;;
        lheavy)
            # rows per expert: EP4 T * 4 * 6 / 256, EP8 T * 8 * 6 / 256
            b lheavy_ep4_v4 "$G4" 4 $V4 $UNI "$ALL" "" extend:1792 extend:2048 extend:2560
            b lheavy_ep8_v4 "$G8" 8 $V4 $UNI "$ALL" "" extend:896 extend:1024 extend:1280
            ;;
        tail)
            for tm in 128 160 192 224; do
                b tail_tm${tm}_ep4_v41_random "$G4" 4 $V41 "$RAND" "main hybrid" \
                    "--hybrid-tail-min $tm" "${T4[@]}"
                b tail_tm${tm}_ep8_v41_random "$G8" 8 $V41 "$RAND" "main hybrid" \
                    "--hybrid-tail-min $tm" "${T8[@]}"
                b tail_tm${tm}_ep8_v4_uniform "$G8" 8 $V4 $UNI "main hybrid" \
                    "--hybrid-tail-min $tm" "${T8[@]}"
            done
            ;;
        *)
            echo "bench.sh: no section $s (steps small lheavy tail)" >&2
            exit 2
            ;;
        esac
    done
done
echo "$(date +%T) bench.sh $* done" | tee -a "$OUT/runs.log"
