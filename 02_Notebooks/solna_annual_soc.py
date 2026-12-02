#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Exported from 2.2_Techno_Economic_Optimization.ipynb

# %% Notebook cell 2
import pandas as pd
import pulp as pl
import numpy as np
import xlsxwriter as xl
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import requests
import json
import math
from pathlib import Path
import gc
import shutil
import tempfile
import time
import gurobipy as gp
from IPython.display import display

# %% Notebook cell 4
# parameters

# Chargers and vehicles
Slow_charger_rated_power = 11      # kW
Max_discharging_power = 11         # kW
Charging_efficiency = 0.96          
Discharging_efficiency = 0.96
Min_charger_power_constraint = 1.4   # kW, to change
time_step_duration = 1               # hours per time step

# Batteries
Min_SoC_constraint = 0.2
Max_SoC_constraint = 0.8

# Grid connection
Max_total_power = 43             # kW, to update, 63 A three-phase connection approximately 35 kVA at 400 V
Max_export_power = 43            # kW, assumption same as import

# run all scenarios from 30 chargers
max_charger_bays_in_parking_lot = 30  # number of physical bays that could have chargers
min_number_of_chargers = 1

# Economic parameters

# verify that the charger is ok for V2G otherwise change parameters ok capex, the rest should be the same because they are general value for chargers and npt related to the specific charger used

discount_rate = 0.065                   # annual discount rate, same as PV
lifetime = 15                           # years
capex_per_charger = 3750                # EUR per charger
op_and_maint_per_charger = 0.02 * capex_per_charger # EUR / charger / year
infrastructure_costs_per_charger = 900  # EUR per charger, installation + wiring

# Solver settings 

# two-hour limit per configuration; record the actual gap of a feasible incumbent.
solver_time_limit_seconds = 2 * 60 * 60  # 2 hours
solver_relative_gap = 0.01             # 1% solver termination target
solver_max_accepted_gap = 0.05         # at most 5% gap for a time-limited incumbent used in comparisons
solver_messages = True

# %% Notebook cell 6
# Time series
df_time = pd.DataFrame({
    'DateTime': pd.date_range(
        start='2023-01-01', end='2024-01-01', freq='h',
        inclusive='left', tz='Europe/Stockholm'
    )
})

df_time['Step'] = range(len(df_time))
df_time['Season'] = df_time['DateTime'].dt.month.map(
    lambda m: 'Summer' if 4 <= m <= 9 else 'Winter'
)

# Swedish clock hour
df_time['Hour'] = df_time['DateTime'].dt.hour

# Day of the week:
# Monday = 0, Tuesday = 1, ..., Sunday = 6

# this for understanding workdays and weekends

df_time['Weekday'] = df_time['DateTime'].dt.dayofweek

weekday_dict = df_time.set_index('Step')['Weekday'].to_dict()

# Electricity spot prices, SE3, converted from EUR/MWh to EUR/kWh

spot_cache = Path('../01_Inputs/el_spot_price_SE3_2023_UTC.csv')

if spot_cache.exists():
    print('Loading electricity spot prices from local file...')
    df_spot = pd.read_csv(spot_cache)
else:
    print('Fetching electricity spot prices...')
    url_spot = 'https://api.energidataservice.dk/dataset/Elspotprices'
    params_spot = {
        'start': '2023-01-01T00:00',
        'end': '2024-01-01T00:00',
        'limit': 0,
        'filter': json.dumps({'PriceArea': ['SE3']}),
        'sort': 'HourUTC asc',
    }
    for attempt in range(5):
        try:
            res_spot = requests.get(url_spot, params=params_spot, timeout=60)
            res_spot.raise_for_status()
            break
        except requests.RequestException:
            if attempt == 4:
                raise
            print(f'  Fetch failed; retrying ({attempt + 1}/5)...')
            import time
            time.sleep(5)

    df_spot = pd.DataFrame(res_spot.json()['records'])
    if df_spot.empty:
        raise ValueError('No SE3 spot-price records returned.')
    df_spot = df_spot[['HourUTC', 'SpotPriceEUR']].copy()
    df_spot['el_spot_price'] = pd.to_numeric(df_spot['SpotPriceEUR']) / 1000
    df_spot = df_spot[['HourUTC', 'el_spot_price']]
    spot_cache.parent.mkdir(parents=True, exist_ok=True)
    df_spot.to_csv(spot_cache, index=False)

# Match UTC instants (NOT naive local timestamps) to avoid DST duplicates
df_spot['HourUTC'] = pd.to_datetime(df_spot['HourUTC'], utc=True)
df_spot['el_spot_price'] = pd.to_numeric(df_spot['el_spot_price'])
if df_spot['HourUTC'].duplicated().any():
    raise ValueError('Duplicate UTC hours in spot-price data.')

spot_series = df_spot.set_index('HourUTC')['el_spot_price']
df_time['el_spot_price'] = df_time['DateTime'].dt.tz_convert('UTC').map(spot_series)

# Dictionaries for use in the optimisation code

spot_price_dict = df_time.set_index('Step')['el_spot_price'].to_dict()   # EUR/kWh
season_dict = df_time.set_index('Step')['Season'].to_dict()
hour_dict = df_time.set_index('Step')['Hour'].to_dict()
T = df_time['Step'].tolist()

supplier_markup = 0.0061      # Vattenfall historical reference
electricity_tax = 0.03416     # Official 2023 tax converted to EUR

purchase_price = {
    t: (
        spot_price_dict[t]
        + supplier_markup
        + electricity_tax
    )
    for t in T
}

print('Number of hours:', len(T))
print(df_time[['DateTime', 'Season', 'Hour', 'el_spot_price']].head())

# PV production from PVGIS

# PV production for 1 kW

pv_file = Path("../01_Inputs/Timeseries_59.360_18.001_SA3_1kWp_crystSi_14_i47deg_2022_2023.csv")

# Read PVGIS data
df_pv = pd.read_csv(
    pv_file,
    skiprows=10,
    usecols=["time", "P"],
    dtype={"time": str}
)

# Convert timestamps to UTC
df_pv["DateTime_UTC"] = pd.to_datetime(
    df_pv["time"],
    format="%Y%m%d:%H%M",
    errors="coerce",
    utc=True
)

# Remove footer rows

df_pv = df_pv.dropna(subset=["DateTime_UTC"]).copy()

# PV capacity installed

PV_capacity_per_parking = 1.7 # kW / parking space

df_pv["PV_Capacity_1kW"] = pd.to_numeric(df_pv["P"]) / 1000 

# Align PVGIS timestamps to hourly intervals
df_pv["DateTime_UTC"] = df_pv["DateTime_UTC"].dt.floor("h")

# Match production with df_time

df_time["DateTime_UTC"] = df_time["DateTime"].dt.tz_convert("UTC")

pv_series = df_pv.set_index("DateTime_UTC")["PV_Capacity_1kW"]

df_time["PV_Capacity_1kW"] = df_time["DateTime_UTC"].map(pv_series)

# Dictionary for optimization
pv_production_dict = (
    df_time.set_index("Step")["PV_Capacity_1kW"].to_dict()
)

# PV costs

SEK_per_EUR = 11.4765

PV_CAPEX_per_kWp = 13.04 * 1000 / SEK_per_EUR

PV_OPEX_per_kWp_year = 75 / SEK_per_EUR

PV_lifetime = 25  # years
PV_discount_rate = 0.065  # Assumed discount rate



# %% Notebook cell 8

vehicle_file = Path('../02_Notebooks/ev_fleet_schedule.csv')  # change file with output from EV_Fleet_Schedule with correct path

df_vehicles = pd.read_csv(vehicle_file)

# UPDATED: Monday arrival SoC is a seasonal, vehicle-specific fraction in the fleet CSV.
for column in ("SummerInitial_SoC_monday", "WinterInitial_SoC_monday"):
    if column not in df_vehicles.columns:
        raise ValueError(f"Missing column in ev_fleet_schedule.csv: {column}")
    df_vehicles[column] = pd.to_numeric(df_vehicles[column], errors="raise")
    if (df_vehicles[column].isna().any()
            or not df_vehicles[column].between(Min_SoC_constraint, Max_SoC_constraint).all()):
        raise ValueError(
            f"{column} must contain SoC fractions between "
            f"{Min_SoC_constraint} and {Max_SoC_constraint}, not percentages."
        )

print(f"Vehicles loaded: {len(df_vehicles)}")
print(df_vehicles["VehicleType"].value_counts())
display(df_vehicles.head())

# Set of vehicles 

V = list(df_vehicles['ID'].unique())

# Vehicle characteristics as dictionaries

vehicle_type_dict = df_vehicles.set_index('ID')['VehicleType'].to_dict()
battery_capacity_dict = (df_vehicles.set_index('ID')['BatteryCapacity_kWh']).to_dict()  # kWh
summer_consumption_dict = (df_vehicles.set_index('ID')['SummerConsumption_kWh']).to_dict()  # kWh/day
winter_consumption_dict = (df_vehicles.set_index('ID')['WinterConsumption_kWh']).to_dict()  # kWh/day
# vehicle-specific Monday initial SoC, as fractions of nominal capacity.
initial_soc_monday_dict = df_vehicles.set_index('ID')['start_soc_monday'].to_dict()
arrival_time_dict = df_vehicles.set_index('ID')['arrival_time'].astype(int).to_dict()
leaving_time_dict = df_vehicles.set_index('ID')['leaving_time'].astype(int).to_dict()

# Simplifying assumption: each vehicle parks within the same local day.
for v in V:
    arrival, leaving = arrival_time_dict[v], leaving_time_dict[v]

print(f'Number of EVs: {len(V)}')
print(f'Max charging bays assumed for this Solna scenario: {max_charger_bays_in_parking_lot}')
display(df_vehicles.head())

# %% Notebook cell 10
def run_market_optimization(number_of_chargers, V, downtime_duration, selected_steps=None):

    model_build_start = time.perf_counter()


    # lists for the sets, added selected_steps to try function with limited time window

    T = (
        df_time["Step"].tolist()
        if selected_steps is None
        else list(selected_steps)
    )

    PV_capacity = PV_capacity_per_parking * len(V) # 1.7 kW per parking space, corresponding to one vehicle
    
    # scale 1kW PV generation to number of canopies 
    PV_generation = {
        t: pv_production_dict[t] * PV_capacity
        for t in T
    }

    # Hours when each vehicle can be at the workplace
    active_steps = {
        v: {
            t for t in T
            if weekday_dict[t] < 5
            and arrival_time_dict[v] <= hour_dict[t] < leaving_time_dict[v]
        }
        for v in V
    }

    # SoC is modelled only between Monday arrival and Friday departure.
    # No battery state is carried through the weekend; Monday arrival is reset from the CSV.
    soc_steps = {
        v: {
            t for t in T
            if (
                (weekday_dict[t] == 0 and hour_dict[t] >= arrival_time_dict[v])
                or weekday_dict[t] in (1, 2, 3)
                or (weekday_dict[t] == 4 and hour_dict[t] < leaving_time_dict[v])
            )
        }
        for v in V
    }

    # A disconnection can occur at t if the vehicle
    # could have been connected during the previous hour.
    # This includes the first hour after departure.
    release_steps = {
        v: {
            T[i]
            for i in range(1, len(T))
            if T[i - 1] in active_steps[v]
        }
        for v in V
    }

    # Sparse vehicle variables:
    # use 0 outside the relevant time intervals
    def sparse_vehicle_vars(name, valid_steps, binary=False, upper=None):
        return {
            v: {
                t: (
                    pl.LpVariable(
                        f"{name}_{v}_{t}",
                        lowBound=None if binary else 0,
                        upBound=upper,
                        cat="Binary" if binary else "Continuous"
                    )
                    if t in valid_steps[v] else 0
                )
                for t in T
            }
            for v in V
        }


    downtime_steps = math.ceil(downtime_duration / time_step_duration)

    # Economic inputs

    economic_inputs = {
        'discount_rate': discount_rate,
        'lifetime': lifetime,
        'capex_per_charger': capex_per_charger,
        'op_and_maint_per_charger': op_and_maint_per_charger,
        'infrastructure_costs_per_charger': infrastructure_costs_per_charger,
    }

    # --------------------------------
    # variables
    # --------------------------------

    # SoC in kWh, for each vehicle at each time step

    SoC = {
        v: {
            t: (
                pl.LpVariable(
                    f'SoC_{v}_{t}',
                    lowBound=battery_capacity_dict[v] * Min_SoC_constraint,
                    upBound=battery_capacity_dict[v] * Max_SoC_constraint,
                    cat='Continuous'
                )
                if t in soc_steps[v] else 0
            )
            for t in T
        }
        for v in V
    }

    # Charging_State = 1 when vehicle actively draws charging power.
    Charging_State = sparse_vehicle_vars( "Charging_State", active_steps, binary=True)

    # Connected = 1 when a vehicle is connected to a charger
    Connected = sparse_vehicle_vars( "Connected", active_steps, binary=True)

    # Average power purchased from the grid over the hour (kW)
    Charger_Power = sparse_vehicle_vars(
        "Charger_Power",
        active_steps,
        upper=Slow_charger_rated_power
    )

    # Actual energy charged (kWh).
    Charging_Energy = sparse_vehicle_vars( "Slow_Charging_Energy", active_steps)

    # Release = 1 when an EV physically disconnects at the beginning of hour t
    Release = sparse_vehicle_vars( "Release", release_steps, binary=True)

    # For the annual peak-demand fee; kW of total hourly-average charging
    Peak_Grid_Power = pl.LpVariable('Peak_Grid_Power', lowBound=0, cat='Continuous')

    # Solar to grid

    Solar_to_grid = pl.LpVariable.dicts('Solar to Grid', T, lowBound=0, cat='Continuous')

    # Solar to charging

    Solar_to_charging = pl.LpVariable.dicts('Solar to charging', T, lowBound=0, cat='Continuous')

    # Solar curtailed

    Solar_Curtailed = pl.LpVariable.dicts("Solar_Curtailed", T, lowBound=0)

    # Grid to charging

    Grid_to_charging = pl.LpVariable.dicts('Grid to charging', T, lowBound=0, cat='Continuous')

    # EV batteries to grid

    vehicle_to_grid = sparse_vehicle_vars( "Vehicles_to_Grid", active_steps)

    # model definition: minimisation
    model = pl.LpProblem('Cost_Optimization', pl.LpMinimize)

    # --------------------------------
    # charging, connection and SoC constraints
    # --------------------------------

    for v in V:

        vehicle_battery_capacity = battery_capacity_dict[v]
        arrival = arrival_time_dict[v]
        leaving = leaving_time_dict[v]

        for i, t in enumerate(T):

            hour_of_day = hour_dict[t]  # local time
            weekday = weekday_dict[t]

            # EV can charge at the office only after arriving and before leaving
            # and they can only connect Monday-Friday during their working hours

            
            # Charging constraints only during parking hours
            if t in active_steps[v]:

                model += Charging_State[v][t] <= Connected[v][t]

                model += (
                    Charger_Power[v][t]
                    <= Charging_State[v][t] * Slow_charger_rated_power
                )

                model += (
                    Charging_Energy[v][t]
                    == Charger_Power[v][t]
                    * Charging_efficiency
                    * time_step_duration
                )

            # Disconnection constraints
            if t in release_steps[v]:

                previous_t = T[i - 1]

                model += (
                    Release[v][t]
                    >= Connected[v][previous_t] - Connected[v][t]
                )

                model += Release[v][t] <= Connected[v][previous_t]

                model += Release[v][t] <= 1 - Connected[v][t]

            # Seasonal overnight consumption, kWh/day.

            if season_dict[t] == 'Winter':
                battery_night_consumption = winter_consumption_dict[v]
            else:
                battery_night_consumption = summer_consumption_dict[v]

            # we calculate the overnight consumption just once in the hour before arrival

            # Tuesday-Friday: deduct the full round-trip
            # consumption before arriving at the office.
            # Monday: use the season-specific arrival SoC from the fleet schedule.
            # Saturday-Sunday: battery SoC is not modelled.

            night_consumption = (
                battery_night_consumption
                if weekday in [1, 2, 3, 4]
                and hour_of_day == (arrival - 1) % 24
                else 0
            )

            # discharging limit constraint for V2G

            
            # V2G is possible only during parking hours
            if t in active_steps[v]:

                # No simultaneous charging and discharging
                model += (
                    vehicle_to_grid[v][t]
                    <= (1 - Charging_State[v][t])
                    * Max_discharging_power
                    * time_step_duration
                )

                # Discharging requires a connected vehicle
                model += (
                    vehicle_to_grid[v][t]
                    <= Connected[v][t]
                    * Max_discharging_power
                    * time_step_duration
                )


            # skip SoC constraints outside Monday arrival - Friday departure.
            if t not in soc_steps[v]:
                continue

            # Battery SoC balance

            if weekday == 0 and hour_of_day == arrival:

                # Monday arrival SoC comes directly from the seasonal fleet CSV.
                # SoC[t] is measured at the END of the hour, including charging/V2G.
                initial_soc_fraction = initial_soc_monday_dict[v]

                model += SoC[v][t] == (
                    vehicle_battery_capacity * initial_soc_fraction
                    + Charging_Energy[v][t]
                    - vehicle_to_grid[v][t] / Discharging_efficiency
                )

            elif i == 0 or T[i - 1] not in soc_steps[v]:

                # Initial state when testing a time window starting mid-week.
                initial_soc_fraction = initial_soc_monday_dict[v]
                
                model += SoC[v][t] == (
                    vehicle_battery_capacity * initial_soc_fraction
                    + Charging_Energy[v][t]
                    - vehicle_to_grid[v][t] / Discharging_efficiency
                )

            else:

                previous_t = T[i - 1]

                model += SoC[v][t] == (
                    SoC[v][previous_t]
                    + Charging_Energy[v][t]
                    - vehicle_to_grid[v][t] / Discharging_efficiency
                    - night_consumption
                )


            # Before leaving it needs to have enough energy to go back home and go back to the office
            # Friday departure SoC must be at the maximum allowed value (80%). This account 
            # for human beahavior that prefers to have it fully charged instead of charging at home

            if weekday < 5 and hour_of_day == leaving - 1:

                if weekday == 4:  # Friday

                    model += SoC[v][t] == (
                        vehicle_battery_capacity * Max_SoC_constraint
                    )

                else:  # Monday-Thursday

                    required_commuting_energy = battery_night_consumption

                    model += SoC[v][t] >= (
                        vehicle_battery_capacity * Min_SoC_constraint
                        + required_commuting_energy
                    )

    # --------------------------------
    # network and aggregate charger-capacity constraints
    # --------------------------------

    Downtime_Count = {}  # number of chargers blocked because still occupied (accounting also for the time to connect another)

    for i, t in enumerate(T):
        total_power = Grid_to_charging[t]
        model += total_power <= Max_total_power
        model += Peak_Grid_Power >= total_power

        # If downtime is 2 h, a release in t blocks capacity in t and t+1.
        # For downtime 0 h, no capacity is reserved after a release

        recent_steps = T[max(0, i - downtime_steps + 1):i + 1] if downtime_steps else []
        Downtime_Count[t] = pl.lpSum(
            Release[v][tau] for v in V for tau in recent_steps
        )

        model += (
            pl.lpSum(Connected[v][t] for v in V) + Downtime_Count[t]
            <= number_of_chargers
        )

    # --------------------------------
    # PV production and Electricity imports / exports
    # --------------------------------

    for t in T:

        # energy balance pv

        model += PV_generation[t] == Solar_to_grid[t] + Solar_to_charging[t] + Solar_Curtailed[t]

        # charging energy balance

        model += pl.lpSum(Charger_Power[v][t] for v in V) == Solar_to_charging[t] + Grid_to_charging[t]
        
        # max export power

        model += Solar_to_grid[t] + pl.lpSum(vehicle_to_grid[v][t] for v in V) / time_step_duration <= Max_export_power
    
    # --------------------------------
    # economic calculations: NET AEC
    # --------------------------------

    # Capital Recovery Factors

    Capital_Recovery_Factor_chargers = (
        discount_rate * (1 + discount_rate)**lifetime
        / ((1 + discount_rate)**lifetime - 1)
    )

    Capital_Recovery_Factor_PV = (
        PV_discount_rate * (1 + PV_discount_rate)**PV_lifetime
        / ((1 + PV_discount_rate)**PV_lifetime - 1)
    )

    # CAPEX - Chargers

    Charger_Equipment_CAPEX = number_of_chargers * capex_per_charger

    Charger_Infrastructure_CAPEX = number_of_chargers * infrastructure_costs_per_charger

    Total_CAPEX_chargers = Charger_Equipment_CAPEX + Charger_Infrastructure_CAPEX
    
    Annualized_CAPEX_chargers = Total_CAPEX_chargers * Capital_Recovery_Factor_chargers

    # CAPEX - PV

    Total_CAPEX_PV = PV_capacity * PV_CAPEX_per_kWp

    Annualized_CAPEX_PV = Total_CAPEX_PV * Capital_Recovery_Factor_PV

    Total_CAPEX = Total_CAPEX_chargers + Total_CAPEX_PV

    Annualized_total_CAPEX = Annualized_CAPEX_chargers + Annualized_CAPEX_PV


    # OPEX - Electricity purchases

    Grid_Spot_Costs = pl.lpSum(
        Grid_to_charging[t]
        * time_step_duration
        * spot_price_dict[t]
        for t in T
    )

    # All additional charges included in purchase_price:
    # supplier markup, electricity tax, etc.

    Grid_Purchase_Addons = pl.lpSum(
        Grid_to_charging[t]
        * time_step_duration
        * (purchase_price[t] - spot_price_dict[t])
        for t in T
    )

    Charging_Costs = Grid_Spot_Costs + Grid_Purchase_Addons

    # OPEX - Maintenance

    Op_and_maintance_costs = number_of_chargers * op_and_maint_per_charger
    
    PV_annual_OPEX = PV_capacity * PV_OPEX_per_kWp_year

    Total_Maintenance_Costs = Op_and_maintance_costs + PV_annual_OPEX

    Total_OPEX = Charging_Costs + Total_Maintenance_Costs

    # REVENUES - PV and V2G

    PV_Revenues = pl.lpSum(
        Solar_to_grid[t]
        * time_step_duration
        * spot_price_dict[t]
        for t in T
    )

    V2G_Revenues = pl.lpSum(
        vehicle_to_grid[v][t] * spot_price_dict[t]
        for v in V
        for t in T
    )


    Annual_Revenues = (
        PV_Revenues
        + V2G_Revenues
    )

    # total annualized costs

    Gross_Annual_Costs = Annualized_total_CAPEX + Total_OPEX

    Net_AEC = Gross_Annual_Costs - Annual_Revenues

    # Objective function

    model += Net_AEC


    # --------------------------------
    # solver
    # --------------------------------

    solver_name = "GUROBI"
    
    # local node files, four solver threads, and a two-hour time limit.
    nodefile_dir = Path(os.environ.get(
        "SOLNA_NODEDIR", str(Path(tempfile.gettempdir()) / "solna_gurobi_nodes")
    ))
    nodefile_dir.mkdir(parents=True, exist_ok=True)

    solver = pl.GUROBI(
            msg=solver_messages,
            timeLimit=solver_time_limit_seconds,
            MIPGap=solver_relative_gap,
            NodefileStart=0.5,
            NodefileDir=str(nodefile_dir),
            Threads=4,
        )

    model.solve(solver)
    gurobi_model = model.solverModel
    gurobi_status = gurobi_model.Status
    solution_count = gurobi_model.SolCount
    solver_runtime_s = gurobi_model.Runtime
    solver_mip_gap = float(gurobi_model.MIPGap) if solution_count > 0 else None
    solver_best_bound = float(gurobi_model.ObjBound) if solution_count > 0 else None

    # time-limited incumbents are retained but are not labelled Optimal.
    if gurobi_status == gp.GRB.OPTIMAL and solution_count > 0:
        status = "Optimal"
    elif gurobi_status == gp.GRB.TIME_LIMIT and solution_count > 0:
        status = (
            "TimeLimitAccepted" if solver_mip_gap <= solver_max_accepted_gap
            else "TimeLimitHighGap"
        )
    elif gurobi_status == gp.GRB.TIME_LIMIT:
        status = "TimeLimitNoSolution"
    else:
        status = pl.LpStatus[model.status]

    feasible_result = solution_count > 0 and status in (
        "Optimal", "TimeLimitAccepted", "TimeLimitHighGap"
    )
    timing_data = {
        "solver_runtime_s": solver_runtime_s,
        "solver_mip_gap": solver_mip_gap,
        "solver_best_bound": solver_best_bound,
        "solver_sol_count": solution_count,
        "gurobi_status": gurobi_status,
        "total_model_run_s": time.perf_counter() - model_build_start,
    }

    if not feasible_result:

        print(f"No feasible solution for {number_of_chargers} chargers: {status}.")

        return {
            "model": model,
            "status": status,
            "objective": None,
            "chargers_number": number_of_chargers,
            "downtime_duration": downtime_duration,
            "PV_capacity_kWp": PV_capacity,
            "Net_AEC": None,
            **timing_data,
        }

    print(
        f'Chargers: {number_of_chargers} | downtime: {downtime_duration} h | '
        f'{solver_name}: {status} | MIP gap: {solver_mip_gap:.2%} | '
        f'solver time: {solver_runtime_s:.1f} s'
    )

    # Compute peak from solved hourly powers

    Actual_Peak_Grid_Power = (
        max(pl.value(Grid_to_charging[t]) for t in T)
        if feasible_result else None
    )

    # --------------------------------
    # return results 
    # --------------------------------

    # Technical KPIs

    def val(expression):
        return pl.value(expression) 

    Annual_PV_Production = sum(
        PV_generation[t] * time_step_duration for t in T
    )

    PV_Self_Consumed = sum(
        val(Solar_to_charging[t]) * time_step_duration for t in T
    )

    PV_Exported = sum(
        val(Solar_to_grid[t]) * time_step_duration for t in T
    )

    Grid_Energy_Imported = sum(
        val(Grid_to_charging[t]) * time_step_duration for t in T
    )

    V2G_Energy_Exported = sum(
        val(vehicle_to_grid[v][t]) for v in V for t in T
    )

    EV_Charging_Energy = sum(
        val(Charging_Energy[v][t]) for v in V for t in T
    )

    Actual_Peak_Grid_Power = max(
        val(Grid_to_charging[t]) for t in T
    )

    Actual_Peak_Charger_Power = max(
        sum(val(Charger_Power[v][t]) for v in V)
        for t in T
    )

    Occupied_Charger_Hours = sum(
        val(Connected[v][t]) * time_step_duration
        for v in V for t in T
    )

    Downtime_Charger_Hours = sum(
        val(Downtime_Count[t]) * time_step_duration
        for t in T
    )

    Total_Releases = sum(
        val(Release[v][t]) for v in V for t in T
    )

    PV_Self_Consumption_Percentage = (
        100 * PV_Self_Consumed / Annual_PV_Production
        if Annual_PV_Production > 0 else None
    )

    return {
        # Scenario information

        "model": model,
        "status": status,
        "objective": val(Net_AEC),
        "chargers_number": number_of_chargers,
        "downtime_duration": downtime_duration,
        "PV_capacity_kWp": PV_capacity,

        # Sets
        "V": V,
        "T": T,

        # Decision variables
        "SoC": SoC,
        "Charging_State": Charging_State,
        "Connected": Connected,
        "Release": Release,
        "Downtime_Count": Downtime_Count,
        "Charger_Power": Charger_Power,
        "Charging_Energy": Charging_Energy,
        "Solar_to_grid": Solar_to_grid,
        "Solar_to_charging": Solar_to_charging,
        "Grid_to_charging": Grid_to_charging,
        "vehicle_to_grid": vehicle_to_grid,

        # Initial CAPEX (EUR)
        "Charger_Equipment_CAPEX": val(Charger_Equipment_CAPEX),
        "Charger_Infrastructure_CAPEX": val(Charger_Infrastructure_CAPEX),
        "Total_CAPEX_chargers": val(Total_CAPEX_chargers),
        "Total_CAPEX_PV": val(Total_CAPEX_PV),
        "Total_CAPEX": val(Total_CAPEX),

        # Annualized CAPEX (EUR/year)
        "Annualized_CAPEX_chargers": val(Annualized_CAPEX_chargers),
        "Annualized_CAPEX_PV": val(Annualized_CAPEX_PV),
        "Annualized_total_CAPEX": val(Annualized_total_CAPEX),

        # Annual OPEX (EUR/year)
        "Grid_Spot_Costs": val(Grid_Spot_Costs),
        "Grid_Purchase_Addons": val(Grid_Purchase_Addons),
        "Charging_Costs": val(Charging_Costs),
        "Op_and_maintance_costs": val(Op_and_maintance_costs),
        "PV_annual_OPEX": val(PV_annual_OPEX),
        "Total_Maintenance_Costs": val(Total_Maintenance_Costs),
        "Total_OPEX": val(Total_OPEX),

        # Revenues (EUR/year)
        "PV_Revenues": val(PV_Revenues),
        "V2G_Revenues": val(V2G_Revenues),
        "Annual_Revenues": val(Annual_Revenues),

        # Economic totals (EUR/year)
        "Gross_Annual_Costs": val(Gross_Annual_Costs),
        "Net_AEC": val(Net_AEC),

        # Technical KPIs
        "Annual_PV_Production_kWh": Annual_PV_Production,
        "PV_Self_Consumed_kWh": PV_Self_Consumed,
        "PV_Exported_kWh": PV_Exported,
        "PV_Self_Consumption_pct": PV_Self_Consumption_Percentage,
        "Grid_Imported_kWh": Grid_Energy_Imported,
        "V2G_Exported_kWh": V2G_Energy_Exported,
        "EV_Charging_Energy_kWh": EV_Charging_Energy,
        "Peak_Grid_Power_kW": Actual_Peak_Grid_Power,
        "Peak_Charger_Power_kW": Actual_Peak_Charger_Power,
        "Occupied_Charger_Hours": Occupied_Charger_Hours,
        "Downtime_Charger_Hours": Downtime_Charger_Hours,
        "Total_Releases": Total_Releases,
        "PV_generation_kW": PV_generation,
        **timing_data,
    }


# %% Notebook cell 12
# Maximum physical chargers 

#max_number_of_chargers = min(max_charger_bays_in_parking_lot, len(V))
#print('Maximum number of candidate chargers:', max_number_of_chargers)

#results_test = run_market_optimization(max_number_of_chargers, V, downtime_duration=0)
#print('Net AEC (EUR/year):', results_test['Net_AEC'])

# %% Notebook cell 13
# function to export the hourly results for the graphs

def export_hourly_results(result, filename):

    # allow a time-limited incumbent only when its MIP gap is acceptable.
    if result["status"] not in ("Optimal", "TimeLimitAccepted"):
        print("No accepted solution to export.")
        return

    rows = []

    V_result = result["V"]

    for t in result["T"]:

        grid_import = pl.value(result["Grid_to_charging"][t])
        pv_export = pl.value(result["Solar_to_grid"][t])
        pv_to_charging = pl.value(result["Solar_to_charging"][t])

        charger_power = sum(
            pl.value(result["Charger_Power"][v][t])
            for v in V_result
        )

        v2g_energy = sum(
            pl.value(result["vehicle_to_grid"][v][t])
            for v in V_result
        )

        connected = sum(
            pl.value(result["Connected"][v][t])
            for v in V_result
        )

        downtime = pl.value(result["Downtime_Count"][t])

        rows.append({
            "Number_of_Chargers": result["chargers_number"],
            "Downtime_h": result["downtime_duration"],
            "Step": t,
            "DateTime": df_time.loc[t, "DateTime"],
            "PV_Generation_kW": result["PV_generation_kW"][t],
            "PV_to_Charging_kW": pv_to_charging,
            "PV_to_Grid_kW": pv_export,
            "Grid_Import_kW": grid_import,
            "EV_Charging_Power_kW": charger_power,
            "V2G_Export_kWh": v2g_energy,
            "Connected_Vehicles": connected,
            "Chargers_in_Downtime": downtime,
            "Electricity_Price_EUR_kWh": purchase_price[t],
            "Grid_Purchase_Cost_EUR": (
                grid_import * time_step_duration * purchase_price[t]
            ),
            "PV_Export_Revenue_EUR": (
                pv_export * time_step_duration * spot_price_dict[t]
            ),
            "V2G_Export_Revenue_EUR": (
                v2g_energy * spot_price_dict[t]
            ),
        })

    df_hourly = pd.DataFrame(rows)

    df_hourly.to_csv(
        output_dir / filename,
        index=False
    )

    print(f"Hourly results exported: {filename}")

    return df_hourly

# %% Notebook cell 15

output_dir = Path("../03_outputs")
output_dir.mkdir(parents=True, exist_ok=True)

# UPDATED: preserve the outputs of the previous SoC formulation before new annual runs.
from datetime import datetime
backup_dir = output_dir / f"backup_before_soc_update_{datetime.now():%Y%m%d_%H%M%S}"
old_outputs = [
    *output_dir.glob("solna_scenario_*_sensitivity.csv"),
    *output_dir.glob("solna_best_*_hourly.csv"),
    output_dir / "solna_best_configuration_hourly.csv",
    output_dir / "results_all_scenarios.csv",
    output_dir / "solna_computational_times.csv",
]
old_outputs = [file for file in old_outputs if file.is_file()]
if old_outputs:
    backup_dir.mkdir(parents=True, exist_ok=True)
    for file in old_outputs:
        shutil.copy2(file, backup_dir / file.name)
    print(f"Previous results backed up to: {backup_dir}")

# UPDATED: single computational log for every scenario, saved at every checkpoint.
computational_results = []
computational_csv_path = output_dir / "solna_computational_times.csv"

def free_optimization_result(result):

    # Release Gurobi's native optimisation model
    gurobi_model = getattr(result["model"], "solverModel", None)

    if gurobi_model is not None:
        gurobi_model.dispose()

    # Release references to the PuLP model and variables
    result.clear()

    gc.collect()

# functiona added to free memory after unsuccessdul runs

max_number_of_chargers = min(
    max_charger_bays_in_parking_lot,
    len(V)
)

print("Maximum chargers:", max_number_of_chargers)

def run_sensitivity_analysis(downtime_duration, scenario_name):

    sensitivity_results = []

    best_net_aec = float("inf")

    # Checkpoint file for this scenario
    safe_name = (
        scenario_name.lower()
        .replace(" ", "_")
        .replace("-", "_")
    )

    csv_path = output_dir / f"solna_{safe_name}_sensitivity.csv"

    charger_counts = range(
        max_number_of_chargers,
        min_number_of_chargers - 1,
        -1
    )

    for step, number_of_chargers in enumerate(charger_counts):

        print(
            f"\n--- {scenario_name} | step {step} "
            f"| chargers = {number_of_chargers} ---"
        )

        result = run_market_optimization(
            number_of_chargers, V, downtime_duration
        )

        # --------------------------------
        # Scenario information
        # --------------------------------

        row = {
            "Scenario": scenario_name,
            "Step": step,
            "Downtime_h": downtime_duration,
            "Number_of_Chargers": number_of_chargers,
            "PV_Capacity_kWp": result["PV_capacity_kWp"],
            "Status": result["status"],
        }

        # --------------------------------
        # Economic and technical outputs
        # --------------------------------

        result_columns = {
            # CAPEX
            "Charger_Equipment_CAPEX_EUR": "Charger_Equipment_CAPEX",
            "Charger_Installation_CAPEX_EUR": "Charger_Infrastructure_CAPEX",
            "Total_Charger_CAPEX_EUR": "Total_CAPEX_chargers",
            "Total_PV_CAPEX_EUR": "Total_CAPEX_PV",
            "Total_CAPEX_EUR": "Total_CAPEX",

            # Annualized CAPEX
            "Annualized_Charger_CAPEX_EUR_year": "Annualized_CAPEX_chargers",
            "Annualized_PV_CAPEX_EUR_year": "Annualized_CAPEX_PV",
            "Annualized_Total_CAPEX_EUR_year": "Annualized_total_CAPEX",

            # OPEX
            "Grid_Spot_Cost_EUR_year": "Grid_Spot_Costs",
            "Grid_Purchase_Addons_EUR_year": "Grid_Purchase_Addons",
            "Electricity_Purchase_Cost_EUR_year": "Charging_Costs",
            "Charger_Maintenance_EUR_year": "Op_and_maintance_costs",
            "PV_Maintenance_EUR_year": "PV_annual_OPEX",
            "Total_OPEX_EUR_year": "Total_OPEX",

            # Revenues
            "PV_Export_Revenue_EUR_year": "PV_Revenues",
            "V2G_Revenue_EUR_year": "V2G_Revenues",
            "Total_Revenue_EUR_year": "Annual_Revenues",

            # Economic total
            "Gross_Annual_Cost_EUR_year": "Gross_Annual_Costs",
            "Net_AEC_EUR_year": "Net_AEC",

            # Energy and power KPIs
            "PV_Production_kWh": "Annual_PV_Production_kWh",
            "PV_Self_Consumed_kWh": "PV_Self_Consumed_kWh",
            "PV_Exported_kWh": "PV_Exported_kWh",
            "PV_Self_Consumption_pct": "PV_Self_Consumption_pct",
            "Grid_Imported_kWh": "Grid_Imported_kWh",
            "V2G_Exported_kWh": "V2G_Exported_kWh",
            "EV_Charging_Energy_kWh": "EV_Charging_Energy_kWh",
            "Peak_Grid_Power_kW": "Peak_Grid_Power_kW",
            "Peak_Charger_Power_kW": "Peak_Charger_Power_kW",
            "Occupied_Charger_Hours": "Occupied_Charger_Hours",
            "Downtime_Charger_Hours": "Downtime_Charger_Hours",
            "Total_Releases": "Total_Releases",
        }

        for column, result_key in result_columns.items():
            row[column] = result.get(result_key)

        sensitivity_results.append(row)

        # Save checkpoint after every completed configuration
        pd.DataFrame(sensitivity_results).to_csv(
            csv_path,
            index=False
        )

        # UPDATED: solver time and real gap go into a separate CSV (original KPI columns unchanged).
        computational_results.append({
            "Scenario": scenario_name,
            "Downtime_h": downtime_duration,
            "Number_of_Chargers": number_of_chargers,
            "Status": result["status"],
            "Solver_Time_s": result.get("solver_runtime_s"),
            "Model_and_Solver_Time_s": result.get("total_model_run_s"),
            "MIP_Gap_pct": (
                100 * result["solver_mip_gap"]
                if result.get("solver_mip_gap") is not None else None
            ),
            "Best_Bound_EUR_year": result.get("solver_best_bound"),
            "Net_AEC_EUR_year": result.get("Net_AEC"),
            "Accepted_for_comparison": result["status"] in (
                "Optimal", "TimeLimitAccepted"
            ),
        })
        # UPDATED: one wide CSV for the appendix: scenario times, gaps and statuses.
        df_comp = pd.DataFrame(computational_results)
        df_comp_wide = df_comp.pivot(
            index="Number_of_Chargers",
            columns="Downtime_h",
            values=["Solver_Time_s", "MIP_Gap_pct", "Status"]
        ).sort_index(ascending=False)
        df_comp_wide.columns = [
            f"Scenario_{int(downtime) + 1}_{int(downtime)}h_{metric}"
            for metric, downtime in df_comp_wide.columns
        ]
        df_comp_wide.to_csv(computational_csv_path)

        print(f"Checkpoint saved: {number_of_chargers} chargers")

        # Save hourly data whenever a new best configuration is found
        
        # UPDATED: only solutions with certified 1% gap or accepted <=5% time-limit gap.
        if result["status"] in ("Optimal", "TimeLimitAccepted"):

            current_aec = result["Net_AEC"]

            if current_aec < best_net_aec:

                best_net_aec = current_aec

                best_hourly_filename = (
                    f"solna_best_{int(downtime_duration)}h_downtime_hourly.csv"
                )

                export_hourly_results(
                    result,
                    best_hourly_filename
                )

                print(
                    f"New best for {downtime_duration}h downtime: "
                    f"{number_of_chargers} chargers, "
                    f"Net AEC = {best_net_aec:.2f} EUR/year"
                )


        # Keep status before deleting the model
        status = result["status"]


        # Free memory before starting the next optimisation
        free_optimization_result(result)
        del result

        # UPDATED: stop this scenario at the first timed-out or infeasible case.
        if status != "Optimal":
            print(f"Stopping {scenario_name} at {number_of_chargers} chargers: {status}.")
            break

    # --------------------------------
    # Export scenario
    # --------------------------------

    df_sensitivity = pd.DataFrame(sensitivity_results)

    print(f"Results exported to: {csv_path}")

    display(df_sensitivity)

    return df_sensitivity


# %% Notebook cell 17
# Input checks before running the optimisation

print("Vehicles:", len(V))
print("Maximum chargers:", max_number_of_chargers)
print("Installed PV capacity:",
      PV_capacity_per_parking * len(V), "kWp")

print("\nMissing hourly data:")
print(
    df_time[
        ["el_spot_price", "PV_Capacity_1kW"]
    ].isna().sum()
)

assert len(V) == 60
assert df_time["el_spot_price"].notna().all()
assert df_time["PV_Capacity_1kW"].notna().all()

print("\nInput checks passed.")

# %% Notebook cell 18

# Representative-week tests: winter and summer

test_periods = {
    "Winter": ("2023-01-16", "2023-01-23"),
    "Summer": ("2023-06-12", "2023-06-19"),
}

# UPDATED: optional tests; skip these two extra solves in the full annual run.
run_representative_week_tests = False

for season_name, (start, end) in (test_periods.items() if run_representative_week_tests else []):

    start_dt = pd.Timestamp(start, tz="Europe/Stockholm")
    end_dt = pd.Timestamp(end, tz="Europe/Stockholm")

    week_steps = df_time.loc[
        (df_time["DateTime"] >= start_dt)
        & (df_time["DateTime"] < end_dt),
        "Step"
    ].tolist()

    assert len(week_steps) == 168

    print(f"\nTesting {season_name}: {len(week_steps)} hours")

    test_result = run_market_optimization(
        number_of_chargers=max_number_of_chargers,
        V=V,
        downtime_duration=1,
        selected_steps=week_steps
    )

    print("Status:", test_result["status"])
    print("Net AEC (partial-period objective):",
          test_result.get("Net_AEC"))

    free_optimization_result(test_result)
    del test_result


# %% Notebook cell 20
# No downtime after disconnecting/reassigning a port

scenario_1_results = run_sensitivity_analysis(
    downtime_duration=0,
    scenario_name='Scenario 1 - no downtime'
)


# %% Notebook cell 22
# One full-hour port-blocking period after every disconnection

scenario_2_results = run_sensitivity_analysis(
    downtime_duration=1,
    scenario_name='Scenario 2 - 1h downtime'
)

# %% Notebook cell 24
# Two full-hour port-blocking periods after every disconnection

scenario_3_results = run_sensitivity_analysis(
    downtime_duration=2,
    scenario_name='Scenario 3 - 2h downtime'
)

# %% Notebook cell 26
df_all_scenarios = pd.concat(
    [
        scenario_1_results,
        scenario_2_results,
        scenario_3_results
    ],
    ignore_index=True
)

df_all_scenarios.to_csv(
    output_dir / "results_all_scenarios.csv",
    index=False
)

# Identify the lowest Net AEC among solved configurations
df_feasible = df_all_scenarios[
    df_all_scenarios["Status"].isin(["Optimal", "TimeLimitAccepted"])
]

if not df_feasible.empty:

    best_configuration = df_feasible.loc[
        df_feasible["Net_AEC_EUR_year"].idxmin()
    ]

    print("\nBest configuration:")
    print(best_configuration[
        [
            "Scenario",
            "Number_of_Chargers",
            "Downtime_h",
            "PV_Capacity_kWp",
            "Net_AEC_EUR_year"
        ]
    ])

# %% Notebook cell 28

# Select best overall configuration
df_feasible = df_all_scenarios[
    df_all_scenarios["Status"].isin(["Optimal", "TimeLimitAccepted"])
].copy()

if not df_feasible.empty:

    best_configuration = df_feasible.loc[
        df_feasible["Net_AEC_EUR_year"].idxmin()
    ]

    print("\nBest overall configuration:")
    print(best_configuration[
        [
            "Scenario",
            "Number_of_Chargers",
            "Downtime_h",
            "Net_AEC_EUR_year"
        ]
    ])

    # Verify that all per-scenario hourly CSVs exist
    for downtime_h in sorted(df_feasible["Downtime_h"].unique()):

        hourly_file = output_dir / (
            f"solna_best_{int(downtime_h)}h_downtime_hourly.csv"
        )

        if not hourly_file.exists():
            raise FileNotFoundError(
                f"Missing hourly file: {hourly_file}"
            )

        print(f"Available: {hourly_file.name}")

    # Copy the best scenario without running Gurobi again
    best_downtime = int(best_configuration["Downtime_h"])

    source_file = output_dir / (
        f"solna_best_{best_downtime}h_downtime_hourly.csv"
    )

    destination_file = (
        output_dir / "solna_best_configuration_hourly.csv"
    )

    shutil.copyfile(source_file, destination_file)

    print(f"\nBest overall hourly CSV: {destination_file}")

else:
    print("No accepted configuration found.")

