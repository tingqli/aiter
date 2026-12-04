#!/bin/bash
# tests.sh [FLY ...]: the correctness suite with each FlyDSL (default 053; 040 needs
# FLY040 or a 0.4.0 interpreter): the EP4 configs two at a time on G0 and G1, then the
# EP8 ones on G8. Logs: $OUT/tests/<config>_<fly>.log; summary: summarize.py.
# shellcheck source=common.sh
source "$(dirname "$0")/common.sh"
G0=${G0:-0,1,2,3} G1=${G1:-4,5,6,7} G8=${G8:-0,1,2,3,4,5,6,7}
T=$OUT/tests
for F in "${@:-053}"; do
    (
        run test "$F" "$G0" "$T/ep4_v41_$F.log" --world 4 --model DeepSeek-V4.1-Flash -m 2048 16384
        run test "$F" "$G0" "$T/ep4_mimo_$F.log" --world 4 --model MiMo-V2.6-Flash -m 16384
    ) &
    (
        run test "$F" "$G1" "$T/ep4_v4_$F.log" --world 4 --model DeepSeek-V4-Flash -m 2048
        run test "$F" "$G1" "$T/ep4_v41_r4_$F.log" --world 4 --model DeepSeek-V4.1-Flash \
            --redundant 4 -m 2048
    ) &
    wait
    run test "$F" "$G8" "$T/ep8_v41_r8_$F.log" --world 8 --model DeepSeek-V4.1-Flash \
        --redundant 8 -m 2048 16384
    run test "$F" "$G8" "$T/ep8_v4_$F.log" --world 8 --model DeepSeek-V4-Flash -m 16384
done
echo "$(date +%T) tests.sh $* done" | tee -a "$OUT/runs.log"
