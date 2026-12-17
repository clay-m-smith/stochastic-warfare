# Scheduled CBRN and Nuclear Action Execution

**Status:** Specification for Phase 124 / REM-037

**Owner:** REM-037

## Purpose and scope

Phase 124 replaces the untyped `CampaignScenarioConfig.cbrn_config: dict[str, Any] | None`
dictionary and unwired nuclear sub-engine with one strict, typed, fail-closed
production path:

`scenario YAML or typed CampaignScenarioConfig -> CBRNScenarioConfig ->
CBRNCatalog & ScenarioLoader preflight -> SimulationEngine tick hook ->
CBRNEngine scheduled action & environmental lifecycle -> live Unit personnel /
status / equipment + delivery inventory + contamination / dispersal / dosage /
nuclear state -> EventBus / SimulationRecorder / API / v119 TYPED_ATOMIC checkpoint`

Supported capabilities:

1. Strict typed declaration of CBRN runtime settings, delivery assets bound to
   real live units and exact Phase 109 `WeaponAttachment` instances with finite
   special-munitions inventory, and canonically ordered scheduled actions across
   two discriminated action families:
   - `agent_release` (chemical, biological, or radiological catalog agent); and
   - `nuclear_detonation` (catalog nuclear warhead with yield, burst mode, and
     National Command Authority authorization).
2. Complete preflight validation in `ScenarioLoader` before runtime publication
   or `ModuleId.CBRN` RNG draw, rejecting unsupported eras, missing/invalid
   owners, incompatible or inoperable delivery launchers, invalid payload/agent
   or warhead declarations, out-of-bounds or out-of-range targets, invalid
   timing, or missing/insufficient release authorization.
3. Exact-once per-tick execution of due scheduled actions from
   `SimulationEngine._update_environment()` with atomic inventory debit,
   environment/detonation effect application, authoritative `unit.personnel` /
   `UnitStatus` / electronic-equipment mutation, and typed lifecycle events.
4. `TYPED_ATOMIC` (`get_state` / `stage_state` / `commit_state`) checkpointing
   for `cbrn_engine` inside checkpoint format `119` (no version bump), with
   cross-owner validation against the staged roster, attachments, elapsed clock,
   and inventory conservation invariants.

## Military and mathematical basis

All physical scaling, toxicological dose-response, protective posture, and
release-authority rules are grounded in authoritative Tier 1 references:

- **Tier 1 — Nuclear weapons effects:** Samuel Glasstone and Philip J. Dolan,
  *The Effects of Nuclear Weapons*, 3rd ed. (U.S. Department of Defense and
  U.S. Energy Research and Development Administration, 1977):
  - **Blast overpressure (Ch. III, §§3.60–3.73, Figs. 3.73a–3.73b; Ch. VI):**
    Hopkinson-Cranz cube-root scaling $Z = R / W^{1/3}$ (m/kt$^{1/3}$) with
    inverse-square shock regime $\Delta P = K \cdot Z^{-2}$.
    - Surface burst ($K_{\text{surface}} = 9.5\times 10^5\text{ psi}\cdot\text{m}^2/\text{kt}^{2/3}$):
      for 1 kt produces 12 psi at 281 m (reference ~275 m), 5 psi at 436 m
      (reference ~455 m), and 2 psi at 689 m (reference ~715 m).
    - Airburst Mach-stem enhancement ($K_{\text{airburst}} = 2.4\times 10^6\text{ psi}\cdot\text{m}^2/\text{kt}^{2/3}$):
      for 1 kt produces 12 psi at 447 m, 5 psi at 693 m (reference ~700–750 m),
      and 2 psi at 1095 m.
    - Personnel blast thresholds: $\ge 12\text{ psi}$ lethal zone,
      $5\text{–}12\text{ psi}$ severe injury/mixed lethal zone,
      $2\text{–}5\text{ psi}$ light damage/injury zone.
  - **Thermal radiation fluence (Ch. VII, §§7.88–7.102, Fig. 7.101; Ch. XII, Table 12.65):**
    $Q = \eta W \cdot 4.184\times 10^{12} / (4\pi R^2 \cdot 41868)\text{ cal/cm}^2$,
    with clear-air thermal partition $\eta = 0.35$ for airburst and
    $\eta = 0.23$ for surface burst (~2/3 transmission due to ground/dust
    obscuration, §7.102). Burn thresholds: $\ge 12\text{ cal/cm}^2$ lethal,
    $6\text{–}12\text{ cal/cm}^2$ severe 3rd-degree burns,
    $3\text{–}6\text{ cal/cm}^2$ 2nd-degree burns. Clear-air upper bound is an
    explicit documented assumption (no slant visibility attenuation table).
  - **Prompt initial ionizing radiation (Ch. VIII, §§8.33–8.72; Ch. XII, §12.108):**
    $D(R, W) = D_0 (W / W_0) \exp(-R / \lambda) / R^2$ (rem) with
    $D_0 = 6.0\times 10^9\text{ rem}\cdot\text{m}^2/\text{kt}$ and composite
    sea-level air relaxation length $\lambda = 235.0\text{ m}$ (1 kt produces
    ~623 rem at 700 m and ~85 rem at 1000 m; 20 kt produces ~1700 rem at
    1000 m). Acute radiation thresholds: $\ge 600\text{ rem}$ (6 Gy) lethal,
    $200\text{–}600\text{ rem}$ (2–6 Gy) severe acute radiation sickness.
  - **Surface cratering & local fallout (Ch. VI, §§6.70–6.72; Ch. IX, §§9.16–9.22):**
    Ground bursts excavate an apparent crater $R_c = 12 W^{1/3}\text{ m}$
    (dry rock/hard soil scaling, depth $0.3 R_c$) and loft yield-proportional
    radioactive fallout debris ($50\text{ kg/kt}$ tracked as registered
    `nuclear_fallout` agent, `AgentCategory.NUCLEAR_FALLOUT`), whereas
    airbursts above fireball touch produce neither crater nor local fallout.
  - **Source-region EMP (Ch. XI, §§11.61–11.73):**
    Tactical surface/low-altitude source-region EMP envelope scales with
    $R_{\text{EMP}} = 5000 W^{1/3}\text{ m}$ and disables unhardened electronic
    equipment stochastically via `ModuleId.CBRN` RNG. High-altitude HEMP is
    explicitly out of scope.
- **Tier 1 — Atmospheric dispersal:** D. Bruce Turner,
  *Workbook of Atmospheric Dispersion Estimates* (U.S. EPA / PHS Publication
  999-AP-26, revised 1970):
  - Pasquill-Gifford stability classes A–F and power-law dispersion parameters
    $\sigma_y(x) = a x^b$, $\sigma_z(x) = c x^d$.
  - Instantaneous Gaussian puff with ground reflection (Turner 1970, Ch. 3):
    $$\chi(e, n, 0, t) = \frac{2 Q_T}{(2\pi)^{3/2}\sigma_x\sigma_y\sigma_z}
    \exp\left(-\frac{(e - e_c)^2 + (n - n_c)^2}{2\sigma_y^2}\right)
    \exp\left(-\frac{H^2}{2\sigma_z^2}\right)$$
    with virtual-source variance $\sigma_y^2 = \sigma_{y,0}^2 + \sigma_y(u t)^2$,
    $\sigma_z^2 = \sigma_{z,0}^2 + \sigma_z(u t)^2$, where $\sigma_{y,0} = R_0 / 2$
    comes from the delivery munition's dispersal radius (FM 3-11.4).
- **Tier 1 — Chemical, biological, radiological toxicity & MOPP doctrine:**
  - U.S. Army *FM 3-11 / JP 3-11 (Operations in CBRN Environments)*,
    *ATP 3-11.32 / MCWP 10-10E.8 (Multi-Service TTP for CBRN Protection)*,
    *FM 3-11.9 (Potential Military Chemical/Biological Agents and Compounds)*,
    and *NATO AMedP-8(C)*:
    - Chemical inhalation Ct probit $Y = a + b \ln(Ct)$, $P = \Phi(Y - 5)$,
      evaluated incrementally across ticks via the exact conditional hazard
      $p_{\text{step}} = (P(D_k) - P(D_{k-1})) / (1 - P(D_{k-1}))$ so cumulative
      casualty probability is invariant to tick duration.
    - Biological (`BIOLOGICAL`, e.g. `anthrax`) dose-response centered on
      catalog `ld50_mg` when `lct50_mg_min_m3 == 0`.
    - Radiological (`RADIOLOGICAL`, e.g. `cs137`, and `NUCLEAR_FALLOUT`) acute
      radiation accumulation in Gray (Gy) using EPA FGR-12 / Glasstone & Dolan
      Ch. XII dose-rate conversion and ARS probit ($\text{LD}_{50/60} = 4.5\text{ Gy}$,
      $\text{ID}_{50} = 2.0\text{ Gy}$, slope $b = 3.0$).
    - MOPP levels 0–4 protection factors, mobility/detection/fatigue penalties,
      and surprise detection-interval reaction semantics: a unit caught below
      MOPP-4 absorbs initial tick exposure at its pre-alarm MOPP level before
      `auto_mopp_response` raises surviving military units to MOPP-4 for
      subsequent ticks (units starting at MOPP-4 receive full protection from
      tick 1; `civilian_noncombatant` units lack military IPE and remain at
      MOPP-0).
- **Tier 1 — Command authorization & era gates:**
  - *JP 3-72 (Nuclear Operations)*: nuclear employment requires explicit
    `national_command_authority` release authorization; `theater_command` is
    insufficient and rejected fail-closed.
  - *JP 3-11 / FM 3-11*: chemical/biological/radiological release requires
    explicit `theater_command` or `national_command_authority` authorization.
  - Historical era capability gates:
    - Eras with `"cbrn"` in `EraConfig.disabled_modules` (`ancient_medieval`,
      `napoleonic`, `ww2`) reject `enable_cbrn=True` fail-closed.
    - Nuclear delivery assets and `nuclear_detonation` actions require
      `Era.MODERN`; non-modern eras (including `Era.WW1`, which permits
      chemical warfare) reject nuclear declarations fail-closed.
    - `Era.WW1` restricts `agent_release` actions to historically fielded WW1
      agent categories (`CHOKING`, `BLISTER`, `BLOOD`), rejecting post-WW1
      nerve, biological, radiological, and nuclear-fallout agents fail-closed.

## Typed configuration and preflight contract

`CampaignScenarioConfig.cbrn_config` is `CBRNScenarioConfig | None = None`.
Every nested model uses `extra="forbid"`, `frozen=True`, `allow_inf_nan=False`,
strict non-boolean integers/floats, and trimmed non-empty identifiers.

- `CBRNScenarioConfig`:
  - `enable_cbrn: bool = False`
  - `update_interval_s: float = 10.0` (`> 0`)
  - `auto_mopp_response: bool = True`
  - `default_mopp_level: int = 0` (`0..4`)
  - `fallback_wind_speed_mps: float = 2.0` (`>= 0`)
  - `fallback_wind_direction_rad: float = 0.0`
  - `fallback_cloud_cover: float = 0.5` (`0..1`)
  - `delivery_assets: list[CBRNDeliveryAssetConfig] = []`
  - `scheduled_actions: list[ScheduledCBRNActionConfig] = []`
- `CBRNDeliveryAssetConfig`: unique `asset_id`, exact `(owner_side, owner_unit_id,
  source_equipment_index, weapon_id)`, `delivery_method`, optional
  `delivery_profile_id`, `payload_kind`, `allowed_agent_ids` /
  `nuclear_weapon_id`, `rounds_available >= 1`, `reload_time_s >= 0`.
- `ScheduledCBRNActionConfig`: discriminated union on `action_type`
  (`agent_release` | `nuclear_detonation`), unique `action_id`, strictly
  increasing canonical order `(time_s, action_type, action_id)`, finite
  `0 <= time_s <= duration_hours * 3600`, ENU `target_position` within terrain
  bounds, finite payload/yield within catalog bounds, and required
  `CBRNAuthorizationConfig` (`authorized=True` required at preflight).

When `cbrn_config is None` or `cbrn_config.enable_cbrn is False`, schema
validation still runs strictly, no `CBRNEngine` is constructed, and zero draws
are taken from the `ModuleId.CBRN` RNG stream.

## Runtime execution, events, and persistence

On each tick in `SimulationEngine._update_environment()`, `CBRNEngine.update()`:

1. Evaluates all `pending` scheduled actions with `time_s <= sim_time_s` in
   canonical order.
2. Checks live runtime preconditions in strict precedence order before any
   inventory debit, effect, or RNG draw:
   `owner_unit_missing` > `owner_unit_inactive` > `delivery_weapon_missing` >
   `delivery_weapon_inoperable` > `authorization_revoked` >
   `insufficient_delivery_inventory` > `delivery_asset_reloading` >
   `target_out_of_range`.
3. On failure: transitions action once to `failed` with exact `failure_reason`,
   zero rounds expended, zero RNG draw, and publishes `CBRNActionFailedEvent`.
4. On success: stages rollback snapshots, debits `rounds_remaining`, sets
   `ready_at_s`, increments live weapon `rounds_since_maintenance`, applies
   dispersal/contamination or nuclear blast/thermal/prompt-radiation/EMP/fallout/
   crater effects onto authoritative `unit.personnel`, `UnitStatus`, electronic
   equipment, and `ContaminationManager`, transitions action once to `executed`
   with a typed `effect_receipt`, and publishes domain + lifecycle events
   (`CBRNReleaseEvent` / `NuclearDetonationEvent` / `EMPEvent` /
   `FalloutPlumeEvent`, `PersonnelCasualtyEvent`, `DamageEvent`,
   `UnitDisabledEvent` / `UnitDestroyedEvent`, `CBRNActionExecutedEvent`).
5. Advances dispersal puffs (depositing into the contamination grid via Turner's
   instantaneous puff equation), decays contamination, updates MOPP and unit
   exposure on authoritative `unit.personnel`, updates decon operations, and
   cleans up aged puffs.

`cbrn_engine` is classified `TYPED_ATOMIC` in `context_checkpoint.py` and
staged/committed inside `SimulationContext._apply_state()` within v119 without
bumping `_CHECKPOINT_VERSION`. `stage_state()` validates exact schema keys,
immutable configuration fingerprint, MOPP roster membership, asset topology and
round-conservation invariants, action chronology and disposition/receipt
consistency, dispersal/contamination (including `was_contaminated` event-edge
history)/protection/casualty/decon/nuclear sub-engine states (including exact
`crater_records` `[r, c, before_elev, after_elev]` heightmap/classification
deltas synced on commit so both fresh and in-place restores preserve exact
ground-burst crater geometry without ULP drift), rejecting drift or tampering
atomically before mutating any live state.

## Non-goals

- No automatic AI doctrine choosing CBRN targets or autonomous nuclear escalation.
- No high-altitude nuclear EMP (HEMP) continental propagation model.
- No atmospheric slant-path thermal visibility table beyond the documented
  clear-air airburst/surface-burst partition constants.
- No Class V conventional magazine co-mingling with special CBRN munitions
  (conventional Class III/V sync is owned by REM-021).
- No checkpoint schema version bump (`_CHECKPOINT_VERSION` stays `119`).
