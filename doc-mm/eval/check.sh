#!/bin/bash
# check.sh: the environment the evaluation needs, printed and checked (no GPU work).
# Exit status: the number of failed checks.
# shellcheck source=common.sh
source "$(dirname "$0")/common.sh"
fails=0
check() {  # name, then a command that succeeds when the check passes
    local name=$1
    shift
    if "$@" >/dev/null 2>&1; then echo "ok    $name"; else echo "FAIL  $name"; fails=$((fails + 1)); fi
}
echo "repo    $REPO ($(git -C "$REPO" rev-parse --short HEAD), $(git -C "$REPO" branch --show-current))"
echo "out     $OUT"
echo "gpus    $(rocminfo 2>/dev/null | grep -c 'Name: *gfx942') x gfx942, CU_NUM=$CU_NUM"
echo "rocm    $(cat /opt/rocm/.info/version 2>/dev/null)"
echo "flydsl  053: $(flydsl_version 053 || echo none)  040: $(flydsl_version 040 || echo none)"
check "8 gfx942 GPUs" test "$(rocminfo 2>/dev/null | grep -c 'Name: *gfx942')" -ge 8
check "CU_NUM 304 or 80" test "$CU_NUM" = 304 -o "$CU_NUM" = 80
check "FlyDSL 0.5.3 on FLY053" test "$(flydsl_version 053)" = 0.5.3
check "torch with ROCm" env PYTHONPATH="$(pypath 053)" python3 -c 'import torch; assert torch.version.hip'
check "tabulate" env PYTHONPATH="$(pypath 053)" python3 -c 'import tabulate'
check "mori.shmem" env PYTHONPATH="$(pypath 053)" python3 -c 'import mori.shmem'
check "aiter from this checkout" env PYTHONPATH="$(pypath 053)" python3 -c "
import aiter, os
assert os.path.realpath(aiter.__file__).startswith(os.path.realpath('$REPO'))"
check "the hybrid path" env PYTHONPATH="$(pypath 053)" python3 -c '
from aiter.ops.flydsl.kernels.mega_moe_gfx942 import hybrid, routes
assert routes.RoutePolicy().hybrid is False'
check "routing data" test -s "$EVAL/data/random100k.pt" -a -s "$EVAL/data/longbench.pt"
busy=$(busy_pids 0,1,2,3,4,5,6,7)
check "no other process on GPUs 0-7${busy:+ (pids $busy)}" test -z "$busy"
exit $fails
