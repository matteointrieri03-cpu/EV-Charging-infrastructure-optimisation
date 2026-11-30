#!/usr/bin/env bash
set -Eeuo pipefail

cd "$HOME/EV-Charging-infrastructure-optimisation/02_Notebooks"
: "${SOLNA_BACKUP_DIR:?Set SOLNA_BACKUP_DIR to the verified timestamped backup folder before launching}"
export SOLNA_SOURCE="${SOLNA_SOURCE:-solna_annual.py}"

# KTH conda environment; base shell may not initialize conda.
if [[ -f "$HOME/miniforge3/etc/profile.d/conda.sh" ]]; then
  source "$HOME/miniforge3/etc/profile.d/conda.sh"
else
  echo '[ERROR] conda.sh not found at expected KTH path' >&2
  exit 1
fi
conda activate solna_ev

# 4 threads in BLAS and the Gurobi model parameter patched by the Python runner.
export OMP_NUM_THREADS=4
export OPENBLAS_NUM_THREADS=4
export MKL_NUM_THREADS=4
export NUMEXPR_NUM_THREADS=4
export VECLIB_MAXIMUM_THREADS=4
export MPLBACKEND=Agg
export PYTHONUNBUFFERED=1
export PYTHONDONTWRITEBYTECODE=1
export MALLOC_ARENA_MAX=2

# Local disk for Gurobi node files; do not fill the limited AFS home quota.
export GRB_NODEFILE_DIR="/tmp/${USER}_solna_gurobi_nodes_30_11"
mkdir -p "$GRB_NODEFILE_DIR" logs
# Exact environment variable referenced by solna_annual.py
export SOLNA_NODEDIR="$GRB_NODEFILE_DIR"

# Removing process *virtual* memory limits cannot increase physical RAM (15 GiB).
ulimit -t unlimited || true
ulimit -v unlimited || true
ulimit -m unlimited || true

RUNSTAMP="$(date +%Y%m%d_%H%M%S)"
LOG="$PWD/logs/solna_resume_30_11_${RUNSTAMP}.log"
AUTHLOG="$PWD/logs/solna_auth_30_11_${RUNSTAMP}.log"
ln -sfn "$(basename "$LOG")" logs/latest.log

echo "[INFO] Python: $(command -v python)"
echo "[INFO] Output log: $LOG"
echo "[INFO] Backup: $SOLNA_BACKUP_DIR"
echo "[INFO] Node directory: $GRB_NODEFILE_DIR"
free -h
df -h /tmp
fs listquota "$HOME" || true
klist -f || true
tokens || true

# Preflight: absolutely no optimization is launched by --check.
python -u solna_resume_30_11.py --check 2>&1 | tee -a "$LOG"

echo '[INFO] Starting 30..11 solve; Kerberos renewal attempted every 30 minutes.'
# The ticket MUST be renewable. When its renewal window expires or the KDC
# disallows renewal, automatic renewal cannot continue without new credentials.
(
  while sleep 1800; do
    if kinit -R >/dev/null 2>&1; then
      if command -v aklog >/dev/null 2>&1; then
        aklog kth.se || echo "[WARN] aklog failed: $(date -Is)"
      else
        echo "[WARN] aklog unavailable: $(date -Is)"
      fi
      echo "[AUTH] Kerberos renewal attempt successful: $(date -Is)"
      klist -f || true
      tokens || true
    else
      echo "[WARN] kinit -R FAILED: $(date -Is): ticket may be nonrenewable/expired; check manually."
    fi
  done
) >> "$AUTHLOG" 2>&1 &
AUTH_PID=$!
cleanup() {
  kill "$AUTH_PID" 2>/dev/null || true
  wait "$AUTH_PID" 2>/dev/null || true
}
trap cleanup EXIT

nice -n 10 python -u solna_resume_30_11.py 2>&1 | tee -a "$LOG"
echo "[DONE] Run finished $(date -Is)"
