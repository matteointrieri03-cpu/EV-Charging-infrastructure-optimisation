#!/usr/bin/env python
# coding: utf-8

# # Techno-economic optimization — Solna parking lot
# 
# This notebook contains the techno-economic optimization model. It takes as input the EV fleet schedule and optimize the charging strategy for different number of chargers and downtime duration.

# ### Library imports

# In[1]:


from IPython.display import display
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


# ### Parameters

# In[2]:


# parameters

# Chargers and vehicles
Slow_charger_rated_power = 7.4       # kW, AC charger rating
Charging_efficiency = 0.96          
Discharging_efficiency = 0.96
Min_charger_power_constraint = 1.4   # kW, to change
time_step_duration = 1               # hours per time step

# Batteries
Min_SoC_constraint = 0.2
Max_SoC_constraint = 0.8

# Grid connection
Max_total_power = 100.0              # kW, to update
Max_export_power = 100  # kW, provisional assumption

max_charger_bays_in_parking_lot = 6  # number of physical bays that could have chargers, change to total number of vehicles
min_number_of_chargers = 1

# Economic parameters

discount_rate = 0.065                   # annual discount rate, same as PV
lifetime = 15                           # years
capex_per_charger = 1300                # EUR per charger
op_and_maint_per_charger = 0.02 * capex_per_charger # EUR / charger / year
infrastructure_costs_per_charger = 900  # EUR per charger, installation + wiring

# Solver settings 

#solver_time_limit_seconds = 300       # per sensitivity run; increase for final results
solver_relative_gap = 0.01            # 1% relative MIP gap, change if needed
solver_messages = True


# ### Time Series

# In[3]:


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



# ### EV Fleet Schedule Import

# In[4]:


vehicle_file = Path('../01_Inputs/ev_vehicles_solna_fake_input.csv')  # change file with output from EV_Fleet_Schedule with correct path

df_vehicles = pd.read_csv(vehicle_file)

# Set of vehicles 

V = list(df_vehicles['ID'].unique())[:6]

# Vehicle characteristics as dictionaries

vehicle_type_dict = df_vehicles.set_index('ID')['VehicleType'].to_dict()
battery_capacity_dict = (df_vehicles.set_index('ID')['BatteryCapacity_kWh']).to_dict()  # kWh
summer_consumption_dict = (df_vehicles.set_index('ID')['SummerConsumption_kWh']).to_dict()  # kWh/day
winter_consumption_dict = (df_vehicles.set_index('ID')['WinterConsumption_kWh']).to_dict()  # kWh/day
arrival_time_dict = df_vehicles.set_index('ID')['arrival_time'].astype(int).to_dict()
leaving_time_dict = df_vehicles.set_index('ID')['leaving_time'].astype(int).to_dict()

# Simplifying assumption: each vehicle parks within the same local day.
for v in V:
    arrival, leaving = arrival_time_dict[v], leaving_time_dict[v]

print(f'Number of EVs: {len(V)}')
print(f'Max charging bays assumed for this Solna scenario: {max_charger_bays_in_parking_lot}')
display(df_vehicles.head())


# ### Optimization Model

# In[5]:


def run_market_optimization(number_of_chargers, V, downtime_duration):

    PV_capacity = PV_capacity_per_parking * len(V) # 1.7 kW per parking space, corresponding to one vehicle

    # lists for the sets

    T = df_time['Step'].tolist()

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
            t: pl.LpVariable(
                f'SoC_{v}_{t}',
                lowBound=battery_capacity_dict[v] * Min_SoC_constraint,
                upBound=battery_capacity_dict[v] * Max_SoC_constraint,
                cat='Continuous'
            )
            for t in T
        }
        for v in V
    }

    # Charging_State = 1 when vehicle actively draws charging power.
    Charging_State = pl.LpVariable.dicts('Charging_State', (V, T), cat='Binary')

    # Connected = 1 when a vehicle is connected to a charger
    Connected = pl.LpVariable.dicts('Connected', (V, T), cat='Binary')

    # Average power purchased from the grid over the hour (kW)
    Charger_Power = pl.LpVariable.dicts( 'Charger_Power', (V, T), lowBound=0, upBound=Slow_charger_rated_power, cat='Continuous')

    # Actual energy charged (kWh).
    Charging_Energy = pl.LpVariable.dicts('Slow_Charging_Energy', (V, T), lowBound=0, cat='Continuous')

    # Release = 1 when an EV physically disconnects at the beginning of hour t
    Release = pl.LpVariable.dicts('Release', (V, T), cat='Binary')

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

    vehicle_to_grid = pl.LpVariable.dicts('Vehicles to Grid', (V, T), lowBound=0, cat='Continuous')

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

            if ( weekday >= 5 or hour_of_day < arrival or hour_of_day >= leaving ):
                model += Connected[v][t] == 0
                model += Charging_State[v][t] == 0

            # Active charging is only possible when connected
            model += Charging_State[v][t] <= Connected[v][t]

            # Average charging power and received energy.
            model += Charger_Power[v][t] <= Charging_State[v][t] * Slow_charger_rated_power
            model += Charging_Energy[v][t] == Charger_Power[v][t] * Charging_efficiency * time_step_duration

            # Identify when a vehicle RELEASES a connection (Connected: 1 -> 0).
            if i == 0:
                model += Release[v][t] == 0
            else:
                previous_t = T[i - 1]
                model += Release[v][t] >= Connected[v][previous_t] - Connected[v][t] # if it was connected the hour before and now no it becomes 1
                model += Release[v][t] <= Connected[v][previous_t] # if the hour before it was not connecting for sure it is not releasing
                model += Release[v][t] <= 1 - Connected[v][t] # if it is still connected it does not release

            # Seasonal overnight consumption, kWh/day.

            if season_dict[t] == 'Winter':
                battery_night_consumption = winter_consumption_dict[v]
            else:
                battery_night_consumption = summer_consumption_dict[v]

            # we calculate the overnight consumption just once in the hour before arrival

            # Tuesday-Friday: deduct the full round-trip
            # consumption before arriving at the office.
            # Monday: battery is assumed recharged at home.
            # Saturday-Sunday: no commuting consumption.

            night_consumption = (
                battery_night_consumption
                if weekday in [1, 2, 3, 4]
                and hour_of_day == (arrival - 1) % 24
                else 0
            )

            # discharging limit constraint for V2G

            model += vehicle_to_grid[v][t] <= Slow_charger_rated_power * time_step_duration

            # no simultaneous charging and discharging

            # V2G discharging only when not charging

            model += (
                vehicle_to_grid[v][t]
                <= (1 - Charging_State[v][t])
                * Slow_charger_rated_power
                * time_step_duration
            )

            # V2G requires a connected vehicle

            model += (
                vehicle_to_grid[v][t]
                <= Connected[v][t]
                * Slow_charger_rated_power
                * time_step_duration
            )

            # Battery SoC balance

            if weekday == 0 and hour_of_day == arrival:

                # Monday: EV arrives after home charging having consumed half the daily commute energy (home-> office)

                # SoC[t] is measured at the END of the hour,
                # so include charging/V2G during arrival hour.

                model += SoC[v][t] == (
                    vehicle_battery_capacity * Max_SoC_constraint
                    - battery_night_consumption / 2
                    + Charging_Energy[v][t]
                    - vehicle_to_grid[v][t] / Discharging_efficiency
                )

            elif i == 0:

                # Initial state at the start of the study year
                model += SoC[v][t] == (
                    vehicle_battery_capacity * Max_SoC_constraint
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
            # for friday it needs energy just to come back since we assume it is charging at home

            if weekday < 5 and hour_of_day == leaving - 1:

                if weekday == 4:  # Friday

                    required_commuting_energy = battery_night_consumption / 2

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

        model += pv_production_dict[t] == Solar_to_grid[t] + Solar_to_charging[t] + Solar_Curtailed[t]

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

    solver = pl.GUROBI(
            msg=solver_messages,
            #timeLimit=solver_time_limit_seconds,
            MIPGap=solver_relative_gap,
            NodefileStart=0.5,
            Threads=2,
        )

    model.solve(solver)
    status = pl.LpStatus[model.status]

    if status != "Optimal":

        print(f"No optimal solution for {number_of_chargers} chargers.")

        return {
            "model": model,
            "status": status,
            "objective": None,
            "chargers_number": number_of_chargers,
            "downtime_duration": downtime_duration,
            "PV_capacity_kWp": PV_capacity,
            "Net_AEC": None,
        }

    print(f'Chargers: {number_of_chargers} | downtime: {downtime_duration} h | {solver_name}: {status}')

    # Only report economic outcomes when PuLP reports a solved optimal MILP.
    feasible_result = (status == 'Optimal')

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
        pv_production_dict[t] * time_step_duration for t in T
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
    }


# ### test: maximum number of chargers
# 

# In[6]:


# Maximum physical chargers 

max_number_of_chargers = min(max_charger_bays_in_parking_lot, len(V))
print('Maximum number of candidate chargers:', max_number_of_chargers)

results_test = run_market_optimization(max_number_of_chargers, V, downtime_duration=0)
print('Net AEC (EUR/year):', results_test['Net_AEC'])


# ### Sensitivity Analysis 
# 
# For each downtime scenario, we reduce charger count one at a time, starting with the maximum. The loop stops at the first reported infeasible model.
# 
# 

# In[7]:


output_dir = Path("../03_outputs")
output_dir.mkdir(parents=True, exist_ok=True)


def run_sensitivity_analysis(downtime_duration, scenario_name):

    sensitivity_results = []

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

        if result["status"] != "Optimal":
            print(f"Stopping at {number_of_chargers} chargers.")
            break

    # --------------------------------
    # Export scenario
    # --------------------------------

    df_sensitivity = pd.DataFrame(sensitivity_results)

    safe_name = (
        scenario_name.lower()
        .replace(" ", "_")
        .replace("-", "_")
    )

    csv_path = (
        output_dir / f"solna_{safe_name}_sensitivity.csv"
    )

    df_sensitivity.to_csv(csv_path, index=False)

    print(f"Results exported to: {csv_path}")

    display(df_sensitivity)

    return df_sensitivity


# ## Scenario 1 - no downtime, max flexibility

# In[ ]:


# No downtime after disconnecting/reassigning a port

scenario_1_results = run_sensitivity_analysis(
    downtime_duration=0,
    scenario_name='Scenario 1 - no downtime'
)


# ## Scenario 2 - downtime 1 hour

# In[ ]:


# One full-hour port-blocking period after every disconnection

scenario_2_results = run_sensitivity_analysis(
    downtime_duration=1,
    scenario_name='Scenario 2 - 1h downtime'
)


# ## Scenario 3 - downtime 2 hours

# In[ ]:


# Two full-hour port-blocking periods after every disconnection

scenario_3_results = run_sensitivity_analysis(
    downtime_duration=2,
    scenario_name='Scenario 3 - 2h downtime'
)


# ## Exporting to one CSV

# In[ ]:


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
    df_all_scenarios["Status"] == "Optimal"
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


# ## Export hourly results for best configuration

# In[ ]:


def export_hourly_results(result, filename):

    if result["status"] != "Optimal":
        print("No solved results to export.")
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
            "Step": t,
            "DateTime": df_time.loc[t, "DateTime"],
            "PV_Generation_kW": pv_production_dict[t],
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


# In[ ]:


# Best configuration - Hourly export


# Select optimal solutions

df_feasible = df_all_scenarios[
    df_all_scenarios["Status"] == "Optimal"
]

if not df_feasible.empty:

    # Configuration with minimum Net AEC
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

    # Run optimization again only for the best configuration

    best_result = run_market_optimization(
        number_of_chargers=int(best_configuration["Number_of_Chargers"]),
        V=V,
        downtime_duration=best_configuration["Downtime_h"]
    )

    # Export its hourly results
    if best_result["status"] == "Optimal":

        df_best_hourly = export_hourly_results(
            best_result,
            "solna_best_configuration_hourly.csv"
        )

else:
    print("No optimal configuration found.")

