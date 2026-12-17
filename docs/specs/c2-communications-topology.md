# C2 Communications Topology and Production Order Delivery Contract

- **Phase**: Phase 123
- **Remediation**: `REM-036` (`docs/remediation-backlog.md`, Block 13)
- **Status**: Implemented and verified (Phase 123)
- **Checkpoint compatibility**: Preserves `_CHECKPOINT_VERSION == 119`; upgrades `comms_engine` and `order_propagation` from `LEGACY_CLONE` to `TYPED_ATOMIC`.

---

## 1. Purpose and Scope

Prior to Phase 123, catalog communications definitions (`data/comms/*.yaml` and `data/eras/*/comms/*.yaml`) and standalone C2 engines (`CommunicationsEngine`, `OrderPropagationEngine`, `CourierEngine`, `VisualSignalEngine`) existed without a production-loaded, unit-bound communications topology:

1. `ScenarioLoader._create_loaders()` did not load `data/comms/*.yaml` or era-specific `data/eras/*/comms/*.yaml`, and constructed `CommunicationsEngine(bus, c2_rng)` with an empty `CommEquipmentLoader`, no `los_engine`, no registered units, and no links/nets/relays.
2. `BattleManager._propagate_ooda_decision()` constructed a self-to-self order `Order(issuer_id=unit_id, recipient_id=unit_id)` evaluated at `(sender_position, sender_position)` (0 m separation).
3. `BattleManager._compute_c2_effectiveness()` swallowed exceptions when no runtime failure handler was bound and returned `1.0`; even when registered units had zero connectivity, `CommunicationsEngine.compute_c2_effectiveness()` clamped the result up to `min_effectiveness` (`0.3`), preventing the `c2_eff < c2_min` friction gate from triggering.
4. `comms_engine` and `order_propagation` used `LEGACY_CLONE` checkpointing without atomic roster/topology/in-flight-order cross-validation, and `CommunicationsEngine.get_state()` omitted `_network_loads`.
5. `SimulationEngine` never advanced `comms_engine.update(dt)` or synchronized destroyed HQ/relay status with live comms topology.

This specification defines the strict schema, loader preflight, physical/doctrinal routing and order-delivery model, production battle/engine wiring, event/recorder exposure, and v119 `TYPED_ATOMIC` persistence contract closing `REM-036`.

---

## 2. Authoritative Military Doctrine and Mathematical Model Basis

### 2.1 Tier 1 — Primary Doctrinal and Standards Sources

| Source | Authority / Date | Scope & Sections Applied | Modeling Implication |
|---|---|---|---|
| **FM 6-02**, *Signal Support to Operations* | HQ Department of the Army, 13 Sep 2019 (Army Publishing Directorate) | Tactical radio net hierarchy (Command, Operations/Fires, Sustainment/ALMR nets), TOC/CP command-post hubs, Signal Retransmission (RETRANS) teams, EMCON/COMSEC integration | Scenario topology models explicit sides, roles (`hq`, `relay`, `subordinate`), commanding `hq_id` pointers, named tactical nets (`command`, `operations`, `fires`, `sustainment`, `data_link`), and explicit HQ→relay→subordinate routing graphs. |
| **ATP 6-02.53**, *Techniques for Tactical Radios and Retransmission* | HQ Department of the Army, 31 Jul 2025 (superseding Feb 2020 / Jan 2016) | VHF-FM LOS planning ranges (SINCGARS AN/PRC-119 manpack HI 5–10 km, vehicular PA 10–40 km), HF skywave BLOS (2–30 MHz), UHF SATCOM BLOS, SINCGARS FHSS (~100 hops/s) electronic protection, RETRANS multi-hop range extension and additive hop latency, EMCON/COMSEC/interception discipline | Grounded `data/comms/sincgars_vhf.yaml` (`8000 m` LOS), `harris_hf.yaml` (`300 km` BLOS), `satcom_uhf.yaml` (BLOS), EMCON emission gating (`RADIATE` / `MINIMIZE` / `SILENT`), FHSS `jam_resistance`, multi-hop relay routing with additive latency, and RF interception exposure scaled by EMCON state. |
| **TM 11-5820-890-10-1**, *Operator's Manual for SINCGARS Ground Combat Net Radio* | Department of the Army | AN/PRC-119 VHF-FM 30–87.975 MHz operating parameters (8 km nominal HI manpack range, 16 kbps data rate) | Validates `sincgars_vhf` catalog parameters (`max_range_m: 8000.0`, `bandwidth_bps: 16000.0`, `requires_los: true`). |
| **FM 6-0**, *Commander and Staff Organization and Operations* | HQ Department of the Army, 16 May 2022 | Order types (`OPORD`, `FRAGO`, `WARNO`), message precedence (`ROUTINE`, `PRIORITY`, `IMMEDIATE`, `FLASH`), subordinate receipt/acknowledgement (*ROGER* / ACK) closing the command feedback loop | Order propagation distinguishes order types, precedence multipliers, echelon planning time, forward receipt (`OrderReceivedEvent`), and explicit return-path acknowledgement (`OrderAcknowledgedEvent`) respecting return-link bidirectionality and recipient EMCON. |
| **JP 6-0**, *Joint Communications System* | Joint Chiefs of Staff, 4 Dec 2023 (prior baseline 10 Jun 2015, Change 1 4 Oct 2019) | Joint PACE communications, Link 16 (TDMA UHF 960–1215 MHz, LOS-bounded, jam-resistant), Link 11 (HF/UHF BLOS), era/joint interoperability | Grounds `link16` (`requires_los: true`, `jam_resistance: 0.85`), `link11` (`requires_los: false`), and era `data_links`/`space`/`ew` capability gating. |
| **ITU-R Recommendation P.526-15**, *Propagation by diffraction* | International Telecommunication Union, Oct 2019 | Section 4.1 single knife-edge Fresnel-Kirchhoff diffraction parameter $\nu = h \sqrt{\frac{2(d_1+d_2)}{\lambda d_1 d_2}}$; at grazing incidence ($\nu = 0$), field amplitude ratio $E/E_0 = 0.5$ and power ratio $P/P_0 = 0.25$ (-6 dB) | Grounds the terrain-obstructed LOS diffraction multiplier (`0.25`) for LOS-dependent VHF/UHF/Link 16 channels while keeping HF skywave, SATCOM, VLF/ELF, wire, and messenger exempt from terrain LOS masking. |

### 2.2 Tier 2 — Mathematical, EW, and Stochastic Models

| Source | Citation | Equations & Assumptions Applied |
|---|---|---|
| **Adamy (2001)** & **Poisel (2011)** | D. Adamy, *EW 101: A First Course in Electronic Warfare* (Artech House, 2001); R. A. Poisel, *Modern Communications Jamming Principles and Techniques*, 2nd ed. (Artech House, 2011) | Spread-spectrum processing gain $G_p = W_{\text{spread}}/R_{\text{info}}$ mitigates jamming-to-signal ratio ($J/S$). Effective link jamming factor at endpoint position $x$ for band $b$ is $f_{\text{jam}}(x) = \min_{z \in Z_b, \|x - c_z\| \le R_z} \bigl(1 - s_z (1 - r_{\text{jam}})\bigr)$, where $s_z \in (0, 1]$ is jammer strength and $r_{\text{jam}} \in [0, 1]$ is equipment `jam_resistance`. Because a jammer primarily degrades the **receiver** (and may disrupt the transmitter), per-hop jamming is evaluated as $\min(f_{\text{jam}}(x_{\text{tx}}), f_{\text{jam}}(x_{\text{rx}}))$. Non-RF wire/messenger links are immune to RF jamming. |
| **Ross (2014)** | S. M. Ross, *Introduction to Probability Models*, 11th ed. (Academic Press, 2014) | Series-system reliability and independent Bernoulli hop trials along an operational relay route $P = (v_0 \xrightarrow{e_1} v_1 \xrightarrow{e_2} \dots \xrightarrow{e_k} v_k)$: end-to-end delivery reliability $R(P) = \prod_{i=1}^k p_i$, additive transmission latency $L(P) = \sum_{i=1}^k \tau_i$, and route selection maximizes $R(P)$ (equivalent to shortest-path on non-negative edge weights $w_i = -\ln p_i$) with deterministic lexical tie-breaking by `(hop_count, route_unit_ids, link_ids)`. End-to-end RF interception probability is $1 - \prod_{i=1}^k (1 - q_i)$ with per-hop $q_i = \text{clamp}(\text{intercept\_risk}_i \cdot f_{\text{emcon\_intercept}}(\text{tx}_i), 0, 1)$. |

### 2.3 Equations, Units, and Boundary Conditions

- **Spatial coordinates**: ENU meters (`Position(easting, northing, altitude)`). Distance $d = \sqrt{\Delta x^2 + \Delta y^2 + \Delta z^2}$ in meters.
- **Range degradation** (meters): $f_{\text{range}}(d, d_{\max}) = 1$ for $d \le 0.8 d_{\max}$; linear roll-off $1 - \frac{d - 0.8 d_{\max}}{0.2 d_{\max}}$ for $0.8 d_{\max} < d \le d_{\max}$; $0$ for $d > d_{\max}$.
- **EMCON factors**:
  - Emission transmission multiplier $f_{\text{emcon}}$: `SILENT` blocks emitting RF types (`RADIO_VHF`, `RADIO_HF`, `RADIO_UHF`, `DATA_LINK`, `SATELLITE`) to `0.0` while permitting `WIRE`, `MESSENGER`, `VLF`, `ELF`; `MINIMIZE` scales `RADIO_VHF`/`RADIO_HF`/`RADIO_UHF` by `0.5`; `RADIATE` is `1.0`.
  - Interception exposure multiplier $f_{\text{emcon\_intercept}}$: `RADIATE -> 1.0`, `MINIMIZE -> 0.5`, `SILENT -> 0.0` (non-RF physical couriers use `CourierEngine`'s route-based interception risk).
- **Per-hop reliability** $p_i \in [0, 1]$:
  $$p_i = \operatorname{clamp}_{[0,1]}\!\Bigl(r_{\text{base}, i} \cdot f_{\text{env}} \cdot f_{\text{range}}(d_i, d_{\max, i}) \cdot f_{\text{emcon}} \cdot \min(f_{\text{jam}}(x_{\text{tx}}), f_{\text{jam}}(x_{\text{rx}})) \cdot f_{\text{los}} \cdot f_{\text{cong}} \cdot f_{\text{satcom}} \cdot f_{\text{em}}\Bigr)$$
  where $r_{\text{base}, i} = \text{link.reliability}$ if overridden (bounded $\le \text{equip.base\_reliability}$), else $\text{equip.base\_reliability}$; $d_{\max, i} = \text{link.max\_range\_m}$ if overridden (bounded $\le \text{equip.max\_range\_m}$), else $\text{equip.max\_range\_m}$.
- **Per-hop latency** $\tau_i \ge 0$ (seconds):
  - For RF / wire / data-link / SATCOM / VLF / ELF: $\tau_i = \bigl(\tau_{\text{base}, i} + \frac{B_{\text{msg}}}{\text{bandwidth\_bps}}\bigr) \cdot m_{\text{cong\_lat}}$ where $B_{\text{msg}} = 2000$ bits for tactical orders and $256$ bits for acknowledgements.
  - For `MESSENGER`: delegates to bound `CourierEngine` (when `courier_type` is configured) or `VisualSignalEngine` (when `signal_type` is configured), or defaults to $d_i / v_{\text{messenger}}$.
- **Order propagation delay** (seconds):
  $$\tau_{\text{total}} = \tau_{\text{plan}}(\text{echelon}, \text{order\_type}, \text{priority}, \text{staff\_eff}) \cdot \operatorname{LogNormal}(0, \sigma) + L(P)$$
  where $\sigma$ is scaled by C2 friction ($1 - \text{c2\_effectiveness}$) in production battle OODA propagation.
- **Misinterpretation probability**:
  $$P_{\text{mis}} = \max\!\bigl(0.1 p_0,\; p_0 (1 + (1 - e_{\text{staff}}))(1 + (1 - R(P)))\bigr)$$
  using the real end-to-end route quality $R(P)$ (clamped to $[0, 1]$) rather than static equipment `base_reliability`.
- **Acknowledgement**:
  - When `require_acknowledgement` is enabled and forward delivery succeeds, a return-path acknowledgement ($B_{\text{ack}} = 256$ bits) traverses `recipient_id -> ... -> issuer_id` over operational links respecting `link.bidirectional`, recipient EMCON, jamming, LOS, and range.
  - A failed return ACK does not un-deliver the forward order, but records `acknowledged = False`, marks `degraded = True`, and publishes `CommsLostEvent` with cause `"ack_unidirectional"`, `"ack_emcon_silent"`, `"ack_no_route"`, or `"ack_reliability_failure"`. A successful ACK publishes `OrderAcknowledgedEvent`.
- **Assumptions & Limitations**:
  - Knife-edge diffraction uses a single binary LOS-obstructed `-6 dB` (`0.25`) factor rather than multi-edge Fresnel profile integration.
  - RF interception is modeled as a per-hop Bernoulli SIGINT exposure event (`CommsInterceptedEvent`) without automatically feeding intercepted tracks into `FogOfWarManager.share_cop()` (see Section 6 Non-Goals).
  - Jamming zones are static scenario-declared or API-applied circular ENU zones rather than dynamically moving mobile jammer emitters coupled from `ew_engine`.

---

## 3. Typed Scenario Communications Topology Schema and Preflight Contract

### 3.1 Strict Pydantic Models (`stochastic_warfare/simulation/scenario_config.py`)

All configuration models use `ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, frozen=True)` (with clean numeric coercion disabled for booleans and NaN/Inf rejected):

- `CommUnitAssignmentConfig`:
  - `unit_id: str` (non-empty trimmed)
  - `side: str` (non-empty trimmed)
  - `role: Literal["hq", "relay", "subordinate"] = "subordinate"`
  - `hq_id: str | None = None` (non-empty trimmed if present; `hq_id != unit_id`; required non-`None` whenever `role != "hq"`)
  - `equipment_ids: list[str]` (non-empty unique trimmed catalog `comm_id`s)
  - `emcon_state: Literal["RADIATE", "MINIMIZE", "SILENT"] = "RADIATE"`
  - `courier_type: Literal["MOUNTED_ADC", "GALLOPER", "FOOT_MESSENGER", "DRUM_BUGLE"] | None = None`
  - `signal_type: Literal["BANNER", "HORN", "RUNNER", "FIRE_BEACON"] | None = None`
  - Rejects specifying both `courier_type` and `signal_type` on one assignment.
- `CommLinkConfig`:
  - `link_id: str` (unique non-empty trimmed)
  - `side: str` (non-empty trimmed)
  - `from_unit_id: str`, `to_unit_id: str` (non-empty trimmed, `from_unit_id != to_unit_id`)
  - `equipment_id: str` (non-empty trimmed)
  - `bidirectional: bool = True`
  - `operational: bool = True`
  - `max_range_m: float | None = None` (if set: finite `> 0`)
  - `latency_s: float | None = None` (if set: finite `>= 0`)
  - `reliability: float | None = None` (if set: finite in `(0.0, 1.0]`)
- `CommNetConfig`:
  - `net_id: str` (unique non-empty trimmed)
  - `side: str` (non-empty trimmed)
  - `net_type: Literal["command", "operations", "fires", "sustainment", "data_link"] = "command"`
  - `equipment_id: str` (non-empty trimmed)
  - `hq_unit_id: str` (non-empty trimmed)
  - `member_unit_ids: list[str]` (non-empty unique trimmed; cannot contain `hq_unit_id`)
  - `bidirectional: bool = True`
- `CommJammingZoneConfig`:
  - `zone_id: str` (unique non-empty trimmed)
  - `center: list[float]` (length 2 or 3, finite ENU meters)
  - `radius_m: float` (finite `> 0`)
  - `band: Literal["RADIO_VHF", "RADIO_HF", "RADIO_UHF", "DATA_LINK", "SATELLITE", "VLF", "ELF"]` (non-RF `WIRE`/`MESSENGER` jamming rejected)
  - `strength: float` (finite in `(0.0, 1.0]`)
- `CommunicationsScenarioConfig`:
  - `enabled: bool = False`
  - `enable_multi_hop: bool = True`
  - `max_relay_hops: int = 5` (strict int in `[1, 16]`)
  - `enable_network_degradation: bool = False`
  - `env_factor: float = 1.0` (finite in `[0.0, 1.0]`)
  - `require_acknowledgement: bool = True`
  - `allow_interception: bool = True`
  - `unit_assignments: list[CommUnitAssignmentConfig] = []`
  - `links: list[CommLinkConfig] = []`
  - `nets: list[CommNetConfig] = []`
  - `jamming_zones: list[CommJammingZoneConfig] = []`
- `CampaignScenarioConfig.communications: CommunicationsScenarioConfig = Field(default_factory=CommunicationsScenarioConfig)` (default disabled so all 52 shipped scenarios remain valid and unchanged). Root-level misspelled keys (`comms`, `comms_config`, `communication`, `c2_comms`, etc.) are rejected explicitly.

### 3.2 Fail-Closed Loader Preflight (`ScenarioLoader`)

Before constructing or mutating runtime state:

1. Load base catalog `data/comms/*.yaml` plus era-specific `data/eras/{era}/comms/*.yaml` into `CommEquipmentLoader` (rejecting malformed YAML, invalid `comm_type`, or duplicate `comm_id`).
2. Validate every `unit_assignment`, `link`, `net`, and `jamming_zone` whenever declared (even if `enabled=False`, so typos and illegal references never pass silently):
   - Every `unit_id` must exist in the scenario's initial roster and its `side` must match the unit's actual side (`ScenarioReferenceError` on missing or wrong-owner unit).
   - Every `hq_id` must refer to a registered `role == "hq"` unit on the same side with an acyclic HQ chain.
   - Every `equipment_id` must exist in the loaded era communications catalog (`ScenarioReferenceError` on unknown equipment).
   - **Era capability gates**:
     - `CommType.DATA_LINK` equipment or `net_type == "data_link"` is rejected when `not era_config.feature_enabled("data_links")`.
     - `CommType.SATELLITE` equipment is rejected when `not era_config.feature_enabled("space")`.
     - `jamming_zones` are rejected when `not era_config.feature_enabled("ew")`.
   - **Era messenger bindings**: `courier_type` requires `CommType.MESSENGER` equipment and `era == "napoleonic"` (the only era instantiating `CourierEngine`); `signal_type` requires `CommType.MESSENGER` equipment and `era == "ancient_medieval"` (the only era instantiating `VisualSignalEngine`). Non-RF jamming bands (`WIRE`, `MESSENGER`) are rejected at both schema and checkpoint-staging boundaries.
   - **Impossible and duplicate link checks**:
     - Reject self-links (`from_unit_id == to_unit_id`), cross-side/wrong-owner endpoints, duplicate `link_id`, duplicate semantic edges across explicit `links` and net-expanded links, and endpoints that do not both carry `link.equipment_id`.
     - Reject `link.max_range_m > equip.max_range_m`, `link.reliability > equip.base_reliability`, and `link.latency_s < equip.base_latency_s`.
     - For `net_type == "data_link"`, require `equip.comm_type_enum == CommType.DATA_LINK`.
3. Only when `config.communications.enabled` is `True`: populate `CommunicationsEngine` with `topology_enabled=True`, unit bindings, explicit + net-expanded links, nets, jamming zones, `los_engine`, and era `courier_engine`/`visual_signals_engine`. When `enabled=False`, `CommunicationsEngine` stays `topology_enabled=False` with an empty live topology (verified disabled control).

---

## 4. Production Runtime Wiring and Observable Outcomes

### 4.1 `BattleManager._compute_c2_effectiveness` (`stochastic_warfare/simulation/battle.py`)

- When `comms.topology_enabled` is `True` and `comms.has_side_topology(side)` is `True`:
  - Uses active friendly unit positions (`ctx.active_units(side)`).
  - Computes real route reliability from the unit's assigned `hq_id` to `unit_id` (or for an HQ, mean best route reliability to its active assigned subordinates) across operational nodes and operational links.
  - Returns **`0.0`** (NOT `1.0`, NOT clamped up to `min_effectiveness`) when the unit is unassigned on an enabled side, its HQ is destroyed/inactive, or no operational route exists (disconnected, out of range, EMCON SILENT, 100% jammed, or destroyed relay/link).
  - Never swallows exceptions when `failure_handler is None` or in `STRICT` mode; only explicit `RuntimeExecutionMode.DEGRADED` suppresses exceptions into typed `SuppressedRuntimeFailure` evidence (and falls back conservatively to `0.0` when `topology_enabled` is `True`).

### 4.2 `BattleManager._propagate_ooda_decision` (`stochastic_warfare/simulation/battle.py`)

- Executes when `comms_engine.topology_enabled and comms_engine.has_side_topology(side)` OR `calibration.get("enable_c2_friction", False)`.
- When `comms_engine.topology_enabled` and `comms_engine.has_side_topology(side)`:
  - Eliminates the self-to-self `(sender_position, sender_position)` 0 m shortcut!
  - Resolves real endpoints from the live topology:
    - Subordinate/relay with `hq_id`: issues `Order(issuer_id=hq_id, recipient_id=unit_id, ...)` using live active positions `(active_positions[hq_id], active_positions[unit_id])` and the unit's actual registered OODA `echelon_level`.
    - Destroyed/inactive HQ: fails immediately with `cause="hq_destroyed"`, publishes `CommsLostEvent` + `OrderFailedEvent`, records failed order in `OrderPropagationEngine`, and returns `PropagationResult(success=False, ...)`.
    - Top-level HQ (`role == "hq"`, `hq_id is None`): issues orders down to each active assigned subordinate in canonical sorted order; returns failure if all subordinates are unreachable, or aggregate propagation result if at least one subordinate receives its order.
    - Unassigned unit on a topology-enabled side: fails with `cause="unassigned_unit"`, publishes `CommsLostEvent` + `OrderFailedEvent`, and returns `PropagationResult(success=False, ...)`.
  - Routes through `OrderPropagationEngine.propagate_topology_order(...)` -> `CommunicationsEngine.send_topology_message(...)`, executing real multi-hop routing, jamming/EMCON/LOS/range/era physics, interception (`CommsInterceptedEvent`), misinterpretation, acknowledgement (`OrderAcknowledgedEvent`), and order lifecycle tracking.
  - Returned `PropagationResult` drives `DefaultBattleOODAExecutor`: failed propagation skips `decision_engine.decide(...)`; positive delay queues a deferred decision; misinterpretation applies its tactical effect.

### 4.3 `SimulationEngine` Tick Hook (`stochastic_warfare/simulation/engine.py`)

- In `_update_environment(dt)`: when `ctx.comms_engine is not None`, synchronizes unit operational statuses via `ctx.comms_engine.sync_unit_statuses(ctx.all_units(), timestamp=clock.current_time)` (when `topology_enabled`) and advances `ctx.comms_engine.update(dt)` (subject to runtime execution policy failure handling).
- After active battle ticks in `_step_tick` (before step 5a): when `ctx.comms_engine.topology_enabled` is `True`, runs `ctx.comms_engine.sync_unit_statuses(ctx.all_units(), timestamp=timestamp)` so any HQ or relay destroyed during combat immediately marks its node non-operational and publishes `CommsLostEvent(cause="node_destroyed")` on that exact tick, then advances matured in-flight order records via `ctx.order_propagation.advance_in_flight(elapsed_s=float(clock.elapsed.total_seconds()), timestamp=timestamp, active_unit_ids=active_ids)` before checkpointing.
- Published `OrderAcknowledgedEvent.route` and `OrderFailedEvent.route` store JSON-native `list[str]` sequences so live `SimulationRecorder` event payloads match JSON-restored checkpoints identically.

### 4.4 Deterministic RNG & Ordering

- All stochastic communications, interception, acknowledgement, courier, visual-signal, and order-propagation draws consume `RNGManager.get_stream(ModuleId.C2)`.
- Zero Python `random`, zero global `np.random`, zero wall-clock timestamps inside simulation routing (logical `clock.current_time` and `clock.elapsed` only).
- All graph searches, subordinate order dispatch, status synchronization, and checkpoint serialization iterate in canonical sorted key order (`unit_id`, `link_id`, `net_id`, `order_id`).

---

## 5. State Persistence and v119 `TYPED_ATOMIC` Checkpoint Contract

- `_CHECKPOINT_VERSION` remains **`119`**.
- `context_checkpoint.py`: `comms_engine` and `order_propagation` move from `_LEGACY_CONTEXT_CHECKPOINT_OWNER_NAMES` to `_TYPED_CONTEXT_CHECKPOINT_OWNER_NAMES` (`CheckpointOwnerDisposition.TYPED_ATOMIC`).
- `CommunicationsEngine`: implements `get_state()`, `stage_state(state, *, expected_unit_sides=..., era_config=...) -> CommunicationsRestorePlan`, `commit_state(plan)`, and `set_state(state)`.
  - Persists complete mutable state: `topology_enabled`, `enable_multi_hop`, `max_relay_hops`, `enable_network_degradation`, `require_acknowledgement`, `allow_interception`, `units`, `links`, `nets`, `jamming_zones`, `network_loads`, `env_factor`, `satcom_reliability_factor`.
  - Atomically validates exact key topology, strict non-bool types, finite bounds, unit membership/side matching against restored roster, HQ role/side/acyclicity, catalog equipment existence and era gates, link endpoints/ownership/equipment/hardware bounds/uniqueness, net consistency, and owner-bound `CommunicationsRestorePlan`.
- `OrderPropagationEngine`: implements `get_state()`, `stage_state(state, *, expected_unit_ids=..., expected_unit_sides=..., expected_link_ids=..., expected_elapsed_s=...) -> OrderPropagationRestorePlan`, `commit_state(plan)`, and `set_state(state)`.
  - Persists `delay_sigma`, `base_misinterpretation`, `order_sequence`, and canonical tracked `orders` records (including in-flight, received, acknowledged, and failed orders with exact routes, link IDs, latencies, interception/acknowledgement flags, and failure causes).
  - Atomically cross-validates every order's `issuer_id`, `recipient_id`, `route`, `link_ids`, timestamps (`issued_time_s <= expected_elapsed_s`), status invariants, and owner-bound `OrderPropagationRestorePlan`.
- `runtime_context.py`: stages `comms_engine` and `order_propagation` BEFORE any live mutation or RNG commit; rolls back atomically on any corrupt/tampered/cross-owner-mismatched state.
- `aggregation_state.py`: keeps `comms_engine` and adds `order_propagation` in `EMPTY_ONLY_AGGREGATION_OWNER_NAMES` so aggregation fails closed atomically whenever live unit-bound comms topology (`units`/`links`/`nets`/`jamming_zones`) or tracked `orders` state is populated.

---

## 6. Non-Goals and Explicit Boundaries

- **Fog-of-War COP / track sharing**: `FogOfWarManager.share_cop()` and `_data_link_networks` / `_unit_networks` are NOT populated by Phase 123; the explicit fail-closed guard at `stochastic_warfare/detection/fog_of_war.py:5127-5134` remains intact so COP state is never silently dropped.
- **Shipped scenario YAML**: The 52 shipped scenarios keep default `communications.enabled = False` so existing scenario baselines remain unchanged.
- **Dynamic EW jammer coupling**: `ew_engine` mobile jammers are not automatically rewritten into `comms_engine` jamming zones in Phase 123; jamming is declared via `communications.jamming_zones` or `comms_engine.apply_jamming(...)`.

---

## 7. Completion Evidence Matrix & Verification Plan

| Stage | Planned Production Evidence |
|---|---|
| `D` (Declared) | Strict Pydantic topology models in `scenario_config.py`; strict `CommEquipmentDefinition` / `CommLink` / `CommNet` / `OrderPropagationRecord` / event dataclasses. |
| `L` (Loaded) | `ScenarioLoader` loads base + era `data/comms` catalogs, preflights topology/ownership/hardware bounds/era gates (`data_links`, `space`, `ew`), and binds `CommunicationsEngine` + `OrderPropagationEngine` + `los_engine` + era `courier_engine`/`visual_signals_engine`. |
| `W` (Wired) | Production `SimulationRuntimeFactory -> SimulationEngine -> BattleManager` consumes live topology in `_compute_c2_effectiveness`, `_propagate_ooda_decision`, and `_update_environment` / post-battle status sync. |
| `E` (Enabled) | Paired `communications.enabled=True` vs `enabled=False` production controls; era-forbidden `data_links` rejection; invalid/duplicate/wrong-owner/impossible link rejection. |
| `X` (Exercised) | Realistic production scenarios with HQ → relay → subordinate links, jamming zones, EMCON states, terrain LOS, era courier/visual signals, and destroyed HQ/relay links. |
| `O` (Outcome-affecting) | Controlled observable differences in `c2_effectiveness`, `SituationAssessment`, `OrderIssuedEvent`/`OrderReceivedEvent`/`OrderAcknowledgedEvent`/`OrderFailedEvent`/`CommsLostEvent`/`CommsInterceptedEvent`/`MultiHopMessageEvent`, `DecisionMadeEvent`, deferred OODA delays, and combat decisions across enabled/disabled, connected/disconnected, degraded/jammed, EMCON, and destroyed-HQ/relay controls. |
| `P` (Persisted / Exposed) | Exact `SimulationRecorder` & API event/snapshot serialization, deterministic `ModuleId.C2` RNG replay, fresh & in-place v119 `TYPED_ATOMIC` byte checkpoint/restore continuation, atomic corruption rollback, and fail-closed aggregation rejection. |
