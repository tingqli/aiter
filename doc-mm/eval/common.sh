# shellcheck shell=bash
# Sourced by check.sh / tests.sh / bench.sh: paths, the GPU guard and one run of the op
# test or the bench from this checkout. Environment (all optional):
#   OUT          logs, CSVs and runs.log (default: doc-mm/eval/out/<host>)
#   FLY053       directory with FlyDSL 0.5.3 (pip install --target), put first for "053"
#   FLY040       the same for 0.4.0 (empty: the interpreter's own FlyDSL, if it is 0.4.0)
#   DEPS         directory with tabulate (pip install --target)
#   MORI_PY      mori's python/ directory when mori is built in place (empty: installed)
#   CU_NUM       the GPUs' CUs (default: rocminfo)
#   RUN_TIMEOUT  seconds after which a run is interrupted (default 2400)
REPO=$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)
EVAL=$REPO/doc-mm/eval
OUT=${OUT:-$EVAL/out/$(hostname -s)}
FLY053=${FLY053:-$HOME/mm942/flydsl-0.5.3}
FLY040=${FLY040:-}
DEPS=${DEPS:-$HOME/mm942/deps}
MORI_PY=${MORI_PY:-}
CU_NUM=${CU_NUM:-$(rocminfo 2>/dev/null | awk '/Name: *gfx942/ {g = 1} g && /Compute Unit:/ {print $3; exit}')}
RUN_TIMEOUT=${RUN_TIMEOUT:-2400}
mkdir -p "$OUT"

# PYTHONPATH of FlyDSL version FLY (053 | 040)
pypath() {
    local fly
    case $1 in
    053) fly=$FLY053 ;;
    040) fly=$FLY040 ;;
    *) echo "FlyDSL $1: 053 or 040" >&2; return 2 ;;
    esac
    echo "${fly:+$fly:}$DEPS:$REPO${MORI_PY:+:$MORI_PY}${PYTHONPATH:+:$PYTHONPATH}"
}

# the FlyDSL version Python finds on pypath FLY
flydsl_version() {
    PYTHONPATH=$(pypath "$1") python3 -c \
        'import importlib.metadata as m; print(m.version("flydsl"))' 2>/dev/null
}

# pids of the processes that hold any of GPUS (a comma list), as rocm-smi sees them
busy_pids() {
    rocm-smi --showpidgpus 2>/dev/null | awk -v want=",$1," '
      /^PID/ {pid = $2; next}
      pid != "" {
        for (i = 1; i <= NF; i++) if ($i ~ /^[0-9]+$/ && index(want, "," $i ",")) print pid
        pid = ""
      }' | sort -u | tr '\n' ' '
}

# run KIND FLY GPUS LOG [args...]: op_tests/multigpu_tests/KIND_mega_moe_gfx942.py
# (KIND test | bench) with FlyDSL FLY on GPUS, output to LOG, a line in $OUT/runs.log.
# Refuses GPUs another process holds and a FlyDSL other than the one asked for.
run() {
    local kind=$1 fly=$2 gpus=$3 log=$4 busy want have start rc
    shift 4
    busy=$(busy_pids "$gpus")
    if [[ -n $busy ]]; then
        echo "$(date +%T) $kind $fly GPUs $gpus $* -> refused: pid(s) $busy on these GPUs" |
            tee -a "$OUT/runs.log"
        return 75
    fi
    want=${fly:0:1}.${fly:1:1}.${fly:2:1}
    have=$(flydsl_version "$fly")
    if [[ $have != "$want" ]]; then
        echo "$(date +%T) $kind $fly $* -> refused: FlyDSL $have on the path, not $want" |
            tee -a "$OUT/runs.log"
        return 76
    fi
    mkdir -p "$(dirname "$log")"
    start=$(date +%s)
    (cd "$REPO" && HIP_VISIBLE_DEVICES=$gpus CUDA_VISIBLE_DEVICES=$gpus CU_NUM=$CU_NUM \
        PYTHONPATH=$(pypath "$fly") timeout --signal=INT --kill-after=60 "$RUN_TIMEOUT" \
        python3 "op_tests/multigpu_tests/${kind}_mega_moe_gfx942.py" "$@") >"$log" 2>&1
    rc=$?
    echo "$(date +%T) $kind $fly GPUs $gpus $* -> rc=$rc $(($(date +%s) - start))s $log" |
        tee -a "$OUT/runs.log"
    return $rc
}
