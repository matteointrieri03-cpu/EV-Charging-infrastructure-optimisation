#!/usr/bin/env python3
"""Conservative Solna resume: re-use original PuLP/Gurobi model; keep old checkpoint rows.

Run inside 02_Notebooks. This runs only S2 (30..11) and S3 (30..11).
The original script is executed only up to its first scenario sweep; if that
boundary cannot be found the program REFUSES to proceed rather than re-running S1.
"""
import ast
import csv
import math
import os
import re
import sys
import tempfile
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE / os.environ.get('SOLNA_SOURCE', 'solna_optimization.py')
OUTPUT = HERE.parent / '03_outputs'
S1 = OUTPUT / 'solna_scenario_1___no_downtime_sensitivity.csv'
S2 = OUTPUT / 'solna_scenario_2___1h_downtime_sensitivity.csv'
S3 = OUTPUT / 'solna_scenario_3___2h_downtime_sensitivity.csv'
HOURLY = OUTPUT / 'solna_best_configuration_hourly.csv'
START, END = 30, 11


def normalized(s):
    return re.sub(r'[^a-z0-9]', '', str(s).lower())


def load_csv(path):
    if not path.is_file() or path.stat().st_size == 0:
        return None, []
    with path.open(newline='', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        return reader.fieldnames, list(reader)


def atomic_csv(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmppath = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction='raise')
            writer.writeheader()
            writer.writerows(rows)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmppath, path)
    finally:
        if os.path.exists(tmppath):
            os.unlink(tmppath)


def is_sweep_stmt(node):
    if not isinstance(node, (ast.For, ast.While, ast.If, ast.With, ast.Try)):
        return False
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            fn = child.func
            if isinstance(fn, ast.Name) and fn.id == 'run_market_optimization':
                return True
    return False


def load_model_without_old_sweep(dry_run=False):
    if not SOURCE.is_file():
        raise FileNotFoundError(f'Manca {SOURCE}; non usare il notebook come sostituto senza verificare il runner.')
    src = SOURCE.read_text(encoding='utf-8')
    tree = ast.parse(src, filename=str(SOURCE))
    sweeps = [n for n in tree.body if is_sweep_stmt(n)]
    if not sweeps:
        raise RuntimeError('Non riconosco il runner dello script precedente. Arresto sicuro: nessun modello avviato.')
    first_sweep = sweeps[0]
    first_line = first_sweep.lineno
    preamble = ''.join(src.splitlines(keepends=True)[:first_line - 1])
    if 'def run_market_optimization' not in preamble:
        raise RuntimeError('La definizione del modello è dopo il runner; impossibile eseguire in sicurezza.')
    # Match only an explicit Gurobi Threads= argument. Do not alter problem constraints.
    preamble, n = re.subn(r'(?m)(\bThreads\s*=\s*)\d+', r'\g<1>4', preamble)
    if n == 0:
        raise RuntimeError('Threads= non trovato in setup solver: correggere manualmente a 4. Nessun run avviato.')
    # Gurobi MIP nodes are spilled locally rather than to the limited AFS quota.
    node_dir = os.environ.get('GRB_NODEFILE_DIR', f'/tmp/{os.environ.get("USER", "solna")}_gurobi_nodes')
    if 'NodefileDir=' not in preamble:
        preamble = re.sub(r'(NodefileStart\s*=\s*[0-9.]+\s*,)',
                          r'\1\n            NodefileDir=' + repr(node_dir) + ',', preamble, count=1)
    if 'NodefileStart=' not in preamble:
        raise RuntimeError('Non trovato NodefileStart; verificare parametri solver prima di procedere.')
    code = compile(preamble, str(SOURCE), 'exec')
    if dry_run:
        print(f'[OK] Model preamble compiled; original scenario runner excluded at line {first_line}.', flush=True)
        return None, None
    scope = {'__name__': '_solna_model_only_', '__file__': str(SOURCE)}
    exec(code, scope)
    func = scope.get('run_market_optimization')
    vehicles = scope.get('V')
    if not callable(func) or vehicles is None:
        raise RuntimeError('Non trovo run_market_optimization() e/o la lista V nel preambolo. Nessun run avviato.')
    print(f'[OK] Modello originale caricato senza runner, da {SOURCE.name}; Threads=4; V={len(vehicles)}', flush=True)
    return func, vehicles


ALIAS = {
    'scenario': '__scenario__', 'scenarioname': '__scenario__',
    'chargers': 'chargers_number', 'nchargers': 'chargers_number',
    'numberofchargers': 'chargers_number', 'chargercount': 'chargers_number',
    'downtime': 'downtime_duration', 'downtimeh': 'downtime_duration',
    'downtimehours': 'downtime_duration',
    'netannualcost': 'Net_AEC', 'netannualcosteur': 'Net_AEC',
    'netannualizedcost': 'Net_AEC', 'objectivevalue': 'objective',
    'aec': 'Net_AEC',
    'pvselfconsumption': 'PV_Self_Consumption_pct',
    'pvselfconsumptionpercent': 'PV_Self_Consumption_pct',
    'chargersnumber': 'chargers_number',
}


def col_value(col, result, scenario_label):
    key = normalized(col)
    if key in {'scenario', 'scenarioname', 'scenarioid'}:
        return scenario_label, True
    if key in {'step', 'iteration', 'index'}:
        return None, False
    match = {normalized(k): k for k, v in result.items()
             if not isinstance(v, (dict, list, tuple, set)) and k != 'model'}
    if key in ALIAS:
        lookup = ALIAS[key]
        if lookup in result:
            return result[lookup], True
    if key in match:
        return result[match[key]], True
    if key == 'chargers' or ('charger' in key and ('number' in key or 'count' in key)):
        return result['chargers_number'], True
    if 'downtime' in key:
        return result['downtime_duration'], True
    if key.startswith('netaec'):
        return result.get('Net_AEC'), True
    return None, False


def chargers_from_row(row):
    for key in row:
        norm = normalized(key)
        if norm in ('chargers', 'chargersnumber', 'numberofchargers', 'nchargers', 'chargercount'):
            return int(float(row[key]))
    raise RuntimeError(f'Non trovo colonna chargers; intestazioni: {list(row)}')


def status_ok(row):
    statuses = [str(v).strip().lower() for k, v in row.items() if normalized(k) == 'status']
    return not statuses or statuses[0] in ('optimal', 'optimal solution found')


def extract_objective(row):
    for key, value in row.items():
        if normalized(key) in ('netaec', 'objective', 'objectivevalue', 'netannualcost',
                               'netannualcosteur', 'netannualizedcost', 'aec'):
            try:
                return float(value)
            except (ValueError, TypeError):
                return None
    return None


def check_schema(fields, rows):
    if not fields:
        raise RuntimeError('CSV senza intestazioni: fermo senza modificare file.')
    if not rows:
        print('[WARN] CSV nuovo/solo intestazione: schema copiato dallo Scenario 2.', flush=True)
        return
    # Detect fields that are different between two old charger cases but cannot be regenerated.
    known_result_fields = '''status objective chargers_number downtime_duration PV_capacity_kWp
    Charger_Equipment_CAPEX Charger_Infrastructure_CAPEX Total_CAPEX_chargers Total_CAPEX_PV Total_CAPEX
    Annualized_CAPEX_chargers Annualized_CAPEX_PV Annualized_total_CAPEX Grid_Spot_Costs
    Grid_Purchase_Addons Charging_Costs Op_and_maintance_costs PV_annual_OPEX
    Total_Maintenance_Costs Total_OPEX PV_Revenues V2G_Revenues Annual_Revenues
    Gross_Annual_Costs Net_AEC Annual_PV_Production_kWh PV_Self_Consumed_kWh
    PV_Exported_kWh PV_Self_Consumption_pct Grid_Imported_kWh V2G_Exported_kWh
    EV_Charging_Energy_kWh Peak_Grid_Power_kW Peak_Charger_Power_kW
    Occupied_Charger_Hours Downtime_Charger_Hours Total_Releases'''.split()
    by_n = {chargers_from_row(r): r for r in rows}
    ns = sorted(by_n, reverse=True)
    if len(ns) > 1:
        a, b = by_n[ns[0]], by_n[ns[1]]
        fake = {key: 0 for key in known_result_fields}
        fake['status'] = 'Optimal'
        problematic = [c for c in fields if a[c] != b[c] and not col_value(c, fake, 'Scenario 2 - 1h downtime')[1]
                       and normalized(c) not in ('step', 'iteration', 'index')]
        if problematic:
            raise RuntimeError('Schema con colonne variabili non ricostruibili automaticamente: '
                               + ', '.join(problematic) + '. Nessun run avviato.')


def row_from_result(fields, template, result, label):
    row = dict(template)
    unknown = []
    for col in fields:
        value, good = col_value(col, result, label)
        if good:
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(f'Valore non finito: {col}')
            row[col] = '' if value is None else str(value)
        elif normalized(col) in ('step', 'iteration', 'index'):
            row[col] = ''
        else:
            unknown.append(col)
    if unknown:
        print(f'[NOTE] Colonne costanti non riconosciute (copiate dal vecchio CSV): {unknown}', flush=True)
    return row


def sorted_rows(rows):
    by = {}
    for r in rows:
        n = chargers_from_row(r)
        if END <= n <= START:
            if n in by:
                raise RuntimeError(f'Duplicato per {n} chargers: risolvere manualmente prima del run.')
            by[n] = r
    return [by[n] for n in sorted(by, reverse=True)]


def save_hourly_candidate(result, label, n):
    """Write an independent, auditable hourly snapshot for a potentially better solution.

    The legacy best hourly is not overwritten unless its schema can be matched exactly.
    """
    def vv(x):
        try:
            import pulp as pl
            return pl.value(x)
        except Exception:
            return float(x)
    ts = list(result['T'])
    vs = list(result['V'])
    arr = []
    for t in ts:
        arr.append({
            'Step': t,
            'PV_generation_kW': result['PV_generation_kW'][t],
            'Solar_to_grid_kW': vv(result['Solar_to_grid'][t]),
            'Solar_to_charging_kW': vv(result['Solar_to_charging'][t]),
            'Grid_to_charging_kW': vv(result['Grid_to_charging'][t]),
            'Total_charger_power_kW': sum(vv(result['Charger_Power'][v][t]) for v in vs),
            'V2G_Exported_kWh': sum(vv(result['vehicle_to_grid'][v][t]) for v in vs),
            'Connected_vehicles': sum(vv(result['Connected'][v][t]) for v in vs),
        })
    out = OUTPUT / 'solna_candidate_best_hourly_30_11.csv'
    atomic_csv(out, list(arr[0]), arr)
    print(f'[BEST CANDIDATE] {label}, n={n}, Net_AEC={result["Net_AEC"]}; hourly snapshot: {out}', flush=True)
    # Match exactly: do not destroy extra time, vehicle, or KPI fields in original hourly.
    old_fields, old_rows = load_csv(HOURLY)
    if old_fields is not None and set(old_fields) == set(arr[0]) and len(old_rows) == len(arr):
        atomic_csv(HOURLY, old_fields, [{k:r[k] for k in old_fields} for r in arr])
        print('[UPDATED] Best hourly compatibile: sostituito (backup effettuato nel preflight).', flush=True)
    else:
        print('[PRESERVED] Original hourly non sovrascritto: schema diverso. Confronto economico eseguito; '
              'snapshot candidato pronto da verificare.', flush=True)


def run(check_only=False):
    OUTPUT.mkdir(parents=True, exist_ok=True)
    backup = os.environ.get('SOLNA_BACKUP_DIR')
    if not backup:
        raise RuntimeError('Backup obbligatorio: definire SOLNA_BACKUP_DIR alla cartella già creata.')
    backup = Path(backup)
    for required in (S2, HOURLY, SOURCE):
        if not (backup / required.name).is_file():
            raise RuntimeError(f'Backup mancante: {backup / required.name}; nessun file modificato.')
    fields2, rows2 = load_csv(S2)
    fields3, rows3 = load_csv(S3)
    if not fields2 or not rows2:
        raise RuntimeError(f'CSV Scenario 2 assente o privo di risultati: {S2}')
    if fields3 is not None and fields3 != fields2:
        raise RuntimeError('Intestazioni S3 e S2 diverse: fermo per evitare sovrascritture.')
    check_schema(fields2, rows2)
    if rows3:
        check_schema(fields2, rows3)
    # Check no duplicates, existing valid checkpoints, and S2 is really populated through 11.
    current2 = sorted_rows(rows2)
    existing2 = {chargers_from_row(r):r for r in current2 if status_ok(r)}
    missing_old = sorted(set(range(11, 21)) - set(existing2))
    if missing_old:
        print(f'[WARN] I checkpoint S2 mancano o non sono ottimali per n={missing_old}; saranno ricalcolati.', flush=True)
    current3 = sorted_rows(rows3)
    best = float('inf')
    fields1, rows1 = load_csv(S1)
    for rr in rows1 + rows2 + rows3:
        if status_ok(rr):
            obj = extract_objective(rr)
            if obj is not None:
                best = min(best, obj)
    print('[BEST] minimo Net_AEC dei CSV esistenti:', best, flush=True)
    core, fleet = load_model_without_old_sweep(dry_run=check_only)
    plan2 = [n for n in range(START, END - 1, -1) if n not in existing2]
    existing3 = {chargers_from_row(r) for r in current3 if status_ok(r)}
    plan3 = [n for n in range(START, END - 1, -1) if n not in existing3]
    print(f'[PLAN] S2 da risolvere: {plan2}; S3 da risolvere: {plan3}', flush=True)
    if check_only:
        print('[CHECK OK] Nessun codice del modello eseguito, nessun CSV modificato.', flush=True)
        return
    for scenario_no, downtime, label, path, starting_rows in [
        (2, 1, 'Scenario 2 - 1h downtime', S2, current2),
        (3, 2, 'Scenario 3 - 2h downtime', S3, current3),
    ]:
        all_rows = {chargers_from_row(r):r for r in starting_rows}
        template = next(iter(all_rows.values()), rows2[0])
        for n in range(START, END - 1, -1):
            if n in all_rows and status_ok(all_rows[n]):
                print(f'[SKIP] S{scenario_no}, {n} chargers: checkpoint già presente.', flush=True)
                continue
            print(f'--- Scenario {scenario_no} - {downtime}h downtime | chargers = {n} ---', flush=True)
            result = core(n, fleet, downtime)
            if result.get('status') != 'Optimal' or result.get('Net_AEC') is None:
                # Keep an honest status record for non-optimal runs, but do not treat as completed.
                print(f'[NON-OPTIMAL] S{scenario_no}, n={n}: {result.get("status")}. Fermato il run; altri casi non eseguiti.', flush=True)
                raise RuntimeError('Solver did not return a valid optimal solution; inspect latest log.')
            row = row_from_result(fields2, template, result, label)
            all_rows[n] = row
            ordered = [all_rows[k] for k in sorted(all_rows, reverse=True) if END <= k <= START]
            atomic_csv(path, fields2, ordered)
            print(f'[CHECKPOINT] S{scenario_no}, chargers={n}; {len(ordered)} rows written to {path.name}', flush=True)
            obj = float(result['Net_AEC'])
            if obj < best - 1e-7:
                best = obj
                save_hourly_candidate(result, label, n)
            # Release large model before next case.
            result.clear()
        if set(range(END, START + 1)) - set(all_rows):
            raise RuntimeError(f'Scenario {scenario_no}: casi mancanti dopo il run.')
        print(f'[DONE] Scenario {scenario_no}, 30..11 inclusi: {path.name}', flush=True)


if __name__ == '__main__':
    try:
        run(check_only=('--check' in sys.argv))
    except Exception as exc:
        print(f'[STOP - CHECKPOINTS PRESERVED] {exc}', file=sys.stderr, flush=True)
        traceback.print_exc()
        sys.exit(1)
