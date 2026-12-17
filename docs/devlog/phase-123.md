# Phase 123: Production C2 Communications Topology (REM-036)

- **Status**: Complete (implemented and verified on share worktree starting from `2a7fbe8`; shared registry landing updates listed for coordinator)
- **Remediation closed**: REM-036 (`docs/remediation-backlog.md`, Block 13)
- **Specification**: [c2-communications-topology.md](../specs/c2-communications-topology.md)
- **Checkpoint format**: v119 preserved (`_CHECKPOINT_VERSION == 119`; `comms_engine` and `order_propagation` upgraded from `LEGACY_CLONE` to `TYPED_ATOMIC`)

---

## 1. Objective and Contract

Prior to Phase 123, catalog communications definitions (`data/comms/*.yaml`: 8 equipment files, plus `data/eras/{ww2,ww1,napoleonic,ancient_medieval}/comms/*.yaml`: 8 era equipment files) and standalone C2 engines (`CommunicationsEngine`, `OrderPropagationEngine`, `CourierEngine`, `VisualSignalEngine`) had no production-loaded, unit-bound communications topology:

1. `ScenarioLoader._create_loaders()` did not load `data/comms/*.yaml` or era-specific comms YAML, and constructed `CommunicationsEngine(bus, c2_rng)` with an empty equipment loader, no `los_engine`, no unit assignments, and no links/nets/relays.
2. `BattleManager._propagate_ooda_decision()` sent a self-to-self order `Order(issuer_id=unit_id, recipient_id=unit_id)` evaluated at `(sender_position, sender_position)` (0 m separation).
3. `BattleManager._compute_c2_effectiveness()` swallowed exceptions when no failure handler was bound and returned `1.0`, while `CommunicationsEngine.compute_c2_effectiveness()` clamped disconnected units up to `min_effectiveness` (`0.3`), preventing the friction gate (`c2_eff < c2_min`) from triggering.
4. `SimulationEngine` never advanced `comms_engine.update(dt)`, never synchronized destroyed HQ/relay unit status into the comms topology, and never matured in-flight order propagation records.
5. `comms_engine` and `order_propagation` relied on `LEGACY_CLONE` checkpointing without atomic roster/link/order cross-validation, and `CommunicationsEngine.get_state()` omitted `_network_loads`.

Phase 123 closes `REM-036` with the following contract (detailed in [c2-communications-topology.md](../specs/c2-communications-topology.md)):

- **Strict typed scenario topology schema (`scenario_config.py`)**: Frozen Pydantic v2 models (`CommUnitAssignmentConfig`, `CommLinkConfig`, `CommNetConfig`, `CommJammingZoneConfig`, `CommunicationsScenarioConfig`) with `extra="forbid"`, `allow_inf_nan=False`, strict non-boolean numerics, misspelled root-key rejection, and default `enabled=False` so all 52 shipped scenarios remain valid and unchanged.
- **Fail-closed loader preflight (`scenario_loader.py`)**: Loads base + era `data/comms` catalogs via `CommEquipmentLoader.load_for_era()` and validates all declared unit assignments, HQ pointers/acyclicity, equipment IDs, owner sides, era feature gates (`data_links`, `space`, `ew`), hardware range/reliability/latency bounds, messenger bindings (`courier_type` / `signal_type`), and duplicate/self/cross-side links BEFORE runtime construction. Wires `los_engine`, `courier_engine`, `visual_signals_engine`, net-expanded links, and `HierarchyTree` alignment into `CommunicationsEngine`.
- **Doctrinal & physical routing and order delivery (`communications.py`, `orders/propagation.py`, `courier.py`, `visual_signals.py`, `battle.py`, `engine.py`)**:
  - Eliminates the 0 m self-to-self shortcut whenever `communications.enabled=True` for a unit's side; dispatches real HQ -> relay* -> subordinate orders using active ENU positions and the commander's registered OODA `echelon_level`.
  - Evaluates deterministic Dijkstra maximum-reliability routing (`-ln p_i`, lexical tie-breaking, only `relay`/`hq` intermediate forwarding), ITU-R P.526-15 `-6 dB` (`0.25`) LOS diffraction for LOS-dependent channels, receiver+transmitter RF jamming (`min(f_jam(tx), f_jam(rx))`), EMCON emission/interception scaling (`RADIATE` / `MINIMIZE` / `SILENT`), era courier/visual-signal routing, return-path acknowledgement (`OrderAcknowledgedEvent`), RF interception (`CommsInterceptedEvent`), and explicit order failure (`OrderFailedEvent` + `CommsLostEvent`).
  - Returns genuine `0.0` `c2_effectiveness` when disconnected, out of range, EMCON `SILENT`, 100% jammed, or missing a destroyed HQ/relay/link (no artificial `0.3` floor, and zero exception swallowing when `failure_handler is None` or in `STRICT` mode).
  - Synchronizes destroyed HQ/relay status, decays network loads via `comms_engine.update(dt)`, and matures in-flight `OrderPropagationRecord`s via `order_propagation.advance_in_flight(...)` on each logical engine tick.
- **v119 `TYPED_ATOMIC` persistence (`context_checkpoint.py`, `runtime_context.py`, `aggregation_state.py`)**: Preserves `_CHECKPOINT_VERSION == 119`; upgrades `comms_engine` and `order_propagation` to `TYPED_ATOMIC` with owner-bound `CommunicationsRestorePlan` and `OrderPropagationRestorePlan` staging, roster/side/equipment/era/link/chronology cross-validation before RNG commit, atomic rollback on corruption, and fail-closed aggregation rejection for populated comms or order-propagation state. Keeps `fog_of_war.py`'s explicit `REM-036` COP/data-link fail-closed guard intact (COP track sharing is an explicit non-goal).

---

## 2. Authoritative Military Doctrine and Mathematical Basis

Full equations, parameter bounds, and assumptions are documented in [c2-communications-topology.md §2](../specs/c2-communications-topology.md#2-authoritative-military-doctrine-and-mathematical-model-basis).

### Tier 1 — Doctrinal and Standards Sources
- **FM 6-02**, *Signal Support to Operations* (HQ Department of the Army, 13 Sep 2019): Tactical radio net hierarchy (Command, Operations/Fires, Sustainment nets), TOC/CP HQ hubs, Signal Retransmission (RETRANS) teams, EMCON/COMSEC integration.
- **ATP 6-02.53**, *Techniques for Tactical Radios and Retransmission* (HQ Department of the Army, 31 Jul 2025): VHF-FM LOS planning ranges (SINCGARS AN/PRC-119 manpack 5–10 km), HF skywave BLOS (2–30 MHz), UHF SATCOM BLOS, FHSS electronic protection, multi-hop RETRANS latency/reliability, EMCON/interception discipline.
- **TM 11-5820-890-10-1**, *Operator's Manual for SINCGARS Ground Combat Net Radio* (Department of the Army): AN/PRC-119 VHF-FM 30–87.975 MHz parameters (`8000 m` nominal HI manpack range, `16000 bps`).
- **FM 6-0**, *Commander and Staff Organization and Operations* (HQ Department of the Army, 16 May 2022): Order types (`OPORD`, `FRAGO`, `WARNO`), precedence multipliers, subordinate receipt/acknowledgement (*ROGER* / ACK) feedback loop.
- **JP 6-0**, *Joint Communications System* (Joint Chiefs of Staff, 4 Dec 2023): Joint PACE comms, Link 16 (LOS TDMA UHF 960–1215 MHz), Link 11 (HF/UHF BLOS), era/joint capability gating.
- **ITU-R Recommendation P.526-15**, *Propagation by diffraction* (ITU, Oct 2019): Section 4.1 grazing single knife-edge diffraction (`E/E_0 = 0.5`, power ratio `P/P_0 = 0.25`, `-6 dB`) grounding the terrain-obstructed LOS multiplier while keeping HF skywave, SATCOM, VLF/ELF, wire, and messenger exempt.

### Tier 2 — Mathematical, EW, and Stochastic Models
- **Adamy (2001)**, *EW 101: A First Course in Electronic Warfare* (Artech House) & **Poisel (2011)**, *Modern Communications Jamming Principles and Techniques*, 2nd ed. (Artech House): Spread-spectrum processing gain / `jam_resistance`, receiver-dominant + transmitter jamming attenuation `min(f_jam(tx), f_jam(rx))`, RF jamming immunity for non-RF wire/messenger channels.
- **Ross (2014)**, *Introduction to Probability Models*, 11th ed. (Academic Press): Independent Bernoulli hop trials and series-system route reliability `R(P) = prod(p_i)`, additive hop latency `L(P) = sum(tau_i)`, shortest-path maximization on `-ln(p_i)`, and end-to-end interception probability `1 - prod(1 - q_i)`.

---

## 3. Production Red-to-Green Evidence

### Before Phase 123 (`2a7fbe8` baseline)
- `ScenarioLoader` never instantiated `CommEquipmentLoader` or loaded `data/comms/*.yaml`; `ctx.comms_engine` had `0` equipment definitions, `0` registered units, `0` links, and `los_engine=None`.
- `BattleManager._propagate_ooda_decision()` constructed `Order(issuer_id=unit_id, recipient_id=unit_id)` at `(sender_position, sender_position)` (0 m), even when units were 10+ km apart or isolated from HQ.
- `BattleManager._compute_c2_effectiveness()` silently caught exceptions and returned `1.0` when `failure_handler is None`, and `CommunicationsEngine.compute_c2_effectiveness()` clamped `0.0` connectivity up to `min_effectiveness = 0.3`.
- `_checkpoint_owner_disposition("comms_engine")` and `_checkpoint_owner_disposition("order_propagation")` were both `CheckpointOwnerDisposition.LEGACY_CLONE`.

### After Phase 123
- Factory-built production sessions (`SimulationRuntimeFactory.prepare_config -> PreparedScenario.build -> RuntimeSession -> SimulationEngine`) load base + era comms catalogs, validate every assignment/link/net/jamming zone and era gate (`data_links`, `space`, `ew`) fail-closed before construction, and route OODA decisions across real HQ -> relay* -> subordinate paths:
  - **Enabled vs disabled control**: `communications.enabled=True` issues real HQ -> relay -> subordinate orders (`issuer_id != recipient_id`, `hop_count >= 1`), publishes `OrderIssuedEvent` / `MultiHopMessageEvent` / `OrderReceivedEvent` / `OrderAcknowledgedEvent`, and tracks records in `OrderPropagationEngine`; `communications.enabled=False` leaves `topology_enabled=False` with zero topology orders/links.
  - **Connected vs disconnected & out-of-range controls**: A connected 2-hop SINCGARS unit (`0 m -> 5 km relay -> 10 km sub`) achieves `c2_effectiveness > 0.5`, receives and acknowledges HQ orders, and emits `DecisionMadeEvent`; disconnecting the subordinate or moving it out of VHF range (`25 km`) drops `c2_effectiveness` to `0.0`, emits `CommsLostEvent` + `OrderFailedEvent`, blocks OODA decisions, and prevents unit movement/combat execution.
  - **Destroyed link / relay / HQ controls**: Destroying the relay-to-subordinate link (`destroy_link`), destroying the relay unit (`UnitStatus.DESTROYED` synced by `engine.py`), or destroying the HQ unit (`cause="hq_destroyed"`) immediately cuts `c2_effectiveness` to `0.0`, publishes `CommsLostEvent` + `OrderFailedEvent`, and halts further subordinate OODA decision completions.
  - **Degradation, jamming, EMCON, and interception**: Strong receiver-side RF jamming reduces `c2_effectiveness` and fails/degrades order delivery; EMCON `SILENT` blocks RF emissions (`cause="emcon_silent"`) with `0.0` interception; EMCON `RADIATE` on high-risk HF triggers `CommsInterceptedEvent`.
  - **Era capability gates & era messengers**: WW2 scenarios reject `link16`/`link11`/`fbcb2_data` (`data_links`), `satcom_uhf` (`space`), and `jamming_zones` (`ew`), while accepting `radio_scr300_ww2`; Napoleonic `mounted_courier` (`MOUNTED_ADC`) and Ancient `banner_signal` (`BANNER`) route through production `CourierEngine` and `VisualSignalEngine`.
  - **v119 `TYPED_ATOMIC` continuation & rollback**: Fresh and in-place restores with live in-flight orders, active `_network_loads`, EMCON changes, and destroyed alternate links match byte-for-byte immediately at `T` and match across every subsystem (`comms_engine`, `order_propagation`, `clock`, `rng`, `units`, `battle`, `fog_of_war`, `ooda_engine`, `recorder`) at `T + 15`; 16-case corruption matrix (including non-HQ `hq_id=None`, non-RF `WIRE` jamming band, and era-mismatched `courier_type`) rolls back live runtime state atomically with zero partial mutation.

---

## 4. Implementation Summary

### Files Modified / Added (18 files, strictly within Phase 123 ownership)

- **Production C2 engines (4)**:
  - `stochastic_warfare/c2/communications.py`: strict frozen `CommEquipmentDefinition`, `CommEquipmentLoader.load_for_era()`, `CommsInterceptedEvent`, `CommLink`, `CommNet`, `CommRouteHop`, `CommDeliveryResult`, `CommunicationsRestorePlan`, `configure_topology()`, `side_hq_ids()`, `set_link_operational()` / `destroy_link()` / `set_unit_operational()` (requiring explicit logical `timestamp`), `sync_unit_statuses()`, deterministic Dijkstra `find_best_route()`, receiver+transmitter jamming, ITU-R P.526 `0.25` LOS diffraction, EMCON transmission & interception scaling, era `CourierEngine`/`VisualSignalEngine` dispatch, `send_topology_message()`, `send_acknowledgement()`, topology-aware `compute_c2_effectiveness()` (returning real `0.0` with no artificial floor), and `TYPED_ATOMIC` `get_state()`/`stage_state()`/`commit_state()`/`set_state()` persisting `_network_loads`.
  - `stochastic_warfare/c2/orders/propagation.py`: `OrderAcknowledgedEvent` and `OrderFailedEvent` (with JSON-native `route: list[str]`), `OrderPropagationRecord`, `OrderPropagationRestorePlan`, enriched `PropagationResult` (preserving the 6 core fields first), `next_order_id()`, `propagate_topology_order()`, `advance_in_flight()`, and `TYPED_ATOMIC` `get_state()`/`stage_state()`/`commit_state()`/`set_state()` with roster/side/link/chronology cross-validation.
  - `stochastic_warfare/c2/courier.py` & `stochastic_warfare/c2/visual_signals.py`: deterministic sorted iteration/serialization and finite travel/received-time guards.
- **Production simulation boundary & checkpointing (7)**:
  - `stochastic_warfare/simulation/scenario_config.py`: strict frozen `CommUnitAssignmentConfig`, `CommLinkConfig`, `CommNetConfig`, `CommJammingZoneConfig`, `CommunicationsScenarioConfig`, `_looks_like_communications_key`, `CampaignScenarioConfig.communications` (default disabled), and side-reference checks.
  - `stochastic_warfare/simulation/scenario_loader.py`: base + era `CommEquipmentLoader.load_for_era()` loading, fail-closed `_validate_communications_topology()` preflight (roster, ownership, HQ acyclicity, era `data_links`/`space`/`ew` gates, hardware bounds, duplicate/self/cross-side links, messenger requirements), `CommunicationsEngine` wiring (`los_engine`, `courier_engine`, `visual_signals_engine`, net link expansion), and `HierarchyTree` alignment when `enable_command_hierarchy=True`.
  - `stochastic_warfare/simulation/battle.py`: scoped strictly to `_propagate_ooda_decision` and `_compute_c2_effectiveness` (real HQ -> relay* -> subordinate topology dispatch, zero exception swallowing when `failure_handler is None` or in `STRICT` mode, real `0.0` disconnected effectiveness, legacy `echelon_level=5` path preserved when topology is disabled).
  - `stochastic_warfare/simulation/engine.py`: post-battle `sync_unit_statuses` + `order_propagation.advance_in_flight(...)` before step 5a, and `_update_environment(dt)` `sync_unit_statuses` + `comms_engine.update(dt)` hook.
  - `stochastic_warfare/simulation/context_checkpoint.py`: moved `"comms_engine"` and `"order_propagation"` into `_TYPED_CONTEXT_CHECKPOINT_OWNER_NAMES` (preserving `_CHECKPOINT_VERSION == 119`).
  - `stochastic_warfare/simulation/runtime_context.py`: `comm_equipment_loader` context slot, capture preflight, and atomic pre-commit staging/cross-validation/commit for `comms_engine` and `order_propagation`.
  - `stochastic_warfare/simulation/aggregation_state.py`: moved `"order_propagation"` to `EMPTY_ONLY_AGGREGATION_OWNER_NAMES` (`("orders",)`) and expanded `"comms_engine"` populated keys to `("units", "links", "nets", "jamming_zones")` (approved in coordinator `#72`).
- **Tests (5)**:
  - Added `tests/unit/c2/test_c2_comms_topology.py` (21 test cases: strict schema validation including non-HQ `hq_id` requirement, catalog & all-5-era loading, multi-hop routing, unidirectional ACK degradation, receiver jamming, interception, Napoleonic `allow_interception=False` courier suppression, defensive non-HQ guard, era courier/visual signals, atomic restore plan rejection including non-RF jamming bands and era/engine-mismatched `courier_type`/`signal_type`).
  - Added `tests/integration/runtime/test_c2_comms_topology.py` (13 production-path test cases via `SimulationRuntimeFactory` / `SimulationEngine`: enabled vs disabled, connected vs disconnected/out-of-range, destroyed link/relay/HQ, jamming/EMCON/interception, WW2 era `data_links`/`space`/`ew` rejection + valid WW2 radio, unknown/wrong-owner/impossible-bound rejection, Napoleonic courier + `allow_interception=False` & Ancient visual-signal wiring, WW1/Napoleonic era-mismatched `courier_type`/`signal_type` rejection, recorder + `EventItem` API schema validation, deterministic `ModuleId.C2` RNG replay without touching `ModuleId.COMBAT`, strict non-swallowing error propagation, defensive `BattleManager` non-HQ guard).
  - Added `tests/integration/checkpoint/test_c2_comms_continuation.py` (19 test cases: v119 preservation & `TYPED_ATOMIC` dispositions, fresh & in-place continuation with in-flight orders / `_network_loads` / EMCON / destroyed link, 16-case atomic corruption rollback/retry matrix, fail-closed aggregation guard, intact `REM-036` FOW COP guard).
  - Updated `tests/unit/checkpoint/test_engine_registration.py` and `tests/unit/checkpoint/test_subsystem_state.py` to expect `TYPED_ATOMIC` dispositions for `comms_engine` and `order_propagation` (approved in coordinator `#72`).
- **Documentation (2)**:
  - Authored `docs/specs/c2-communications-topology.md`.
  - Authored `docs/devlog/phase-123.md`.

---

## 5. Scenario Evaluation Comparison (`$evaluate-scenarios`)

Five representative shipped scenarios (modern C2/FOW, urban CBRN/FOW, armored desert, maritime/air-ground, and infantry historical) were evaluated via `scripts/evaluate_scenarios.py --seed 42 --no-details` on clean baseline `2a7fbe8` (`/tmp/phase123-baseline/*.json`) and after Phase 123 (`/tmp/phase123-after/*.json`):

| Scenario | Ticks | Casualties | Engagements | Moved | Issues | Semantic Fields Checked | Delta vs `2a7fbe8` |
|---|---:|---:|---:|---:|---:|---:|---|
| `suwalki_gap` | 51 | 16 | 65 | 13/39 | 0 | 40 | **Exact match** (`UNCHANGED`) |
| `calibration_urban_cbrn` | 82 | 3 | 32 | 14/14 | 0 | 40 | **Exact match** (`UNCHANGED`) |
| `73_easting` | 360 | 1 | 0 | 21/71 | 0 | 40 | **Exact match** (`UNCHANGED`) |
| `taiwan_strait` | 49 | 11 | 24 | 14/32 | 0 | 40 | **Exact match** (`UNCHANGED`) |
| `falklands_goose_green` | 557 | 3 | 17 | 6/12 | 0 | 40 | **Exact match** (`UNCHANGED`) |

All 5 scenarios matched on 40/40 non-timing semantic fields with zero regressions and zero new issues.

---

## 6. Review Gates (`$simplify`, `$validate-conventions`, `$audit-determinism`, `$cross-doc-audit`)

- **`$simplify`**: Replaced a hot-loop `comms.get_state()["units"]` scan inside `battle.py:_propagate_ooda_decision` with a direct O(N) public query `CommunicationsEngine.side_hq_ids(side)`, moved `echelon_level` lookup strictly inside the `topology_active` branch so legacy disabled-topology runs incur zero overhead, and made `OrderAcknowledgedEvent.route` / `OrderFailedEvent.route` JSON-native `list[str]` to avoid live-vs-checkpoint container mismatch. Verdict: **CLEAN**.
- **`$validate-conventions`**: Static scan across all 11 touched production Python files verified zero Python `random`, zero global `np.random` / hidden generator construction, zero `print()`, zero `datetime.now()` in any new REM-036 methods (`set_link_operational`, `destroy_link`, `set_unit_operational` require explicit logical `timestamp: datetime`; legacy standalone `set_emcon`/`send_message`/`send_message_multi_hop` retain their pre-existing optional fallback while all production paths pass logical `clock.current_time`). `ruff check` passed with 0 issues across all 16 touched Python files; `tests/contracts/serialization/` and `tests/unit/core/test_rng_policy.py` passed cleanly. Verdict: **CLEAN**.
- **`$audit-determinism`**: Verified sole `ModuleId.C2` RNG authority (`test_recorder_api_schema_exposure_and_deterministic_c2_rng_replay` proves `ModuleId.COMBAT` stream state is untouched), canonical sorted iteration across graph search, subordinate dispatch, status sync, and serialization, and identical 343,220-byte serialized snapshots/normalized checkpoints across `PYTHONHASHSEED=1` vs `PYTHONHASHSEED=999` subprocess runs. Verdict: **DETERMINISTIC** across the entire C2/comms/order-propagation/RNG/clock/units/battle/FOW/recorder surface (and **CONDITIONALLY DETERMINISTIC** on raw `context.stratagem_engine` bytes solely due to pre-existing `uuid.uuid4()` plan IDs in untouched `stochastic_warfare/c2/ai/stratagems.py`, documented in Residual Limitations §9.2).
- **`$cross-doc-audit`**: Reconciled `docs/specs/c2-communications-topology.md` and `docs/devlog/phase-123.md` against source, tests, `scripts/validate_docs_links.py`, and `mkdocs build --strict`. Shared registry updates (`docs/remediation-backlog.md`, `docs/development-phases-block13.md`, `docs/devlog/index.md`, `mkdocs.yml`) are explicitly documented for coordinator landing per strict file ownership.

---

## 7. Completion Evidence Matrix

| Dimension | Status | Exact Verification Locator |
|---|:---:|---|
| `D` (Declared) | **Yes** | `stochastic_warfare/simulation/scenario_config.py` (`CommUnitAssignmentConfig`, `CommLinkConfig`, `CommNetConfig`, `CommJammingZoneConfig`, `CommunicationsScenarioConfig`, `CampaignScenarioConfig.communications`); `stochastic_warfare/c2/communications.py` (`CommEquipmentDefinition`, `CommLink`, `CommNet`, `CommsInterceptedEvent`, `CommunicationsRestorePlan`); `stochastic_warfare/c2/orders/propagation.py` (`OrderAcknowledgedEvent`, `OrderFailedEvent`, `OrderPropagationRecord`, `OrderPropagationRestorePlan`). |
| `L` (Loaded) | **Yes** | `stochastic_warfare/simulation/scenario_loader.py` (`CommEquipmentLoader.load_for_era()`, `_validate_communications_topology()` preflight, `CommunicationsEngine` / `los_engine` / `courier_engine` / `visual_signals_engine` / net-expansion wiring); verified by `scripts/validate_scenario_data.py` (52/52 scenarios, 8388/8388 units) and `tests/unit/c2/test_c2_comms_topology.py` + `TestEraGatesLoaderPreflightAndEraLinks` in `tests/integration/runtime/test_c2_comms_topology.py`. |
| `W` (Wired) | **Yes** | `stochastic_warfare/simulation/battle.py` (`_propagate_ooda_decision`, `_compute_c2_effectiveness`) -> `stochastic_warfare/c2/orders/propagation.py` (`propagate_topology_order`, `advance_in_flight`) -> `stochastic_warfare/c2/communications.py` (`send_topology_message`, `send_acknowledgement`, `compute_c2_effectiveness`) -> `stochastic_warfare/simulation/engine.py` (`_step_tick` post-battle sync/advance & `_update_environment` `update(dt)`) -> `runtime_context.py` & `context_checkpoint.py` (`TYPED_ATOMIC`). |
| `E` (Enabled/Disabled) | **Yes** | `test_enabled_vs_disabled_comms_topology_control`, `test_ww2_rejects_era_forbidden_data_links`, `test_ww2_rejects_satcom_and_ew_jamming_but_accepts_ww2_radio`, and `test_loader_rejects_unknown_equipment_wrong_owner_and_impossible_hardware_bounds` in `tests/integration/runtime/test_c2_comms_topology.py`. |
| `X` (Exercised) | **Yes** | `tests/integration/runtime/test_c2_comms_topology.py` (13 production-path tests through `SimulationRuntimeFactory -> SimulationEngine`) and `tests/integration/checkpoint/test_c2_comms_continuation.py` (19 production-path checkpoint/aggregation tests) with real catalog equipment, units, OODA, planning, battle ticks, era messengers, and recorder (zero mocks). |
| `O` (Observable Outcome) | **Yes** | `test_connected_vs_disconnected_and_out_of_range_outcome_differences`, `test_destroyed_link_relay_and_hq_controls_alter_outcomes`, `test_jamming_emcon_and_interception_controls`, `test_compute_c2_effectiveness_does_not_swallow_errors_without_degraded_handler`, and `test_battle_ooda_propagation_fails_closed_for_non_hq_without_hq_id` prove distinct `c2_effectiveness` (`>0.5` vs `0.0`), `OrderIssuedEvent`/`MultiHopMessageEvent`/`OrderReceivedEvent`/`OrderAcknowledgedEvent`/`OrderFailedEvent`/`CommsLostEvent`/`CommsInterceptedEvent`, OODA `DecisionMadeEvent`, and combat/movement outcome divergence. |
| `P` (Persisted / Exposed) | **Yes** | `test_recorder_api_schema_exposure_and_deterministic_c2_rng_replay` (recorder + `EventItem.model_validate` API schema + `ModuleId.C2` RNG replay), `test_v119_version_preserved_and_typed_atomic_dispositions`, `test_fresh_and_inplace_v119_continuation_with_in_flight_orders_is_byte_exact`, 16-case `test_corrupted_comms_or_propagation_checkpoint_rolls_back_atomically`, `test_aggregation_fails_closed_for_populated_comms_and_order_propagation_and_fow_cop_guard_intact`, and `PYTHONHASHSEED=1` vs `999` exact replay. |

---

## 8. Exact Verification Commands, Results, and Exclusions

All commands executed in the prepared `.venv` with `uv run --no-sync`:

1. `uv run --no-sync pytest tests/unit/c2/ tests/unit/checkpoint/ tests/integration/c2/ tests/integration/runtime/test_c2_comms_topology.py tests/integration/runtime/test_deferred_ooda.py tests/integration/runtime/test_execution_policy.py tests/integration/runtime/test_runtime_failure_boundaries.py tests/integration/checkpoint/test_c2_comms_continuation.py tests/integration/checkpoint/test_fog_of_war_deception_continuation.py tests/integration/checkpoint/test_aggregation_roundtrip.py tests/integration/checkpoint/test_era_contract.py tests/unit/simulation/test_napoleonic_engine_extensions.py tests/unit/simulation/test_ancient_medieval_engine_extensions.py tests/contracts/serialization/ tests/unit/core/test_rng_policy.py -q --tb=short -o addopts=`
   -> **1984 passed, 1 warning in 401.44s (0:06:41)** (0 failed, 0 skipped; warning is pre-existing `datetime.utcnow()` in untouched `stochastic_warfare/c2/planning/process.py:505`).
2. `uv run --no-sync ruff check stochastic_warfare/c2/communications.py stochastic_warfare/c2/courier.py stochastic_warfare/c2/visual_signals.py stochastic_warfare/c2/orders/propagation.py stochastic_warfare/simulation/scenario_config.py stochastic_warfare/simulation/scenario_loader.py stochastic_warfare/simulation/battle.py stochastic_warfare/simulation/engine.py stochastic_warfare/simulation/runtime_context.py stochastic_warfare/simulation/context_checkpoint.py stochastic_warfare/simulation/aggregation_state.py tests/unit/c2/test_c2_comms_topology.py tests/unit/checkpoint/test_engine_registration.py tests/unit/checkpoint/test_subsystem_state.py tests/integration/runtime/test_c2_comms_topology.py tests/integration/checkpoint/test_c2_comms_continuation.py`
   -> **All checks passed!** (exit 0).
3. `uv run --no-sync python scripts/validate_scenario_data.py`
   -> **PASSED** (`51` sensors, `184` units, `442/442` registry keys, `11` constellations, `3` ASAT weapons, `52` scenarios, `8388/8388` initial units, `1128/1128` overrides, `0` historical-claim deficits, `0` errors, `0` warnings).
4. `uv run --no-sync python scripts/validate_test_evidence.py`
   -> **exit 0** (`587` annotated definitions, `511` annotation scopes, `157` `behavioral_oracle`, `376` `structural_only`).
5. `PYTHONHASHSEED=1` vs `PYTHONHASHSEED=999` subprocess deterministic replay of a live topology-enabled session (`test_c2_comms_continuation` fixture, seed `123701`, EMCON mutation + link destruction + 15 post-split ticks)
   -> **EXACT MATCH (343,220 bytes)**.
6. `scripts/evaluate_scenarios.py --seed 42 --no-details` across `suwalki_gap`, `calibration_urban_cbrn`, `73_easting`, `taiwan_strait`, `falklands_goose_green`
   -> **5/5 OK, 40/40 non-timing semantic fields exact match vs `2a7fbe8` baseline**.
7. `uv run --no-sync python scripts/validate_docs_links.py`
   -> **exit 0** (re-verified after authoring `docs/devlog/phase-123.md`).
8. `uv run --no-sync mkdocs build --strict --site-dir /tmp/phase123-docs-site`
   -> **exit 0** (re-verified after authoring `docs/devlog/phase-123.md`).
9. `git diff --check 2a7fbe8..HEAD`
   -> **exit 0**.

**Explicit Exclusions**: Full disjoint repository pytest partitions (`standard`/`api`/`e2e`/`slow-only`/`benchmark-only`/`slow-benchmark`), `terrain`, `benchmark-policy`, frontend `npm` checks, longer catalog scenarios (`korean_peninsula`, `gulf_war_ew_1991`), and Monte Carlo studies were not run in this worker slice.

---

## 9. Residual Limitations

1. **Fog-of-War COP / data-link track sharing remains explicitly out of scope**: Phase 123 wires data-link hardware (`link16`, `link11`, `fbcb2_data`) and era `data_links` gating through `CommunicationsEngine` for C2 order delivery without populating `FogOfWarManager._data_link_networks` or `_unit_networks`. The explicit fail-closed guard at `stochastic_warfare/detection/fog_of_war.py:5127-5134` remains intact so COP state is never silently dropped.
2. **Pre-existing non-deterministic `uuid.uuid4()` in `StratagemEngine`**: Untouched `stochastic_warfare/c2/ai/stratagems.py` generates `stratagem_id` via `uuid.uuid4()`, requiring `stratagem_engine` plan-key normalization when comparing raw multi-tick checkpoints after new stratagems activate (while raw checkpoint bytes at restore tick `T` and every other subsystem including `comms_engine`, `order_propagation`, `rng`, `clock`, `units`, `battle`, `fog_of_war`, `ooda_engine`, and `recorder` match byte-for-byte unmodified).
3. **Static declared jamming zones vs dynamic `ew_engine` emitters**: Jamming zones are authored via `communications.jamming_zones` or applied via `comms_engine.apply_jamming(...)` rather than dynamically projecting moving `ew_engine` jammers into comms jamming zones.
4. **Shipped scenario YAMLs retain default `communications.enabled = False`**: All 52 shipped scenarios keep default disabled communications topology to preserve historical/calibration scenario baselines; authoring per-scenario communications topologies on shipped campaign YAMLs is future scenario-design work.

---

## Postmortem

### Verdict
- **Scope**: On target — all 7 Phase 123 / `REM-036` requirements delivered strictly within assigned file ownership; `_CHECKPOINT_VERSION` preserved at `119`; zero edits to forbidden or shared registry files.
- **Quality**: High — strict Pydantic v2 topology schema, complete fail-closed loader preflight (roster, ownership, hardware bounds, era gates), sourced doctrinal/math physics (FM 6-02 / ATP 6-02.53 / TM 11-5820-890-10-1 / FM 6-0 / JP 6-0 / ITU-R P.526-15 / Adamy / Poisel / Ross), owner-bound `TYPED_ATOMIC` staging/commit with 16-case rollback matrix, zero lint/data/evidence/docs defects.
- **Integration**: Fully proven through `SimulationRuntimeFactory -> PreparedScenario.build -> RuntimeSession -> SimulationEngine -> BattleManager -> OrderPropagationEngine -> CommunicationsEngine -> SimulationRecorder` with paired enabled/disabled, connected/disconnected, out-of-range, degraded/jammed, EMCON, interception, destroyed-link/relay/HQ, era-gate, and fresh/in-place v119 continuation controls.
- **New deficits surfaced (outside Phase 123 ownership)**:
  - Pre-existing `StratagemEngine` `uuid.uuid4()` plan IDs in `stochastic_warfare/c2/ai/stratagems.py` (previously noted in Phase 133 §8.3) remain the sole source of raw checkpoint-byte difference across post-restore stratagem activations.
  - Pre-existing `datetime.utcnow()` deprecation warning in `stochastic_warfare/c2/planning/process.py:505`.
- **Action items for coordinator landing** (shared registry files intentionally untouched by worker):
  1. `docs/remediation-backlog.md`: update `REM-036` summary row and `## REM-036` section to **Closed** in Phase 123 (`D=Yes, L=Yes, W=Yes, E=Yes, X=Yes, O=Yes, P=Yes`) linking `[Phase 123 postmortem](devlog/phase-123.md#postmortem)`.
  2. `docs/development-phases-block13.md`: update `## Phase 123 - Production C2 Communications Topology` status from **Not started** to **Complete** (`REM-036` closed).
  3. `docs/devlog/index.md`: add Phase 123 entry linking `[phase-123.md](phase-123.md)`.
  4. `mkdocs.yml`: add `- C2 Communications Topology: specs/c2-communications-topology.md` under Specs navigation (if desired alongside `specs/fog-of-war-contact-continuation.md`).

### What Went Well
- Discovering all 8 era-specific comms YAML files under `data/eras/{ww2,ww1,napoleonic,ancient_medieval}/comms/` upfront allowed `CommEquipmentLoader.load_for_era()` to serve modern and all four historical eras uniformly through one strict validation boundary.
- Keeping `PropagationResult`'s original 6 positional fields first and appending topology metadata fields with defaults preserved 100% compatibility with `battle_checkpoint_executor.py` and all pre-existing C2 unit tests.
- Running `test_fog_of_war_deception_continuation.py` alongside C2 tests caught the subtle legacy `echelon_level=5` contract immediately before closing out.

### Surprises and Course Corrections
- **JSON-native event routes**: Live `SimulationRecorder` uses `dataclasses.asdict(event)`, which preserved Python `tuple` for `OrderFailedEvent.route` / `OrderAcknowledgedEvent.route` whereas JSON checkpoint restore decoded arrays as `list`. Switching those event fields to `list[str]` made live and restored recorder payloads match byte-for-byte.
- **Legacy `echelon_level=5` for disabled-topology C2 friction**: Phase 133 deception tests run with `communications.enabled=False`, `enable_c2_friction=True`, and `EchelonLevel.BATTALION (6)` on OODA; keeping `echelon_level=5` on the legacy disabled-topology path while honoring the registered echelon on `topology_active=True` kept all 29 Phase 133 tests green without weakening topology-enabled echelon fidelity.
- **Truthy `MagicMock` guard**: Legacy `test_order_propagation.py` passes a `MagicMock` comms engine; checking `isinstance(comms, CommunicationsEngine) and comms.topology_enabled` avoided false-positive topology routing on mock fixtures.
- **Aggregation state boundary**: Moving `"order_propagation"` to `EMPTY_ONLY_AGGREGATION_OWNER_NAMES` and expanding `"comms_engine"` populated keys to `("units", "links", "nets", "jamming_zones")` (coordinator-approved `#72`) ensured aggregation fails closed whenever live C2 topology or tracked orders exist.

### Guardrails for Future Phases
- Do not populate `FogOfWarManager._data_link_networks` / `_unit_networks` without upgrading `fog_of_war.py:5127-5134` to atomic v119+ persistence and adding fresh/in-place COP continuation tests.
- Keep `OrderAcknowledgedEvent` / `OrderFailedEvent` and any future C2 event dataclass fields JSON-native (`list`, `dict`, `str`, `int`, `float`, `bool`, `None`) so `SimulationRecorder` live state and JSON-restored state stay byte-identical.
- Always pass logical `clock.current_time` into `set_link_operational`, `destroy_link`, `set_unit_operational`, `set_emcon`, and `send_topology_message`.
