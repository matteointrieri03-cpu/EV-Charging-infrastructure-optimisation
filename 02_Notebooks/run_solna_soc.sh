#!/usr/bin/env bash
# Launch the NEW Monday/Friday SoC annual Solna optimization.
# Run INSIDE an authenticated tmux shell, from 02_Notebooks.
set -Eeuo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

SOURCE="${SOLNA_SOURCE:-solna_annual_soc.py}"
OUT="../03_outputs"
mkdir -p "$OUT" logs

if [[ ! -r "$SOURCE" ]]; then
  echo "ERROR: Python source not readable: $SOURCE" >&2
  exit 1
fi

# Do not silently overwrite a partially completed new analysis.
if compgen -G "$OUT/solna_scenario_*_sensitivity.csv" >/dev/null || \
   [[ -e "$OUT/results_all_scenarios.csv" || -e "$OUT/solna_computational_times.csv" ]]; then
  echo "ERROR: New-run CSVs already exist in $OUT." >&2
  echo "The notebook does not automatically resume unfinished scenarios." >&2
  echo "Preserve/inspect these files before launching again." >&2
  exit 1
fi

export PYTHONUNBUFFERED=1
export PYTHONDONTWRITEBYTECODE=1
export OMP_NUM_THREADS=4
export NUMEXPR_NUM_THREADS=4
export OPENBLAS_NUM_THREADS=1
export MKL_NUM_THREADS=1
export VECLIB_MAXIMUM_THREADS=1

# The Python model explicitly sets Gurobi Threads=4.
# Independent BLAS threads are limited to avoid CPU oversubscription.

# Remove per-process shell limits where permitted. Does not bypass physical
# RAM, server quotas, scheduler/cgroup restrictions or disk space.
for flag in -t -v -m -f; do
  ulimit "$flag" unlimited 2>/dev/null || true
done
ulimit -c 0 2>/dev/null || true

RUN_ID="$(date +%Y%m%d_%H%M%S)"
LOG="logs/solna_soc_${RUN_ID}.log"
AUTHLOG="logs/solna_auth_${RUN_ID}.log"

: > "$LOG"
ln -sfn "$(basename "$LOG")" logs/latest.log
exec > >(tee -a "$LOG") 2>&1

NODEDIR="$(mktemp -d "/tmp/solna_nodes_${USER:-user}_XXXXXX")"
export SOLNA_NODEDIR="$NODEDIR"
AUTH_PID=""

cleanup() {
  rc=$?
  trap - EXIT INT TERM
  if [[ -n "$AUTH_PID" ]]; then
    kill "$AUTH_PID" 2>/dev/null || true
    wait "$AUTH_PID" 2>/dev/null || true
  fi
  # Only remove the directory this script created.
  [[ -n "$NODEDIR" && -d "$NODEDIR" ]] && rm -rf -- "$NODEDIR" || true
  printf '\n[RUN END] exit=%s at %s\n' "$rc" "$(date -Is)"
  exit "$rc"
}
trap cleanup EXIT

printf '[RUN START] %s | host=%s | workdir=%s\n' "$(date -Is)" "$(hostname)" "$PWD"
printf '[MODEL] %s\n[LOG] %s\n[NODEDIR] %s\n' "$SOURCE" "$LOG" "$NODEDIR"

# Check that we are inside an authenticated KTH shell.
if ! klist -s; then
  echo 'ERROR: No valid Kerberos ticket. Run kinit and aklog inside this tmux shell.' >&2
  exit 1
fi
if command -v aklog >/dev/null 2>&1; then
  aklog kth.se || { echo 'ERROR: aklog failed; AFS may be inaccessible.' >&2; exit 1; }
fi

CONDA_SH="$HOME/miniforge3/etc/profile.d/conda.sh"
if [[ ! -r "$CONDA_SH" ]]; then
  echo "ERROR: cannot read $CONDA_SH. Check AFS token and permissions." >&2
  exit 1
fi
# shellcheck source=/dev/null
source "$CONDA_SH"
conda activate solna_ev

printf '[ENV] Python: %s\n' "$(command -v python)"
python --version
printf '[LIMITS]\n'; ulimit -a
printf '[RAM]\n'; free -h || true
printf '[TMP DISK]\n'; df -h /tmp || true
printf '[AFS QUOTA]\n'; fs listquota ~ || true
printf '[AUTH]\n'; klist -f || true; tokens || true

python - <<'PY'
import ast, pathlib, sys
import pandas as pd
import pulp, gurobipy

p=pathlib.Path('solna_annual_soc.py')
s=p.read_text()
tree=ast.parse(s)
required=(
  'SummerInitial_SoC_monday', 'WinterInitial_SoC_monday',
  'solver_time_limit_seconds', 'solver_max_accepted_gap',
  'TimeLimitAccepted', 'MIP_Gap_pct',
  'scenario_1_results = run_sensitivity_analysis(',
  'scenario_2_results = run_sensitivity_analysis(',
  'scenario_3_results = run_sensitivity_analysis(',
)
missing=[item for item in required if item not in s]
if missing:
  sys.exit('ERROR: source is not the latest Monday/Friday version: '+str(missing))

# Validate literal parameter assignments and solver thread specification.
assignments={}
for node in tree.body:
  if isinstance(node,ast.Assign):
    for tgt in node.targets:
      if isinstance(tgt,ast.Name):
        try: assignments[tgt.id]=ast.literal_eval(node.value)
        except (ValueError,TypeError): pass
assert assignments.get('max_charger_bays_in_parking_lot') == 30
assert assignments.get('min_number_of_chargers') == 6
assert assignments.get('Max_SoC_constraint') == 0.8
assert 'Threads=4' in s or 'Threads = 4' in s
assert 'NodefileDir=' in s
assert 'timeLimit=solver_time_limit_seconds' in s

fleet=pathlib.Path('ev_fleet_schedule.csv')
assert fleet.is_file(), f'Missing {fleet}'
df=pd.read_csv(fleet)
assert len(df)==60, f'Expected 60 vehicles, got {len(df)}'
for col in ('SummerInitial_SoC_monday','WinterInitial_SoC_monday'):
  assert col in df, f'Missing {col}'
  values=pd.to_numeric(df[col],errors='raise')
  assert values.notna().all() and values.between(.2,.8).all(), f'Invalid {col}: expected 0.2..0.8'
for inp in (
  '../01_Inputs/el_spot_price_SE3_2023_UTC.csv',
  '../01_Inputs/Timeseries_59.360_18.001_SA3_1kWp_crystSi_14_i47deg_2022_2023.csv',
):
  assert pathlib.Path(inp).is_file(), f'Missing cached input: {inp}'
print('[PREFLIGHT OK] 3 scenarios; 30->6 chargers; new SoC; 2h/Gurobi; 4 threads.')
print('[DEPENDENCIES] PuLP', pulp.__version__, 'Gurobi', gurobipy.gurobi.version())
PY

# Ticket renewal: Kerberos renewal works ONLY until renewable lifetime expires.
# Run in the inherited session context to retain access to AFS cache/PAG.
(
  while true; do
    sleep 1800 || break
    if kinit -R >> "$AUTHLOG" 2>&1; then
      if aklog kth.se >> "$AUTHLOG" 2>&1; then
        echo "$(date -Is) [AUTH] Kerberos + AFS renewed" >> "$AUTHLOG"
      else
        echo "$(date -Is) [AUTH WARNING] aklog failed" >> "$AUTHLOG"
      fi
    else
      echo "$(date -Is) [AUTH WARNING] kinit -R failed; renewable lifetime may be exhausted" >> "$AUTHLOG"
    fi
  done
) &
AUTH_PID=$!
printf '[AUTH] Renewal attempts every 30 minutes. See %s\n' "$AUTHLOG"
printf '[SOLVE] Starting complete NEW run...\n'

# Real-time log lines appear in logs/latest.log.
# If you Ctrl-C, the current case is interrupted; previously completed CSVs remain.
python -u "$SOURCE"
