# NIBE F750 Smart Control

One **Marketplace (HACS) integration** installs the adaptive controller and both dashboard cards. It uses Home Assistant's built-in **myUplink** connection. No separate Java service, YAML controller package, model server or manual JavaScript copying is required.

![Circuit diagram](docs/dashboard.png)

## Install or update

1. Set up Home Assistant's built-in **myUplink** integration for your F750.
2. Add `https://github.com/bimmerman1911/nibe-f750-dashboard` as a custom repository with category **Integration**, then install **NIBE F750 Smart Control**.
3. Restart Home Assistant. For a new installation, add **NIBE F750 Smart Control** under Settings → Devices & services.
4. Refresh the browser and add either or both cards:

```yaml
type: custom:nibe-f750-card
```

```yaml
type: custom:nibe-f750-smart-card
```

Existing installations only need the Marketplace update, HA restart and browser refresh. Options, learned state, history, pause state and cloud-write timestamps are retained. There is no trial activation or training-completion gate. New installations start enabled; an existing paused installation remains paused.

The integration registers its bundled cards automatically. For YAML-mode dashboards, remove old NIBE resource URLs to avoid loading an outdated duplicate.

## Default cost after midnight defrost — v0.58.2

When the F750 was defrosting at midnight, the Default cost could stay blank all day. The comparison now includes the remaining part of that cycle. It uses the recorded end time when available and estimates the remaining duration from the starting readings otherwise. Later defrost events stay independent of the fixed-curve simulation.

The card gives a more specific reason if the starting readings, weather or prices are missing or the simulation fails. Incomplete days still cannot produce a full-day comparison. Smart Control costs and heat pump commands are unchanged.

**Update in Marketplace and restart Home Assistant.** Existing history is reused on the next forecast.

## Smoother compressor operation — v0.58.1

The planner now keeps the heating plan when the optimiser requests Normal hot water but the tank is too warm to start charging. If the entire writable interval needs no charge and the reserve policy permits deferral, the controller uses Economy. Locked settings, required charges and the 06:00 reserve remain protected.

When a period at high compressor output sits next to a planned stop, Smart Control tests steadier curve adjustments across both periods, even at flat prices. It simulates the resulting compressor speed, room temperatures, hot water and electricity cost through the end of the price horizon. A cheaper plan must still meet the comfort and reserve checks. A large price difference can still justify coasting.

In diagnostics, `planning.dispatch.modulation_replays` counts the extra part-load alternatives evaluated. The existing time budget and cloud write interval are unchanged.

**Update in Marketplace and restart Home Assistant.** No new settings are needed.

## Learning when the house warms or cools — v0.58.0

**Update in Marketplace and restart Home Assistant.** Smart Control reuses saved observations and checks up to nine days of available Recorder history. No new sensors, options or changes to the pump are needed.

The building heat-loss coefficient still changes slowly, using overnight measurements and two later nights to check each change. If the observations cannot reliably identify both heat loss and thermal mass, the controller retries with the mass held fixed. An old, unvalidated extra loss is checked once against the median of the saved airflow-qualified nights. When fewer than six are available, the unsupported extra loss is retired. A temporary compressor recovery margin of up to 0.25°C protects the colder room until two new qualifying nights are evaluated. The inline-heater minimum stays separate.

Smart Control also measures how much warmer or colder the rooms end up than expected for the outdoor temperature, airflow and estimated heat delivered. It accounts for heat still in the heating system. Every four hours of local time has a separate estimate. At least three days of observations are needed for a recurring adjustment, with the most recent day or two reserved to check it. Gaps, unusual warming and inline heat interrupt learning. These estimates include unmeasured sources of heat and possible errors in estimated heat delivery.

The controller checks earlier one-hour forecasts against both room sensors. Three or more independent, comparable hours can refine the estimate by up to 0.12 kW in either direction. The total adjustment is capped at 0.65 kW and at the equivalent of 0.3°C per four hours. Heating, ventilation and the Default comparison share the same estimates.

Download diagnostics to inspect `learning.background_heat` for each time period and `learning.night_validation` for the overnight model. Positive background gains reduce the predicted heating requirement. Forecast accuracy still depends on weather, available sensor history and how closely the heat pump follows the plan.

## Estimated cost today — v0.57.0

The planner and dashboard count the compressor, inline heater and exhaust fan at each interval's electricity price. Circulation pump power is outside both estimates. The planner uses the full available forecast. The card covers the local calendar day, including 23- and 25-hour days.

**Smart Control** adds estimated electricity use so far to the cost of the remaining plan through midnight. The F750 has no dedicated compressor electricity meter here, so compressor power comes from frequency and BT12. Inline power comes from the pump. The planned inline heater counts only when allowed. The fan estimate uses the reported percentage and the same cubic power curve and maximum wattage as the planner. Recorder can restore missing fan readings after an upgrade. Where readings are still missing, the estimate uses Normal speed. Historical power predictions already issued keep their original values.

**Default** simulates fixed-curve degree-minute control with Normal hot water from the same midnight starting conditions, using observed weather followed by the forecast. The curve offset is configurable and defaults to zero. This simulation remains independent of the planner's choices.

Open **Cost details** to see how the comparison works.

- **So far** and **Remaining** add up to the Smart Control estimate. Neither includes a charge or credit for stored heat.
- **Fixed curve** is the original simulated electricity bill. Both simulations supply their full heat and electricity output, including modulation, defrost and the planner's learned COP corrections. For past heating, the comparison uses available air-side heat estimates. Where heat output is unknown, it uses the fixed curve's conversion rate for that service.
- **Heat quantity** adjusts Default's space heating and hot water separately to supply the same total heat as Smart Control. This preserves the simulated timing and the mix of compressor and inline heat. Fan electricity stays separate. If the fixed curve never supplies a service, that service keeps its Smart Control cost.
- **Midnight reserve** accounts for differences in heat left from that production after building and tank losses, emitter delay and ventilation. It values the difference at the planner's cost to replace heat, using separate heating and hot-water COPs and the nonnegative median tariff over the last six hours of the comparison. The planner uses the same valuation for reserve shortfalls at the end of its own horizon. The two endpoints may differ.

These are estimates. Default's adjusted cost can be higher or lower than Smart Control. **Timing only** means a complete electricity record lacks the heating and hot-water split. In that case the same heating kWh are priced at Default's average heating rate, with fan costs kept separate. If recorded or planned electricity is missing, the card explains the gap and the integration checks Recorder automatically.

The integration diagnostics include `daily_cost_comparison`. The unadjusted `default_raw_sek` plus `comparison.volume_sek` and `comparison.reserve_sek` gives the displayed Default cost when matching heat. The difference between Default and Smart Control splits into timing, heat matching and fan electricity. `smart_fan.fallback_seconds` records how long Normal speed was assumed for missing past readings.

**Update in Marketplace and restart Home Assistant.** Existing history, settings and learned data are retained. The comparison never sends commands to the F750.

## Defrost prediction — v0.55.0

Smart Control checks each minute whether the F750 is likely to start defrosting **within the next 15 minutes**. It uses `sensor.vp_decrease_from_reference_value` when available. It can also calculate the drop from measured BS1 and reference airflow at a stable fan speed. The model ignores airflow changes for ten minutes after a fan adjustment. It also checks outgoing air (BT21), evaporator temperature (BT16), compressor frequency, run time and whether the pump is heating rooms or water.

The controller learns from completed defrosts and comparable runs without a defrost. A gap in readings or an interrupted run discards an unfinished check. The model can use up to 28 days of local observations. Its initial duration estimate is 10½ minutes, refined using similar completed cycles and the time already spent defrosting.

A probability of at least 60% with airflow evidence or 70% without it lets the planner account for a possible interruption. The planner weights the interruption by its probability and drops it if a candidate would stop the compressor before the expected start. A confirmed defrost takes precedence. The simulation pauses compressor output, continues degree-minute accounting and models the impact on room temperature, tank charging and electricity use. It returns to cycle-average output after the short post-defrost period. Smart Control never triggers a defrost. Replanning leaves the normal myUplink write interval and inline heater controls unchanged.

Download the integration diagnostics and look under `defrost_prediction` for current evidence, estimated timing and results from completed 15-minute checks. A lower `brier_score` means the probabilities were closer to observed outcomes. `forecast_model.defrost` records the estimate used for the last plan. In `forecast_steps`, `defrost_minutes` shows expected compressor downtime in each affected interval, weighted by probability for unconfirmed events.

**Update in Marketplace and restart Home Assistant.** Smart Control automatically checks up to nine days of available Recorder history and continues learning locally. No new helpers or settings are required.

## Checking the indoor forecast — v0.54.9

Smart Control retains the first active heating plan in each quarter hour and checks what it predicted for upstairs and downstairs **1, 4 and 12 hours ahead**. Each check needs a room report within five minutes of its target. A later plan cannot replace the original prediction. The controller keeps up to 192 checks locally across restarts.

Download the integration diagnostics to see `indoor_forecast_validation` for the current house parameters and `indoor_forecast_all_models` for the recent history. Positive bias means the plan predicted a warmer room than observed. MAE is the average size of the error in either direction. A missing score means there are no qualifying reports yet. Each room report counts once per horizon.

The breakdown flags weather differences, unexpected warmth, changed commands, pump output differences and incomplete data. Flags can overlap. They indicate possible explanations. For example, an average BT1 forecast miss of 1.5°C flags weather. A mean difference of 0.35 kW in estimated heat output with matching controls flags pump response. Individual checks include the plan ID and the original predictions.

If the house repeatedly ends up colder than predicted, Smart Control can start compressor recovery up to **0.25°C** above the usual minimum, capped at a quarter of the comfort range. For each room and horizon, the controller averages errors within each hour. After at least four distinct hours of evidence, it calculates the 75th percentile of those hourly averages. The largest positive result sets the margin. Changed controls, unexpected warmth and incomplete evidence are excluded from this adjustment. The inline-heater minimum stays separate.

The overnight heat balance uses at least six earlier nights for fitting and two later nights for checking. It applies the limits on changes to heat loss and thermal mass and estimates background gains before scoring. When heat storage history supports it, the model also compares heating delays of 0, 0.5, 1, 2 and 4 hours. A candidate must improve the later temperature predictions without increasing the worst overestimate of how warm the colder room will be. See `learning.night_validation` for the reason, the comparison and the score of the model actually used. Ventilation losses remain separate from the reference heat-loss coefficient.

**Update in Marketplace and restart Home Assistant.** Existing parameters are retained. The old validation score is retired. The controller checks available Recorder history and collects new forward predictions automatically. No new settings or helpers are needed.

## Heating output and COP by fan speed — v0.54.8

The building, ventilation and compressor models now use the same airflow checks. With a known fan preset, Smart Control prefers live BS1 and can use a unit-bearing reference if BS1 is missing. A unitless BS1 value must agree with the installation’s empirical preset curve. A fan change or a gap in measured heat breaks the learning window. The forecast can use up to two hours of cached airflow from the same preset, then the preset curve. Neither fallback trains the model. The diagram keeps its last-known reading.

The model records actual compressor Hz, the reported maximum and the effective ceiling at that airflow. Steady runs teach active output. Complete cycles include the heat lost to defrost and ramp-up. Three comparable cycles at the same fan speed take precedence over short ventilation windows. A low-speed run can teach the COP map about modulation without setting full-load capacity. Smart Control and Default use the same estimates.

After updating in Marketplace, restart Home Assistant. The integration automatically rechecks recent Recorder history when available. Older fan windows without compressor speed cannot qualify for full-load estimates. No new settings or helpers are required.

In the integration diagnostics, `forecast_model.air_limit` identifies the airflow source, units, age and calibration basis. Under `forecast_model.space_heat_observations.global_fit`, each surface reports a `holdout` after eight runs. It shows mean absolute heat error in kW and COP error by load, Hz, airflow and defrost frequency. A group with zero scored runs has insufficient coverage. Old observations without a ceiling have unknown relative load. These checks compare later sensor-based estimates with predictions from earlier runs. Heat and compressor electricity remain estimates without dedicated metering.

## Shared pump model — v0.54.7

Smart Control and Default use the same fitted C1 heating curve, compressor response to degree minutes, BT61 warming and cooling rates, and threshold for additional heat. The simulation uses steps of up to five minutes for both policies. The optimiser can change offsets and hot-water mode. Default keeps its configured offset and Normal hot water. When their settings and starting conditions are identical, the two simulations produce the same heat, tank temperature, degree minutes and electricity use.

The controller saves the estimated heat still reaching the rooms at the start of the local day. Default starts from that snapshot and uses the observed timing of temporary warmth, including a fireplace. If Recorder recovers a starting point without a saved heat inventory, the model estimates it from the starting output. Diagnostics identify that fallback in `daily_default_cost.inventory_source`. Smart Control continues to use observed operation for elapsed hours.

In the integration diagnostics, `calibrated_response` shows the parameters used for the current plan. `pump_response_validation` checks predictions about 10–16 minutes ahead against later BT61, compressor frequency and degree-minute reports. It lists the number of distinct reports, signed error (prediction minus observation) and mean absolute error in °C, Hz and degree minutes respectively. Missing reports, detected defrost, mismatched controls and active additional heat are excluded. The individual readings and report times are available in the offline replay with `--outcomes`. These checks use existing Home Assistant readings and require no extra myUplink calls.

## Replaying a decision offline — v0.54.6

Each new schedule has a `plan_id` on the heating forecast sensor. Smart Control keeps up to 96 recent schedules locally, with a 4 MiB limit on compressed replay data. Cached forecasts reuse the same record. The dashboard still shows only the current journal message. Plans made before this update cannot be reconstructed.

To investigate a particular decision, download the integration diagnostics under **Settings → Devices & services → NIBE F750 Smart Control**. Keep the file private. It contains household temperature, consumption and operating history, including compressed readings. The archived inputs and the later service attempts and pump reports are stored separately.

From a checkout of the matching release, use Python 3.12 or newer with time zone data installed. The script runs locally using the standard library. It makes no Home Assistant, myUplink or network calls.

```sh
python3 scripts/replay_plan.py diagnostics.json --list
python3 scripts/replay_plan.py diagnostics.json
python3 scripts/replay_plan.py diagnostics.json --plan PLAN_ID --outcomes
```

The second command checks the newest plan. The third accepts an ID from the list. `matches` checks the recalculated commands, reasons, scores, recovery deadlines and search work. The replay repeats the native search with the original budget decisions and HiGHS proposals. It uses the fan schedules evaluated at the time, including final coasting adjustments. Fan selection and optional inline windows are recorded separately. It never uses newer prices, weather or pump readings to rank the earlier alternatives.

For space heating, the report distinguishes the current interval from the first writable one. It compares steady operation, requesting maximum C1 in the first writable interval and requesting minimum C1 for the first hour before resuming the selected plan. The F750 can delay or limit actual production. A blocked alternative shows the first applicable constraint. For comparable plans, a positive `cost_difference_sek` means the alternative costs more over the forecast. `objective_difference_sek` also values the remaining heat reserve. These are simulated differences. The separate `--outcomes` section shows what the controller requested and later pump reports, with values paired with their Unix report times. A successful service call alone does not confirm the pump's response.

## Plan journal — v0.54.2

The Smart Control card shows and saves the current update from your heat pump. The pump opens with a greeting and names when the next part of the plan applies, for example a gentler run overnight or a pause this afternoon. It can describe doing more of the heating while electricity is cheaper, or continuing through an expensive period because a tested alternative would let the house cool too far. A meaningful predicted change in the cooler room's temperature can accompany the plan. Coasting refers to a sustained off period in the same activity used by the schedule chart.

When price information is available, the journal gives an approximate current rate. It uses the full published day to say whether prices are steady or moving and where the current rate sits in that day's range. The journal speaks in broad parts of the day and can add weather, current operation or tomorrow's published outlook where relevant.

The card shows a built-in summary as soon as a plan is ready. The local [Liquid AI LFM2.5‑350M](https://huggingface.co/LiquidAI/LFM2.5-350M-GGUF) chooses the phrasing and supporting details of the selected space-heating strategy. The journal stores one message at a time.

On supported 64-bit ARM and x86 Linux hosts, Home Assistant retrieves the runtime and a 219 MB model automatically in the background. The integration checks the model checksum and runs inference on one CPU thread in a short-lived, lower-priority process. If narration is unavailable, the journal continues with built-in summaries.

To roll back, select an earlier version in the Marketplace repo’s download menu and restart Home Assistant. The journal uses its own `.storage/nibe_f750.plan_journal` file and caches the model in `.storage/nibe_f750.narration`.

## Four-variable COP map — v0.45.0

The planner learns how space-heating performance varies with compressor speed, condenser temperature (BT12), airflow and extract-air temperature (BT20). A regularised fit uses all qualifying recent runs to estimate performance between measured conditions. Nearby runs add more influence when they agree. Estimates fade towards the existing physics model as observations become sparse or operating conditions move outside the recorded range.

Steady periods estimate active output. Complete runs estimate cycle-average output and electricity including defrost. Each broad fit is checked against recent runs held out of training. The map refreshes as new observations qualify, and its estimates are cached for the heating and ventilation candidates. Diagnostics list broad and local speed coverage and report the held-out errors.

## Part-load space heating — v0.44.0

The planner compares steady space heating, early part-load followed by recovery, and price-shifting schedules across the same forecast. It estimates the load the building needs and translates that heat into a C1 offset using measured supply temperature and the degree-minute balance. It checks the effect of lowering the target across the existing command commitment before choosing an offset that aims to keep the compressor running.

The heat dispatch model now estimates condenser temperature separately at each compressor load. Both the dispatch and native replay use the same heat and power estimates. Complete cycles account for defrost, while stable 30-minute periods help learn active output between speed changes. The integration imports qualifying older observations from Home Assistant Recorder when available. Diagnostics report part-load minutes, starts and the speed ranges supported by the observations.

## Room set points and recovery — v0.54.5

Set the **C1 upstairs room set point** and **C2 downstairs room set point** under **NIBE F750 Smart Control → Configure**. Existing entries inherit the old set point for both rooms. C2 follows the measured upstairs temperature with the difference between the set points applied, within the shared minimum and maximum. With set points of 21°C and 19.5°C, a 19°C minimum and 19.4°C upstairs, the downstairs target is 19°C.

If downstairs drops below the minimum, Smart Control can open the shunt another step during heating when supply is available. If both rooms are cold and upstairs is equally cold or colder, the shunt holds. C1 still drives degree minutes. The separate inline heat minimum and cloud write interval are unchanged.

The controller learns how the temperature difference between the two rooms changes during steady 30-minute periods. It uses the C2 offset, the requested downstairs supply and both measured supplies to distinguish reduced mixing, ordinary mixing and supply saturation. A matching observation has more influence as coverage grows. Its influence fades over the forecast. Missing readings leave the general room model in use. These are estimates of room response without direct measurement of water flow.

Each final ventilation adjustment recalculates the room and hot-water recovery limits. A reachable deadline stays in place across replans. Live temperatures falling behind the forecast or missing the deadline can still trigger extra heat.

## Full-horizon heat optimisation — v0.54.4

The planner uses HiGHS to optimise heat production across the overlap of published prices and weather, including tomorrow's prices when available. It models building heat storage, compressor load and startup, the write gate, COP, and the compressor time reserved by a candidate hot-water schedule. Home Assistant installs the solver as an integration dependency.

The solver uses the simulated heat and electricity for each command, split at tariff, ventilation and activity changes. Heat produced after a write restriction ends stays in the later interval. A period spent entirely heating water has zero space-heating production. The dashboard can still show quarter-hour averages.

The planner weights price percentiles by elapsed time. It values missing heat at the end of the plan using the median price over the final six hours of available prices, or the whole horizon if shorter. The rate has a floor of zero. Competing plans share the same recovery conditions, so changing the final fan setting cannot change the value of an identical heat deficit.

The controller starts with a native-replayed schedule. It translates solver proposals into C1 offsets, checks them with the detailed degree-minute model, and reuses the actual predicted response in a second solve. It also checks paired changes that heat earlier and reduce expensive recovery. A replacement must score better in the native model, leave comparable warmth and hot-water reserve, and hold up when the forecast is 0.5°C colder and space-heating output is 5% lower.

Diagnostics report solver runtime, objective bounds for the reduced dispatch model, native replays and their final estimated cost. The dispatch bounds are conditional on the hot-water and ventilation schedule used in that solve. Forecasts normally refresh every 15 minutes. Solver work runs in the background with an initial 24-second planning budget inside the controller deadline.

## Space-heating efficiency — v0.42.0

The planner learns estimated space heat and compressor electricity from completed operating periods at comparable compressor speeds, airflow, exhaust-air temperature and condenser temperature. The energy totals include defrosts and restart ramps when recorded. Hot-water and inline heating are excluded from the fit. BT16 is recorded when available to help check how evaporation temperature varies with speed.

The forecast uses the learned heat and electrical estimates together, with the original model filling gaps in observation coverage. Local estimates require a held-out run to agree with the fit before they can influence a plan. At each planning cycle, a candidate for steady space heating uses the C1 offset and degree-minute response to aim for the output the building needs. It competes with the existing price-shifting candidates on estimated electricity cost at comparable room comfort and water reserve.

Recent usable Recorder history is imported automatically. Diagnostics include model coverage, estimated space-heating COP, heat and electrical energy, and minutes scheduled near maximum speed. These figures use estimated sensible recovery and compressor power.

## Persistent building heat-loss coefficient — v0.40.0

The building HLC is saved and expressed at a reference airflow of **150 m³/h**. The forecast adds **0.34 W/K per m³/h** of airflow above that reference and subtracts the same amount below it. The measured airflow affects the heat budget even when automatic ventilation control is off. Changes in airflow are also accounted for in the historical heat balance before it can change the stored coefficient.

HLC learning uses complete 6–12 hour night balances with estimated delivered heat, indoor–outdoor temperature difference and room temperature change. Updating HLC requires at least eight nights with airflow data, a range of temperature differences and a successful check on two later nights held out of fitting. An accepted update changes the coefficient by at most **5 W/K or 5%**, whichever is smaller. Only the earlier training nights contribute to the estimate of background heat gains.

The upgrade uses the configured starting HLC and reuses the saved night and defrost history. It fills in airflow from Recorder where that history is available. Diagnostics show the reference coefficient, effective coefficient at the measured airflow, and evidence for the last accepted update.

## Heat balance across the forecast — v0.39.0

Smart Control first simulates a schedule that uses the F750’s available space-heating capacity while respecting the upper room limit and hot-water reserve. It compares price-driven schedules against that reference across the full forecast. The comparison includes sustained output after defrost, native ramp and write timing, hot-water interruptions, building heat loss and the heat already stored in the house. If the compressor cannot keep up, savings alone cannot justify a deeper or longer shortfall at comparable room and hot-water comfort. The heat-delivery reference is available even if the optional price search reaches its time budget.

Home Assistant diagnostics report the estimated heat delivered, net losses and colder-room temperatures for the selected schedule, the capacity reference and an evaluated coast when available. Recent decisions keep these figures for later review.

## Hourly ventilation optimisation — v0.41.0

Confirm the F750's existing fan percentages for modes 0–4 are **78%, 68%, 85%, 92%, 98%** and keep their temporary return times at **four hours** in menu **1.9.6**. Enable **Optimise ventilation hourly** in the integration options. Smart Control sends preset IDs through `myuplink.set_datapoint` (datapoint 47260) using the device associated with its fan-speed sensor. It shares the existing cloud-write budget and uses the four-hour timer as a fallback to Normal.

The planner reviews the fan preset after each hourly decision period using the full known price and weather horizon. A full hour with no planned space heating uses **Speed 1 (68%)**, including hours that contain hot-water charging. Other hours use the usual comparison of electricity costs and comfort. The controller writes a preset when it changes or when the native timer is about to interrupt a temporary speed that is still needed. Later hours are provisional, and any final partial hour uses Normal.

Electricity includes the modulating compressor, fan, hot-water heating and available inline heat. The model uses the BS1 curve for forecast airflow and applies the airflow correction to the building HLC for each preset. It learns sensible recovery per compressor Hz and defrost time from comparable operating runs. Home Assistant diagnostics show hourly decisions and sample coverage. The circuit diagram shows the live GQ2 fan percentage.

## Provisional compressor output — v0.34.4

Smart Control uses 2.4 kW as the default estimate at full speed during active space heating. The room learner uses the airflow and temperature estimate when available. The planner uses a provisional 2.0 kW sustained space-heating estimate at 70 Hz, reduced if the compressor is limited below that speed. Closely matched observed defrost cycles take precedence. Hot-water charging is simulated separately.

Since v0.34.5, the planner estimates typical output from the weighted median of closely matched cycles. Unusually long defrosts can influence the estimate once at least three comparable cycles show that pattern. When evidence is sparse, it uses the provisional output.

Since v0.34.6, sustained space heating observed in the previous 24 hours can raise the estimated evaporator limit. The planner reduces the observed speed for colder extract air or lower airflow and respects the F750's current reported maximum.

The room-response learner converts legacy state to the active compressor heat reference and keeps learning from local measurements.

## Local outdoor estimate — v0.35.0

The planner estimates the F750’s outdoor BT1 temperature by applying `offset + amplitude × cos(2π × (hour − peak) / 24)` to SMHI temperatures. It uses `sensor.utetemperatur_smhi` for the current reading when available and the selected hourly weather entity for upcoming temperatures. The defaults are **−1.45°C**, **0.47°C** and **15.0** in Europe/Stockholm local time, including daylight saving time. All three are in the integration options.

The Outdoor forecast chart shows the corrected estimate and the source temperatures. Missing readings can be covered by the hourly weather data. If the data cannot cover the forecast start, Smart Control falls back to temperature control. The correction is an empirical fit evaluated on autumn and early winter data.

## Overnight heat loss and sustained compressor output — v0.34.0

Smart Control learns the building’s heat-loss coefficient from 6–12 hour overnight energy balances. It compares estimated space heat with indoor–outdoor degree-hours and the room-temperature change. Hot-water charging and defrost time stay in the balance with zero new space heat. Windows containing inline-heater use are excluded.

The model estimates compressor heat from myUplink airflow, BT20, BT21, BT12 and compressor frequency. It averages output over complete defrost cycles and uses comparable airflow, supply temperature, outdoor temperature and compressor limits to estimate sustained capacity. When that capacity is needed to hold rooms near the configured minimum, the planner preserves heating demand.

Smart Control reads available Recorder data in the background and continues learning from live observations. Integration diagnostics show the sample coverage, validation status and estimated sustained output. The air-side calculation estimates sensible heat recovery. Latent heat from moisture is outside that calculation.

## Lowest-cost heating and comparable recovery — v0.33.0

Smart Control chooses the lowest estimated electricity cost among evaluated plans that meet configured room and hot-water limits. If capacity prevents meeting a limit, it compares plans with similar average, worst and final shortfalls and a recovery deadline within 30 minutes of the earliest comparable trajectory. A reachable deadline carries into the next replan. The final energy cost includes an estimate of heat still needed beyond the forecast to reach the configured minimums. Temperature uncertainty breaks cost ties.

Inline-heater proposals compare compressor and inline electricity together against a compressor-only run. The search tests adjacent cheap quarters as one continuous permission window and can replace a separated expensive run. A proposed run must justify its cost through the same recovery requirements. The F750 determines how much power it draws up to the configured cap.

Since v0.33.1, when the compressor plan reaches the room and hot-water targets, optional inline heat competes against its existing recovery deadline. A faster inline trial cannot make that deadline earlier. The bounded search also tests later cheap quarters as standalone runs against early and contiguous runs.

## Temporary heat from a fireplace or sunlight — v0.32.0

Smart Control checks each room for two successive rises beyond what its model expects from outdoor temperature and the heat pump. It sets aside affected observations for room and emitter learning while continuing the hot-water and native compressor learning. The forecast includes the extra heat in the affected room and lets it fade. If the other room is still near its minimum, Smart Control trims the C1 offset without a large drop that could reset degree minutes and cut shared heating.

## Recovery from a sudden degree-minute reset — v0.31.3

While space heating is running, Smart Control checks for jumps from at least 120 degree minutes below zero to within 20 of zero that are too fast to explain from the C1 supply temperatures. It keeps the pre-jump balance as a temporary recovery target. With room to heat, it raises or holds the C1 offset at the next permitted write until the pump reports that balance again. It then refreshes the normal plan.

Intentional coasts are excluded. If a measured C1 target drop takes the supply difference past the configured compressor stop threshold, Smart Control records a `target_drop_stop` and leaves the old deficit cleared. An unexplained jump is recorded as `sudden_reset`. Recovery waits during hot-water charging, defrost or a gap in live readings, and ends at the configured room ceiling or after two hours. The F750 still owns degree minutes and compressor operation. Recovery uses the existing myUplink write budget and the latest event is available in integration diagnostics.

## Compressor stop after a C1 target drop — v0.31.2

The forecast now models the F750 resetting degree minutes and stopping space heating when the measured supply exceeds the C1 target by more than **max diff compressor**. Smart Control uses the factory 10°C value by default. If your F750 uses a different value in menu 5.1.3, enter it as **Compressor stop temperature difference** in the integration options. [NIBE F750 installer manual](https://www.nibe.eu/assets/documents/19551/331467-4.pdf)

## Degree minutes during hot-water charging — v0.31.1

The planner now continues updating degree minutes from C1 supply and its target during hot-water charging. It carries that balance into the forecast for when the compressor can resume space heating.

## Dashboard space heating toggle — v0.54.3

The **Space heating** switch beside **Inline heater** starts on and remembers its setting. While Smart Control is running, switching space heating off sends −10 to both curves immediately. Switching it back on calculates new offsets from the current room readings and resumes planning. Only the two manual curve changes can bypass the current write interval. **Pause control** pauses Smart Control as a whole.

If either circuit is unavailable or still reports −10, Smart Control remembers that circuit across restarts. It retries using current readings at the next permitted opportunity. If room readings are missing, a returning circuit can leave shutdown using its neutral curve setting. Switching heating off again cancels outstanding resume requests. The **Space heating** switch lists outstanding circuits in its `resume_pending` attribute.

The daily **Smart Control** estimate includes recorded consumption and the remaining hot-water plan. The **Default** heating-cost comparison is paused while space heating is off.

## Dashboard permission for inline heat — v0.38.0

The **Inline heater** toggle beside **Pause control** is the permission for planned inline heating. **Allowed** gives Smart Control permission to open the power cap during economical windows when live heating demand supports the plan. **Blocked** keeps the cap at 0 kW or restores it at the next permitted write. The orange **Inline estimate** stays visible in either state. The setting is saved across restarts. Installations without a previously configured inline switch start blocked.

Smart Control first plans with the compressor alone. When the colder room is predicted to fall below **Minimum room temperature for inline heat** (18°C by default), it can consider backup heat for the house. The normal **Minimum room temperature** guides compressor planning. Inline heat can also be considered when the tank is forecast at least 0.1°C below its minimum or at least 0.5°C short of the 06:00 charge target. The planner tests low-price windows for the next 12 hours. Set **Maximum inline power** in the integration options and allow additional heat in the F750's native settings if you want it to run during planned windows.

Windows start on a price-quarter boundary. Each window is modelled over 16 minutes, with consecutive selected quarters combined into one run. The existing 902-second write separation and one-minute polling can shift the actual start and restoration. NIBE determines heater staging and demand within the cap. The controller restores 0 kW at the first permitted end-of-window write and waits for confirmation. A Home Assistant or myUplink outage can delay restoration. On restart, the controller prioritises closing the cap if a previous write might have left it open.

Manual curve changes cannot postpone a reserved 0 kW request. The **Inline heater** switch shows permission. If the F750 has yet to confirm closure, the dashboard warns you even when permission is blocked. The switch's `cap` attribute shows the reservation and request times. Smart Control accepts only a fresh 0 kW report after the request. Forecasts continue while it waits. Other automatic writes, including hot-water changes, wait for confirmation and the shared write interval. Smart Control then resumes hot-water scheduling, including the 06:00 reserve.

## Indoor temperature history and plan — v0.29.0

The Smart Control card replaces the weekly electricity-cost table with an interactive indoor-temperature chart. C1/upstairs and C2/downstairs share one Celsius axis and a default 24-hour window: the previous 12 hours of recorded temperature and the next 12 hours of the active plan's separate room predictions. A Now marker separates solid recorded lines from dashed predictions. Zoom, pan, inspection, series visibility and point-label controls are available.

History is read from HA Recorder for the existing upstairs/downstairs sensors and automatically refreshed at most every five minutes while the card is open; it does not poll NIBE. Unavailable recorded values break the line. Missing history remains blank, and stale/inactive plans do not show future predictions. No additional sensors or helpers are required. The accounting backend is retained for the existing power-history chart; controller behavior is unchanged.

Update in Marketplace, restart HA and refresh the dashboard.

## Persistent airflow for capacity forecasts — v0.28.1

The capacity estimator now remembers the latest valid, unit-checked reference airflow across restarts and uses it when that sensor is unknown or stale. This follows the installation's continuously running, largely constant ventilation assumption. Diagnostics identify live versus retained airflow and its age. A valid new airflow value replaces it immediately; an explicit numeric low/zero flow is not overridden by the cache.

Existing installations initialise this cache from their most recent qualified airflow observation, without resetting learning. Initial Recorder backfill also retains independently observed airflow when available. Missing airflow never qualifies new evaporator calibration windows, and retained data is not presented as a fresh measurement. The existing fourteen-day capacity-evidence window remains in force.

Startup/current compressor frequency is no longer used as an estimate of maximum capacity. The estimator uses the calibrated relationship with retained airflow, then qualified sustained-operation evidence where available. With no qualified capacity evidence, active thermostat control continues while evidence accumulates rather than publishing an invented minimum-speed maximum. No fan, compressor-speed or protection setting is written.

Update in Marketplace and restart HA; no new helpers, setup or learning reset is needed.

## Coordinated production and recovery — v0.28.0

C1 remains the primary production/degree-minute actuator. The planner and live dispatch now share a 48-minute direction commitment: a large initial move is allowed, but ordinary reversals wait three command periods. A measured or simulated room-limit breach can override this hold. Direction and change time persist across restarts; existing rolling cloud-write limits still apply, including emergencies. Forecasts simulate this commitment rather than applying an unexplained output slew limit afterward.

C2's upward adjustment freezes when its requested supply temperature is already at or above available primary supply minus 1°C. This is anti-windup, not deliberate suppression of a colder secondary room. Existing warm-secondary-only primary-protection reduction remains. Primary fallback demand now considers the colder of both rooms and can recover a negative offset promptly instead of climbing one step per command window.

When required room inputs are invalid/stale, a valid fresh primary actuator reading permits releasing a negative offset to zero (the configured native heating curve), with Normal DHW restored. No room temperature is invented or reused for forecasting. Unknown/stale actuator readings do not authorise a guessed primary write. Zero offset is a native-curve fallback, not a guarantee of room temperature; existing native curve settings still matter.

The differential room response now scales against the learned mean heating power of qualifying heating windows rather than saturating at 0.5 kW. Existing learning is retained, using nominal compressor capacity as the provisional reference for older records until new windows update it. This remains a proxy response model, not a measured hydraulic or shunt model. Existing temperature targets, forecast horizon and pricing objective are preserved.

Update in Marketplace, restart HA and refresh the dashboard; no helper setup or learning reset is required.

## Explicit primary/secondary actuator roles — v0.27.1

The C1 target is the primary degree-minute/compressor-control reference. C2's target regulates its ECS mixing valve; it does not directly drive degree minutes. Secondary heat extraction can still lower actual primary supply and therefore affect degree minutes indirectly. This was already the basis of the joint planner; it is now centralised in a named primary-circuit transition shared with the legacy offset model, exposed in diagnostics, and covered by regression tests. The model equation, comfort constraints, C2 room feedback, warm-secondary-only suppression and cloud-write limits are preserved. No new shunt/flow model is claimed. See [hydraulic control roles and verification](docs/hydraulic-control.md).

## Full-trajectory price timing comparisons — v0.27.0

The planner now explicitly challenges its selected schedule with coupled edits that reduce demand during expensive periods and increase demand in cheaper periods, before or after them. It also tests earlier offset changes to account for degree-minute stop/start lag and repairs demand blocks across the horizon. Every alternative is replayed through the same native-response, room-temperature, DHW, capacity and price model. Commands remain on the existing 16-minute timeline; edits preserve locked periods and DHW choices, and native DHW reserve rules still apply during replay.

The comparison uses multiple starting schedules and accepts only an improvement in the existing constrained objective. Actual comfort violations and morning DHW shortfalls retain priority; within those constraints, electricity, endpoint reserves and the finite uncertainty-buffer cost determine the choice. No new objective weights or relaxed temperature limits are introduced. This is a bounded search, not a proof of the global optimum.

CPU work is bounded by at most 256 additional full replays and the shared planning deadline. Beam search reserves time for this comparison; cancellation remains shared. Diagnostics include the initial simulation state, tested replay count, before/after costs and constraint scores, accepted improvements, and examples of cheaper alternatives rejected by the objective. A budget-limited result retains the best completely evaluated plan.

Update in Marketplace, restart Home Assistant and refresh the dashboard. Existing learning, configured limits and cloud-write restrictions are preserved. No setup or model reset is required.

## Finite uncertainty-buffer cost — v0.26.1

The planner previously ranked even tiny differences in uncertainty-buffer exposure ahead of any electricity saving. A live case selected 27.33 SEK over a 21.94 SEK candidate despite both respecting the configured limits and DHW deadline. Buffer exposure now has a finite cost of 100 SEK per squared degree-hour, used consistently in beam pruning, rollout comparison and final selection. A 0.05°C residual buffer intrusion lasting one hour costs 0.25 SEK after the existing 0.02°C deadband. Actual configured temperature-limit violations and morning DHW shortfalls retain priority over cost. Diagnostics expose the uncertainty cost separately; this is a tunable engineering valuation, not a guarantee against forecast error.

Update in Marketplace and restart HA; existing settings and cloud-write limits are preserved.

## Airflow/evaporator frequency envelope — v0.26.0

The compressor forecast now uses the simple relationship `f_limit ≈ k × airflow × (incoming air − evaporator limit)`. One coefficient is fitted from sustained high-demand space heating with BT16 near the owner's assumed −16.5°C floor. This is an empirical estimate, not a verified universal F750 firmware rule. Calibrated estimates use a 0.5°C floor margin and a 5% frequency margin, capped by the reported native maximum.

Calibration requires ten minutes of stable frequency, airflow and incoming-air temperature with unsatisfied heating demand and stable BT16 near the floor. DHW, defrost, stale/duplicate readings, gaps and unstable operation are excluded. The integration can initialise from up to 48 hours of HA Recorder history without extra NIBE requests. Qualified observations and a sustained-operation fallback survive restarts.

Before calibration is available, forecasts use a clearly labelled provisional observed-operation cap instead of assuming sustained 120 Hz. Sustained observations are conservative evidence of attainable operation, not proof of the true maximum. Prediction details show the cap and whether it is calibrated; diagnostics expose the coefficient, observations and assumptions. Current airflow/incoming-air temperature are held constant through each forecast and refreshed on subsequent plans; humidity and refrigerant conditions can still change achievable output.

Available space-heat capacity and DHW frequency are reduced consistently with the cap. The original reported-frequency basis of the heat proxy is retained, preventing an artificial increase in heat per Hz. No compressor-speed, ventilation or protection settings are written. Update in Marketplace, restart HA and refresh the dashboard; no calibration switch, model reset or separate service is needed.

## Cost-first feasible planning — v0.25.0

Earlier scoring could choose a higher electricity bill because weighted temperature preferences and an endpoint target of 20°C outweighed cost. The planner now protects configured limits, the morning DHW goal and its explicit temperature uncertainty margin first, then compares electricity cost plus necessary endpoint reserve. Preferred temperature, movement and diagnostic penalties are tie-breakers; they cannot buy extra expensive heating inside the protected band. Endpoint valuation no longer assumes the house must finish at 20°C or DHW at its preferred full target.

The search also tests removing the next 30/60/120 minutes of heating while retaining the rest of a complete candidate plan. This catches local timing improvements that all-day deferral templates miss. These tests run before the broad beam search and share its existing computation budget. Native write timing and DHW safety remain unchanged.

Effective flow/heat calibration can now use qualified stable part-load space heating, instead of only near-maximum-frequency observations. It requires at least 15 minutes of uninterrupted fresh measurements with stable flow, frequency, room temperature and requested setting. DHW, gaps and changing settings reset/exclude those windows. This remains a frequency-based proxy; it does not establish metered output or guaranteed savings. It learns automatically without a model reset.

Update in Marketplace, restart Home Assistant and refresh the dashboard. Configured bounds, learned state, write reservations and chart features are preserved. Diagnostics expose comfort-risk and morning-shortfall scores separately from economic cost and tie-break penalties.

## Proportional schedule colouring — v0.24.1

Price bars now show heating/DHW/inline activity only for the corresponding simulated part of each interval. A 16-minute DHW charge spanning three quarters no longer colours three full bars: a 45-second fragment covers 5% of its bar, the full quarter is filled, and a final 15 seconds covers 1.7%. Tiny fragments are not enlarged to a minimum colour width. Tap/hover inspection reports the modelled activity durations; zooming preserves their positions.

New forecast activity timing is retained with as-issued power history. Older records without precise timing retain coarse quarter-hour colouring, labelled “Quarter-hour estimate” in their tooltips. Times describe predicted production at the model's internal resolution, not measured future operation or merely permission to charge. Control cadence, 16-minute command blocks, write limits and quarter-hour power/cost values are unchanged. Update in Marketplace, restart HA and refresh the dashboard.

## Full known-price horizon — v0.24.0

Price-aware room preferences now consider every available forecast interval, up to 24 hours. The eight-hour cutoff is removed. The search also constructs explicit alternatives that defer space heating until a later cheaper window, plus alternatives that supply only a comfort bridge before that window. Both an early meaningful price drop and the cheapest later two-hour window are considered, including opportunities beyond twelve hours.

Every complete alternative uses the same native simulation, DHW reserve policy, comfort constraints and cost objective. Waiting is chosen only when it wins that comparison; cold rooms or limited later capacity can still require earlier heating. This is a bounded search, not a proof of a global optimum or measured savings. Actual heat-output prediction remains an installation-dependent uncertainty.

The chart's default −12/+12-hour view is unchanged. Full-horizon decisions and candidate times/costs are available in integration diagnostics. The calculation budget, cloud-write gates and native protections are unchanged. Update in Marketplace, restart HA and refresh the browser; no model reset is needed.

## Room response and plan continuity — v0.23.0

The predictor learns how the two measured rooms diverge during heating and coasting, so an accurate indoor average cannot hide faster cooling upstairs. This is a bounded differential correction to the shared house model, not an independently identified two-zone hydraulic model. It learns from valid 30-minute windows; existing learned coefficients remain usable immediately.

Delayed heat estimates now survive short restarts and reading gaps with passive decay instead of being reset to zero. Compressor start learning uses close, stable off-to-heating brackets or the actual native setting when available, excluding DHW transitions and widely spaced starts. Legacy unvalidated start-threshold averages return to the −60 degree-minute prior until a fresh setting/bracket is available; other learned state is retained.

The previous plan is re-simulated as a candidate against current readings, prices and weather. Continuing it competes with changing strategy; it is not blindly held. A continuous price preference replaces the strategic room target's abrupt median-price switch. Comfort, native protections, DHW reserves and cloud-write gates remain authoritative. This improves prediction and decision consistency; it does not promise zero heating in every expensive interval.

## Interactive charts — v0.22.0

Prices & schedule and Outdoor forecast support zoom buttons, earlier/later navigation, horizontal drag and two-finger pinch. Tap or hover to inspect interval values; keyboard arrows inspect points and +/− zoom. Reset restores each chart's full default time window. Ctrl/Command + wheel zooms without intercepting normal scrolling.

Open **Data & labels** to choose visible series and point labels. Price, predicted/observed power, schedule colours and inline highlighting can be selected separately. Display preferences are saved in this browser; zoom/pan and inspection survive live HA updates. These controls only change the visualisation and do not change heat-pump settings. Zooming uses available data; it does not fetch additional history.

## Peak planning improvement — v0.21.1

The planner now compares complete price-aware coasting/recovery schedules with its beam search. This fixes a case where the search discarded a cheaper, comfortable way through the afternoon price peak before its delayed benefit became visible. Increasing calculation time alone did not recover it. All candidates use the same native-response model, comfort constraints, DHW protections and cloud-write gates. Diagnostics include the full forecast and candidate comparisons. No configuration reset or larger calculation budget is needed.

## Joint adaptive control — v0.21

The controller now plans **heating offsets and DHW settings together**, simulating the commands it can actually apply. This replaces the earlier ideal heat schedule followed by a separate offset translation.

- Optimises using published prices, hourly weather, stored warmth, observed heat response, degree minutes and compressor capacity. An 18°C minimum creates real flexibility; 20°C is a preference rather than a mandatory horizon-end target.
- Calibrates attainable supply from observed heating operation. An unreachable primary flow-temperature request is not assumed to create more heat at a saturated compressor.
- Plans Normal/Economy with native DHW thresholds and learned usage. It can make a limited reserve charge, pause while a later charge remains restartable, then finish for the daily 06:00 full-charge objective.
- Learns from measured heating/cooling and hot-water windows, with explicit coverage and uncertainty. Rejects discontinuities and prevents controller-induced stops from being learned as native full-tank stops.
- Models held settings until the next permitted cloud update. Unchanged settings do not consume a new write interval. Existing limits remain: at most three setting attempts per rolling 15 minutes, with normal batches at least 902 seconds apart and durable reservations before calls.
- Uses shorter available price/weather horizons when tomorrow is unpublished. On slower hardware, a reduced-search continuation completes the horizon instead of repeatedly abandoning a heavy search.

The Smart Control card shows the actual decision/fallback reason, comfort bounds and preferred temperature, actual → selected offset, next permitted update and DHW permission. An archived forecast is clearly marked inactive while the controller is paused or using temperature-control fallback.

The agreed room rule remains: **C1 supply shortfall can restrict C2 only when C2's room is warmer than C1**. The dependency is internal, not a separate dashboard topic. Native NIBE protections, actual compressor/inline-heater operation, defrost and hygiene remain pump-owned.

[Review findings, new model, validation and limitations](docs/joint-control.md)

## Data and configuration

The controller uses the owner's established room sources (`sensor.ovanvaning_temperature`, `sensor.nedervaning_temperature`), `vp_*` myUplink entities and `sensor.nordpool_kwh_se3_sek_3_10_025`. The circuit diagram's sensor discovery remains automatic. Other installations currently need equivalent backend source names; configurable source mapping is not included.

Use an hourly HA weather entity, preferably SMHI. Configure weather and indoor/DHW bounds through the integration's options. Saving reloads the integration automatically. A lower minimum permits coasting; fallback temperature control uses the configured preferred temperature and Normal DHW.

The 06:00 objective is a best-effort reserve policy in HA's local timezone. Normal permits charging but cannot force a native start above its threshold, create unavailable capacity or recover instantly after a large unexpected draw. A predicted shortfall is shown. After a measured morning completion, subsequent normal draw-off does not falsely restart a missed-morning recovery.

No dedicated F750 meter is assumed. Electrical power uses the owner's compressor frequency/BT12 formula plus reported inline power. Thermal output, COP, forecast cost and the ordinary-thermostat comparison are estimates; neither metered COP nor proven bill savings are claimed.

## Cards and history

The light, portrait-friendly combined circuit diagram includes positional temperatures, operation animations, Q/P, estimated COP and shower minutes.

Prices & schedule spans the past 12 hours and next 12 hours, with 15-minute power estimates and orange predicted inline-heater markers. The daily cost card compares Smart Control with the fixed heating curve through midnight. Recorded predictions stay as issued.

- [Electricity history and comparison basis](docs/electricity-history.md)
- [Sensor discovery](docs/discovery.md) and [manual-based schematic](docs/schematic.md)
- [Heat calculations](docs/heat-calculations.md) and [shower estimates](docs/shower-time.md)
- [Controller and migration](docs/live-control.md)

## Older YAML/card installations

Disable the old Smart thermostat, Set target temp and DHW Optimization automations. Remove the old `nibe_f750_trial.yaml` package and any explicit include of that file. Replace the old Dashboard-category installation with this Integration-category repository, restart HA, add the integration and refresh the browser. The integration refuses competing writes while the old script-specific service remains loaded. Existing card types remain valid.

## Development

`npm run build` generates both identical bundled frontends. `npm run check` verifies them. Run `python -m http.server 8080` for `/demo/` and `/demo/smart.html`; browser checks use Playwright and `npm test`.

Python tests cover the native response, joint scenarios, learning quality, command timing, morning reserve/DST, recovery, accounting, source parsing and archived policy regressions. The archived package tests require Jinja2/PyYAML. CI runs these checks plus Home Assistant hassfest.

Validation uses deterministic HA-shaped fixtures and browsers; operation on the owner's HA instance has not been verified remotely. Independent community project; not affiliated with NIBE/myUplink. MIT licensed.
