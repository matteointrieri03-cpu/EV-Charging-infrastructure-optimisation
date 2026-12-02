#!/usr/bin/env python3
"""Extract Solna per-configuration GUROBI solve times from existing logs.

Run from the project root or 02_Notebooks:
    python 02_Notebooks/extract_solna_computational_times.py
    python extract_solna_computational_times.py

Reads already saved scenario KPI CSVs and logs/*.log. Never runs the model.
Exports CSV, LaTeX and prints a readable summary. A solver time is reported
only when the log contains both a Gurobi footer and a successful checkpoint.
"""

import csv
import math
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent if (HERE.parent / '03_outputs').is_dir() else HERE
OUTPUTS = ROOT / '03_outputs'
LOG_DIR = ROOT / '02_Notebooks' / 'logs'

SCENARIOS = {
    1: 'solna_scenario_1___no_downtime_sensitivity.csv',
    2: 'solna_scenario_2___1h_downtime_sensitivity.csv',
    3: 'solna_scenario_3___2h_downtime_sensitivity.csv',
}

# IMPORTANT: capture the integer immediately after 'chargers ='; the final
# token in the header is '---', NOT the charger count.
START_RE = re.compile(r'---\s*Scenario\s+([123])\b[^\n]*?\bchargers\s*=\s*(\d+)', re.I)
# Standard Gurobi final solver line, e.g.: Explored 123 nodes (...) in 73.12 seconds
GUROBI_RE = re.compile(r'\bExplored\b.*?\bin\s+([\d.]+)\s+seconds\b', re.I)
GUROBI_LP_RE = re.compile(r'\bSolved in\s+([\d.]+)\s+seconds\b', re.I)
CHECKPOINT_RE = re.compile(r'\[CHECKPOINT\]\s*Scenario\s+([123])\s*,\s*(\d+)\s+chargers', re.I)
ORIGINAL_CHECKPOINT_RE = re.compile(r'\bCheckpoint saved:\s*(\d+)\s+chargers\b', re.I)


def finished_csv_rows():
    completed = set()
    statuses = {}
    for scenario, filename in SCENARIOS.items():
        path = OUTPUTS / filename
        if not path.exists():
            print(f'[WARN] CSV assente: {path.name}')
            continue
        with path.open(newline='', encoding='utf-8-sig') as file:
            for row in csv.DictReader(file):
                n = int(float(row['Number_of_Chargers']))
                status = row.get('Status', '').strip()
                statuses[(scenario, n)] = status
                if status.lower() == 'optimal':
                    completed.add((scenario, n))
    return completed, statuses


def times_in_one_log(path):
    pending = None
    captured = []
    with path.open('r', encoding='utf-8', errors='replace') as stream:
        for lineno, line in enumerate(stream, 1):
            header = START_RE.search(line)
            if header:
                pending = {'scenario': int(header.group(1)),
                           'chargers': int(header.group(2)),
                           'seconds': None, 'line': lineno}
                continue
            if pending is None:
                continue
            solve = GUROBI_RE.search(line) or GUROBI_LP_RE.search(line)
            if solve:
                try:
                    pending['seconds'] = float(solve.group(1))
                except ValueError:
                    pass
            checkpoint = CHECKPOINT_RE.search(line)
            original = ORIGINAL_CHECKPOINT_RE.search(line)
            if checkpoint:
                scenario, chargers = int(checkpoint.group(1)), int(checkpoint.group(2))
            elif original:
                scenario, chargers = pending['scenario'], int(original.group(1))
            else:
                continue
            if (scenario, chargers) != (pending['scenario'], pending['chargers']):
                print(f'[WARN] Checkpoint mismatch in {path.name}:{lineno}; ignored')
            elif pending['seconds'] is not None and math.isfinite(pending['seconds']):
                captured.append({**pending, 'log_file': path.name, 'log_line': lineno})
            else:
                print(f'[WARN] Checkpoint with no Gurobi time: {path.name}:{lineno} '
                      f'(S{scenario}, {chargers} chargers)')
            pending = None
    return captured


def latex_table(complete, records):
    lines = [
        r'\begin{table}[htbp]',
        r'\centering',
        r'\footnotesize',
        r'\renewcommand{\arraystretch}{1.13}',
        r'\caption{Tempi di risoluzione di Gurobi per configurazione e scenario (s).}',
        r'\label{tab:solna_solver_times}',
        r'\begin{tabular}{r r r r}',
        r'\toprule',
        r'Chargers $N$ & Scenario 1 (0 h) & Scenario 2 (1 h) & Scenario 3 (2 h) \\',
        r'\midrule',
    ]
    for n in range(30, 5, -1):
        cells = []
        for s in (1, 2, 3):
            key = (s, n)
            if key not in complete:
                cells.append('--')
            elif key not in records:
                cells.append('n.d.')
            else:
                cells.append(f'{records[key]["seconds"]:.2f}')
        lines.append(f'{n} & {cells[0]} & {cells[1]} & {cells[2]} ' + r'\\')
    lines += [
        r'\bottomrule',
        r'\end{tabular}',
        r'\vspace{2pt}',
        r'\par\raggedright\scriptsize',
        r'\emph{Note:} sono riportati i tempi di risoluzione comunicati da Gurobi,',
        r'non il tempo totale di preparazione del modello ed esportazione dei file.',
        r'-- = configurazione senza checkpoint Optimal; n.d. = checkpoint presente, tempo non recuperabile dai log.',
        r'\end{table}',
    ]
    return '\n'.join(lines) + '\n'


def main():
    if not LOG_DIR.is_dir():
        raise SystemExit(f'Cartella logs non trovata: {LOG_DIR}')
    OUTPUTS.mkdir(parents=True, exist_ok=True)
    complete, statuses = finished_csv_rows()
    records = {}
    collisions = 0
    paths = sorted(
        (p for p in LOG_DIR.glob('*.log')
         if p.is_file() and not p.is_symlink() and 'auth' not in p.name.lower()),
        key=lambda p: (p.stat().st_mtime, p.name)
    )
    for path in paths:
        for row in times_in_one_log(path):
            key = (row['scenario'], row['chargers'])
            if key not in complete:
                continue  # interrupted / non-Optimal case: not a completed result
            if key in records:
                collisions += 1
            records[key] = row  # prefer most recently modified log

    wide_csv = OUTPUTS / 'solna_computational_times.csv'
    with wide_csv.open('w', encoding='utf-8', newline='') as file:
        writer = csv.writer(file)
        writer.writerow(['Number_of_Chargers', 'Scenario_1_seconds',
                         'Scenario_2_seconds', 'Scenario_3_seconds'])
        for n in range(30, 5, -1):
            writer.writerow([n] + [
                f'{records[(s,n)]["seconds"]:.2f}' if (s,n) in records else ''
                for s in (1,2,3)
            ])

    detail_csv = OUTPUTS / 'solna_computational_times_detailed.csv'
    with detail_csv.open('w', encoding='utf-8', newline='') as file:
        writer = csv.writer(file)
        writer.writerow(['Scenario', 'Number_of_Chargers', 'CSV_Status',
                         'Gurobi_seconds', 'Gurobi_minutes', 'Gurobi_hours',
                         'Source_Log', 'Source_Line'])
        for s,n in sorted(complete):
            rec = records.get((s,n))
            secs = rec['seconds'] if rec else None
            writer.writerow([s, n, statuses[(s,n)],
                             f'{secs:.2f}' if secs is not None else '',
                             f'{secs/60:.3f}' if secs is not None else '',
                             f'{secs/3600:.4f}' if secs is not None else '',
                             rec['log_file'] if rec else '',
                             rec['log_line'] if rec else ''])

    tex = OUTPUTS / 'solna_computational_times_appendix.tex'
    tex.write_text(latex_table(complete, records), encoding='utf-8')

    print(f'Log analizzati: {len(paths)}; duplicati di casi nei log: {collisions}')
    for s in (1,2,3):
        done = sorted((n for sc,n in complete if sc==s), reverse=True)
        timed = [(n, records[(s,n)]['seconds']) for n in done if (s,n) in records]
        print(f'\nScenario {s}: {len(done)} checkpoint Optimal; {len(timed)} tempi estratti')
        if done:
            print(f'Intervallo dei checkpoint: {done[0]} .. {done[-1]} chargers')
        for n, secs in timed:
            print(f'  {n:>2} chargers: {secs:>10.2f} s  ({secs/60:>8.2f} min; {secs/3600:>6.2f} h)')
        missing = [n for n in done if (s,n) not in records]
        if missing:
            print('  [WARN] Tempi mancanti dai log per:', missing)
    print('\nFile creati:')
    for p in (wide_csv, detail_csv, tex):
        print(' ', p)


if __name__ == '__main__':
    main()
