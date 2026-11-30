#!/usr/bin/env python3
"""Conservative continuation of the Solna annual PuLP/Gurobi analysis.

S2: fill missing chargers 30..11 and keep existing KPI rows.
S3: solve 30..11, with one checkpoint per completed charger count.
S1: NEVER re-run or alter its sensitivity CSV.

Run from 02_Notebooks. Requires SOLNA_BACKUP_DIR and optionally SOLNA_SOURCE.
The original model (solna_annual.py) is loaded only up to the first scenario call.
"""

import ast
import csv
import gc
import math
import os
import re
import shutil
import sys
import tempfile
import traceback
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = Path(os.environ.get('SOLNA_SOURCE', 'solna_annual.py'))
if not SOURCE.is_absolute():
    SOURCE = HERE / SOURCE
OUTPUT = HERE.parent / '03_outputs'
S1 = OUTPUT / 'solna_scenario_1___no_downtime_sensitivity.csv'
S2 = OUTPUT / 'solna_scenario_2___1h_downtime_sensitivity.csv'
S3 = OUTPUT / 'solna_scenario_3___2h_downtime_sensitivity.csv'
OVERALL_HOURLY = OUTPUT / 'solna_best_configuration_hourly.csv'
START, END = 30, 11

# Exact mapping from the source solna_annual.py's result_columns dictionary.
# CSV column -> run_market_optimization result dictionary key.
CSV_RESULT_MAP = {
    'PV_Capacity_kWp': 'PV_capacity_kWp',
    'Charger_Equipment_CAPEX_EUR': 'Charger_Equipment_CAPEX',
    'Charger_Installation_CAPEX_EUR': 'Charger_Infrastructure_CAPEX',
    'Total_Charger_CAPEX_EUR': 'Total_CAPEX_chargers',
    'Total_PV_CAPEX_EUR': 'Total_CAPEX_PV',
    'Total_CAPEX_EUR': 'Total_CAPEX',
    'Annualized_Charger_CAPEX_EUR_year': 'Annualized_CAPEX_chargers',
    'Annualized_PV_CAPEX_EUR_year': 'Annualized_CAPEX_PV',
    'Annualized_Total_CAPEX_EUR_year': 'Annualized_total_CAPEX',
    'Grid_Spot_Cost_EUR_year': 'Grid_Spot_Costs',
    'Grid_Purchase_Addons_EUR_year': 'Grid_Purchase_Addons',
    'Electricity_Purchase_Cost_EUR_year': 'Charging_Costs',
    'Charger_Maintenance_EUR_year': 'Op_and_maintance_costs',
    'PV_Maintenance_EUR_year': 'PV_annual_OPEX',
    'Total_OPEX_EUR_year': 'Total_OPEX',
    'PV_Export_Revenue_EUR_year': 'PV_Revenues',
    'V2G_Revenue_EUR_year': 'V2G_Revenues',
    'Total_Revenue_EUR_year': 'Annual_Revenues',
    'Gross_Annual_Cost_EUR_year': 'Gross_Annual_Costs',
    'Net_AEC_EUR_year': 'Net_AEC',
    'PV_Production_kWh': 'Annual_PV_Production_kWh',
    'PV_Self_Consumed_kWh': 'PV_Self_Consumed_kWh',
    'PV_Exported_kWh': 'PV_Exported_kWh',
    'PV_Self_Consumption_pct': 'PV_Self_Consumption_pct',
    'Grid_Imported_kWh': 'Grid_Imported_kWh',
    'V2G_Exported_kWh': 'V2G_Exported_kWh',
    'EV_Charging_Energy_kWh': 'EV_Charging_Energy_kWh',
    'Peak_Grid_Power_kW': 'Peak_Grid_Power_kW',
    'Peak_Charger_Power_kW': 'Peak_Charger_Power_kW',
    'Occupied_Charger_Hours': 'Occupied_Charger_Hours',
    'Downtime_Charger_Hours': 'Downtime_Charger_Hours',
    'Total_Releases': 'Total_Releases',
}
META = {'Scenario', 'Step', 'Downtime_h', 'Number_of_Chargers', 'Status'}
EXPECTED_FIELDS = META | set(CSV_RESULT_MAP)


def load_csv(path):
    if not path.is_file() or path.stat().st_size == 0:
        return None, []
    with path.open(newline='', encoding='utf-8-sig') as stream:
        reader = csv.DictReader(stream)
        return reader.fieldnames, list(reader)


def atomic_csv(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, scratch = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', newline='', encoding='utf-8') as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='raise')
            writer.writeheader()
            writer.writerows(rows)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(scratch, path)
    finally:
        if os.path.exists(scratch):
            os.unlink(scratch)


def num_chargers(row):
    return int(float(row['Number_of_Chargers']))


def valid(row):
    return row['Status'].strip().lower() == 'optimal' and math.isfinite(float(row['Net_AEC_EUR_year']))


def scenario_rows(rows, name, downtime):
    output = {}
    for row in rows:
        n = num_chargers(row)
        if n < END or n > START:
            print(f'[OUT OF RANGE] {name}: keeping {n} in backup, excluding from 30..11 output', flush=True)
            continue
        if n in output:
            raise RuntimeError(f'Duplicate {name} charger count {n}: manual inspection needed')
        if row['Scenario'] != name or int(float(row['Downtime_h'])) != downtime:
            raise RuntimeError(f'Unexpected scenario metadata for charger count {n}: {row}')
        output[n] = row
    return output


def check_fields(fields, rows, name):
    if not fields:
        if rows:
            raise RuntimeError(f'{name}: rows without header')
        return
    if len(fields) != len(set(fields)):
        raise RuntimeError(f'{name}: duplicate CSV column names')
    missing = EXPECTED_FIELDS - set(fields)
    unknown = set(fields) - EXPECTED_FIELDS
    if missing or unknown:
        raise RuntimeError(f'{name}: CSV schema mismatch. Missing={sorted(missing)}, Extra={sorted(unknown)}')
    for row in rows:
        if None in row:
            raise RuntimeError(f'{name}: malformed row with more entries than the header')
        num_chargers(row)
        row['Status']
        if row['Status'].strip().lower() == 'optimal' and not valid(row):
            raise RuntimeError(f'{name}: Optimal row without numeric finite Net_AEC')


def original_sweep_start(tree):
    # solna_annual.py runs its scenarios at top level as Assign(Call(run_sensitivity_analysis)).
    # The model functions and all data are above these assignments.
    def direct_call(fn):
        return isinstance(fn, ast.Call) and isinstance(fn.func, ast.Name) and fn.func.id == 'run_sensitivity_analysis'
    for node in tree.body:
        value = getattr(node, 'value', None)
        if direct_call(value):
            return node.lineno
        if isinstance(node, ast.Expr) and direct_call(node.value):
            return node.lineno
    raise RuntimeError('Original scenario calls not found; refusing to execute source unsafely')


def load_model(check_only):
    if not SOURCE.is_file():
        raise FileNotFoundError(f'Source Python does not exist: {SOURCE}')
    content = SOURCE.read_text(encoding='utf-8')
    tree = ast.parse(content, filename=str(SOURCE))
    stop_at = original_sweep_start(tree)
    head = ''.join(content.splitlines(keepends=True)[:stop_at-1])
    for symbol in ('def run_market_optimization', 'def export_hourly_results',
                   'def free_optimization_result', 'def run_sensitivity_analysis'):
        if symbol not in head:
            raise RuntimeError(f'Missing source definition above sweep: {symbol}')
    # Source already uses Threads=4 and NodefileDir=os.environ["SOLNA_NODEDIR"].
    # Do not change its physical/economic constraints.
    if not re.search(r'\bThreads\s*=\s*4\b', head):
        raise RuntimeError('Expected Threads=4 in original model; inspect Gurobi settings')
    if 'NodefileDir=' not in head or 'SOLNA_NODEDIR' not in head:
        raise RuntimeError('Expected NodefileDir=os.environ["SOLNA_NODEDIR"] in original model')
    compiled = compile(head, str(SOURCE), 'exec')
    if check_only:
        print(f'[OK] Original model compiled. First scenario call starts line {stop_at}; it will NOT execute.', flush=True)
        return None
    namespace = {'__name__': '_solna_model_only_', '__file__': str(SOURCE)}
    exec(compiled, namespace)
    if not callable(namespace.get('run_market_optimization')) or not namespace.get('V'):
        raise RuntimeError('Model or EV fleet not available in source preamble')
    print(f'[OK] Model loaded: {SOURCE.name}; EVs={len(namespace["V"])}; Threads=4', flush=True)
    return namespace


def row_from_result(result, fields, name, downtime, n):
    row = {
        'Scenario': name,
        'Step': str(START-n),
        'Downtime_h': str(downtime),
        'Number_of_Chargers': str(n),
        'Status': str(result['status']),
    }
    for col, key in CSV_RESULT_MAP.items():
        value = result.get(key)
        if value is None or (isinstance(value, (float, int)) and not math.isfinite(value)):
            raise RuntimeError(f'Solved case S{downtime+1}, {n} chargers: invalid KPI {col}/{key}: {value}')
        row[col] = str(value)
    return {col: row[col] for col in fields}


def checkpoint(path, fields, by_n):
    rows = []
    for n in sorted(by_n, reverse=True):
        if END <= n <= START:
            row = dict(by_n[n])
            # Original S2 sweep used steps 0..9 for n=20..11; normalize to 30..11.
            row['Step'] = str(START-n)
            rows.append(row)
    atomic_csv(path, fields, rows)
    return len(rows)


def backup_existing_file(path, backup_dir):
    if path.is_file():
        dest = backup_dir / path.name
        if not dest.exists():
            shutil.copy2(path, dest)
            print(f'[BACKUP] Saved existing hourly file: {dest}', flush=True)


def export_hourly_atomic(namespace, result, destination):
    """Use the exact original export format and atomically publish the output."""
    scratchname = f'.solna_resume_hourly_{uuid.uuid4().hex}.csv'
    scratch = OUTPUT / scratchname
    try:
        namespace['export_hourly_results'](result, scratchname)
        fields, rows = load_csv(scratch)
        if not fields or len(rows) != len(result['T']):
            raise RuntimeError(f'Incomplete hourly output for {destination.name}: {len(rows)} rows')
        atomic_csv(destination, fields, rows)
    finally:
        scratch.unlink(missing_ok=True)


def save_hourly(namespace, result, n, scenario_no, improving_scenario, improving_global, backup_dir):
    if not improving_scenario and not improving_global:
        return
    if improving_scenario:
        scenario_file = OUTPUT / f'solna_best_{scenario_no-1}h_downtime_hourly.csv'
        backup_existing_file(scenario_file, backup_dir)
        export_hourly_atomic(namespace, result, scenario_file)
        print(f'[SCENARIO HOURLY] New best S{scenario_no}, n={n} -> {scenario_file.name}', flush=True)
    if improving_global:
        candidate = OUTPUT / 'solna_candidate_best_hourly_30_11.csv'
        export_hourly_atomic(namespace, result, candidate)
        existing_cols, existing_rows = load_csv(OVERALL_HOURLY)
        candidate_cols, candidate_rows = load_csv(candidate)
        if existing_cols is not None and (existing_cols != candidate_cols or len(existing_rows) != len(candidate_rows)):
            print('[PRESERVED] Overall hourly schema mismatch: candidate saved separately.', flush=True)
        else:
            backup_existing_file(OVERALL_HOURLY, backup_dir)
            atomic_csv(OVERALL_HOURLY, candidate_cols, candidate_rows)
            print(f'[GLOBAL HOURLY] New best S{scenario_no}, n={n} -> {OVERALL_HOURLY.name}', flush=True)


def run(check_only=False):
    backup_var = os.environ.get('SOLNA_BACKUP_DIR')
    if not backup_var:
        raise RuntimeError('SOLNA_BACKUP_DIR is required')
    backup = Path(backup_var).resolve()
    for required in (S2, SOURCE):
        if not required.is_file():
            raise RuntimeError(f'Missing required source file: {required}')
        if not (backup / required.name).is_file():
            raise RuntimeError(f'Missing backup of {required.name}: {backup}')
    if not S1.is_file():
        raise RuntimeError(f'Scenario 1 CSV missing (needed for global Net_AEC comparison): {S1}')
    if not (backup / S1.name).is_file():
        raise RuntimeError('Scenario 1 CSV missing from backup')
    if OVERALL_HOURLY.exists() and not (backup / OVERALL_HOURLY.name).is_file():
        raise RuntimeError('Existing overall hourly not in backup: copy it before continuing')

    fields1, rows1 = load_csv(S1)
    fields2, rows2 = load_csv(S2)
    fields3, rows3 = load_csv(S3)
    if not fields2 or not rows2:
        raise RuntimeError('Scenario 2 checkpoint CSV missing or empty')
    check_fields(fields1, rows1, 'Scenario 1')
    check_fields(fields2, rows2, 'Scenario 2')
    check_fields(fields3, rows3, 'Scenario 3')
    if fields1 != fields2 or (fields3 and fields3 != fields2):
        raise RuntimeError('Different CSV column order/schema among scenarios')

    by2 = scenario_rows(rows2, 'Scenario 2 - 1h downtime', 1)
    by3 = scenario_rows(rows3, 'Scenario 3 - 2h downtime', 2)
    old_s2 = {n for n, row in by2.items() if valid(row)}
    old_s3 = {n for n, row in by3.items() if valid(row)}
    if old_s2:
        print(f'[EXISTING] Scenario 2 checkpoint charger counts: {sorted(old_s2, reverse=True)}', flush=True)
    plan2 = [n for n in range(START, END-1, -1) if n not in old_s2]
    plan3 = [n for n in range(START, END-1, -1) if n not in old_s3]
    print(f'[PLAN] S2 da risolvere: {plan2}', flush=True)
    print(f'[PLAN] S3 da risolvere: {plan3}', flush=True)

    existing_global = [float(r['Net_AEC_EUR_year']) for r in rows1 + rows2 + rows3 if valid(r)]
    if not existing_global:
        raise RuntimeError('No valid old Net_AEC values to compare against')
    best_global = min(existing_global)
    best_per = {
        2: min([float(r['Net_AEC_EUR_year']) for r in rows2 if valid(r)], default=math.inf),
        3: min([float(r['Net_AEC_EUR_year']) for r in rows3 if valid(r)], default=math.inf),
    }
    print(f'[BEST] Historical global Net_AEC = {best_global:.6f} EUR/year', flush=True)
    if not OVERALL_HOURLY.is_file():
        print('[WARN] Overall hourly file missing: old winning hourly cannot be reconstructed from KPI CSV alone.', flush=True)
    namespace = load_model(check_only)
    if check_only:
        print('[CHECK OK] Original scenarios were not executed; no optimization or CSV modification.', flush=True)
        return

    if not os.environ.get('SOLNA_NODEDIR') or not Path(os.environ['SOLNA_NODEDIR']).is_dir():
        raise RuntimeError('SOLNA_NODEDIR must point to an existing local disk directory for Gurobi')
    for number, downtime, name, path, by_n in (
        (2, 1, 'Scenario 2 - 1h downtime', S2, by2),
        (3, 2, 'Scenario 3 - 2h downtime', S3, by3),
    ):
        for n in range(START, END-1, -1):
            if n in by_n and valid(by_n[n]):
                print(f'[SKIP] S{number}, {n} chargers (existing optimal checkpoint)', flush=True)
                continue
            print(f'--- Scenario {number} - {downtime}h downtime | chargers = {n} ---', flush=True)
            result = namespace['run_market_optimization'](n, namespace['V'], downtime)
            try:
                if result.get('status') != 'Optimal' or result.get('Net_AEC') is None:
                    raise RuntimeError(f'Scenario {number}, {n}: solver status={result.get("status")}. No KPI checkpoint written.')
                row = row_from_result(result, fields2, name, downtime, n)
                by_n[n] = row
                how_many = checkpoint(path, fields2, by_n)
                print(f'[CHECKPOINT] Scenario {number}, {n} chargers; CSV rows={how_many}', flush=True)
                objective = float(result['Net_AEC'])
                improving_scenario = objective < best_per[number] - 1e-7
                improving_global = objective < best_global - 1e-7
                save_hourly(namespace, result, n, number, improving_scenario, improving_global, backup)
                best_per[number] = min(best_per[number], objective)
                best_global = min(best_global, objective)
            finally:
                # Dispose Gurobi native memory, not just the Python dict.
                namespace['free_optimization_result'](result)
                del result
                gc.collect()
        missing = [n for n in range(START, END-1, -1) if n not in by_n or not valid(by_n[n])]
        if missing:
            raise RuntimeError(f'Scenario {number} incomplete, missing optimal cases: {missing}')
        print(f'[DONE] Scenario {number} complete, 30..11 inclusive; {path.name}', flush=True)


if __name__ == '__main__':
    try:
        run(check_only='--check' in sys.argv)
    except Exception as exc:
        print(f'[STOP - CHECKPOINTS PRESERVED] {exc}', file=sys.stderr, flush=True)
        traceback.print_exc()
        sys.exit(1)
