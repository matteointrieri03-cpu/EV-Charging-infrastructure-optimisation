#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="${1:?Provide the Python executable path}"

# Work from the notebook directory
cd "$(dirname "$0")"

# Remove CPU-time soft limit if permitted
ulimit -S -t unlimited 2>/dev/null || \
  echo "Warning: CPU-time limit could not be removed."

# Maximum 4 threads for numerical libraries
export OMP_NUM_THREADS=2
export OPENBLAS_NUM_THREADS=2
export MKL_NUM_THREADS=2
export NUMEXPR_NUM_THREADS=2

# Create a timestamped log
mkdir -p logs
LOG="logs/solna_$(date +%Y%m%d_%H%M%S).log"

# Link to the latest run
ln -sfn "$(basename "$LOG")" logs/latest.log

{
    echo "======================================"
    echo "SOLNA EV CHARGING OPTIMIZATION"
    echo "======================================"
    echo "Start: $(date)"
    echo "Host: $(hostname)"
    echo "Python: $PYTHON_BIN"
    echo "Solver threads: 2"
    echo "CPU time soft limit: $(ulimit -S -t)"
    echo "======================================"

    # Reduced priority as required on KTH shared shell
    # -u: unbuffered output for live logs
    nice -n 10 "$PYTHON_BIN" -u solna_optimization.py

    echo "======================================"
    echo "COMPLETED: $(date)"
    echo "======================================"

} 2>&1 | tee "$LOG"
