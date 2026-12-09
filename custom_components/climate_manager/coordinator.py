"""DataUpdateCoordinator: orchestrates zones, reads HA state, applies commands."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.components.climate import (
    ATTR_CURRENT_TEMPERATURE,
    ATTR_FAN_MODE,
    ATTR_SWING_MODE,
    ATTR_TEMPERATURE,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Context, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CONTROL_ENABLED,
    CONF_FROST_DURATION_MIN,
    CONF_FROST_MAX_TEMP,
    CONF_FROST_MIN_TEMP,
    CONF_FROST_PROTECTION_ENABLED,
    CONF_OVERRIDE_UNTIL_RESET,
    CONF_PENDULUM_IDLE,
    CONF_PRECOOL_ENABLED,
    CONF_PRECOOL_END_HOUR,
    CONF_PRECOOL_START_HOUR,
    CONF_PRECOOL_TARGET_TEMP,
    CONF_PRECOOL_WEEKDAYS,
    CONF_PRESENCE_ABSENT_STATES,
    CONF_PRESENCE_ENTITY,
    CONF_SEASON_MODE,
    CONF_ZONES,
    DEFAULT_FROST_DURATION_MIN,
    DEFAULT_FROST_MAX_TEMP,
    DEFAULT_FROST_MIN_TEMP,
    DEFAULT_FROST_PROTECTION_ENABLED,
    DEFAULT_OVERRIDE_UNTIL_RESET,
    DEFAULT_PENDULUM_IDLE,
    DEFAULT_POWER,
    DEFAULT_PRECOOL_ENABLED,
    DEFAULT_PRECOOL_END_HOUR,
    DEFAULT_PRECOOL_START_HOUR,
    DEFAULT_PRECOOL_WEEKDAYS,
    DEFAULT_SEASON_MODE,
    DEFAULT_SETPOINT_STEP,
    DOMAIN,
    MASS_CHANGE_MIN_ENTITIES,
    MASS_CHANGE_WINDOW_SECONDS,
    OVERRIDE_DEBOUNCE_SECONDS,
    POWER_PROFILES,
    SEASON_AUTO_COOL_ABOVE,
    SEASON_AUTO_HEAT_BELOW,
    SEASON_CHANGE_NEUTRAL_TARGET,
    SEASON_SUMMER,
    SEASON_WINTER,
    SETPOINT_NOOP_DELTA,
    UPDATE_INTERVAL_SECONDS,
    Regime,
    SeasonMode,
    ZoneMode,
    ZoneState,
)
from .context_tracker import ContextTracker
from .zone import (
    Command,
    Profile,
    Zone,
    ZoneConfig,
    ZoneInputs,
    ZoneRuntimeState,
    _apply_target_temp,
    utc_now_ts,
)

_LOGGER = logging.getLogger(__name__)


class DelormejClimateCoordinator(DataUpdateCoordinator):
    """Owns Zone state machines, ticks them, applies commands."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS),
        )
        self.entry = entry
        self._context_tracker = ContextTracker()
        self._zones: dict[str, Zone] = {}
        self._unsub_state_listener = None
        # Listener dédié sur l'entité présence/alarme : sert à détecter le front
        # de désarmement (reset quotidien des zones).
        self._unsub_alarm_listener = None
        # Per-entity debounced override decisions. Each entry holds the original
        # old_state (from the first event in a flap burst), the latest new_state,
        # and the asyncio TimerHandle that will fire _resolve_pending_override.
        self._pending_overrides: dict[str, dict[str, Any]] = {}
        # Dernier changement étranger (hors contexte du module) par split, en
        # temps de boucle : sert à reconnaître un événement d'équipement
        # (coupure de courant) qui touche tout le bâtiment en même temps.
        self._foreign_changes: dict[str, float] = {}
        # Runtime persistence — one Store per entry, keyed by zone_id.
        # The completed cycle history used to be the only persisted payload; now
        # we also persist in-progress state (RUNNING/STABILIZING/COOLDOWN and
        # timestamps) so HA restarts are idempotent.
        self._runtime_store: Store = Store(
            hass, 2, f"{DOMAIN}_runtime_{entry.entry_id}"
        )
        # Backward-compat reader for pre-v0.17.3 history-only payloads.
        self._legacy_cycle_store: Store = Store(
            hass, 1, f"{DOMAIN}_cycles_{entry.entry_id}"
        )
        self._last_runtime_payload: dict[str, Any] | None = None
        # État du cycle hors-gel (§2). Persisté dans le runtime store.
        self._frost_start_ts: float | None = None
        self._frost_direction: str | None = None  # 'heat' | 'cool'
        # Sens global du groupe extérieur. `_season_direction` = mémoire du mode
        # auto (hystérésis, persistée). `_current_system_direction` = sens
        # effectif du tick courant (saison ou hors-gel), injecté dans les zones.
        self._season_direction: str | None = None      # 'heat' | 'cool' (mémoire auto)
        self._current_system_direction: str | None = None
        # Bascule de saison détectée par _resolve_season_direction, consommée par
        # le tick suivant (reset des cibles au neutre avant de piloter).
        self._season_flip_pending: bool = False
        # Pré-refroidissement matinal : fenêtre ouverte au tick courant, et
        # mémoire du tick précédent pour détecter le FRONT d'ouverture (qui
        # déclenche le reset des zones concernées).
        self._precool_window_open: bool = False
        self._precool_window_was_open: bool = False
        self._rebuild_zones()

    # === Public API for platforms ===

    @property
    def zones(self) -> dict[str, Zone]:
        return self._zones

    def zone(self, zone_id: str) -> Zone | None:
        return self._zones.get(zone_id)

    def control_enabled(self) -> bool:
        """Pilotage actif ? Quand False (mode observation), on ne tick pas et on
        n'envoie aucune commande aux clims — on ne fait que lire pour la carte."""
        return bool(self.entry.data.get(CONF_CONTROL_ENABLED, True))

    async def async_set_control_enabled(self, enabled: bool) -> None:
        """Active/désactive le pilotage global (interrupteur maître).

        Met à jour ConfigEntry.data ; le listener d'update relance les zones
        (en préservant l'état runtime) puis un refresh. Au passage à True, les
        zones restent dans leur mode courant (souvent OFF après un seed
        d'observation) → rien ne démarre tant qu'on ne met pas une zone en
        Marche (ou qu'on ne déclenche pas reset_daily)."""
        if self.control_enabled() == enabled:
            return
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, CONF_CONTROL_ENABLED: enabled}
        )
        await self.async_request_refresh()

    # === Sens global du groupe extérieur (saison auto / été / hiver) ===

    def season_mode(self) -> str:
        """Mode de saison système : 'auto' | 'ete' | 'hiver'."""
        mode = self.entry.data.get(CONF_SEASON_MODE, DEFAULT_SEASON_MODE)
        return mode if mode in SeasonMode.ALL else DEFAULT_SEASON_MODE

    async def async_set_season_mode(self, mode: str) -> None:
        """Change le mode de saison (sélecteur système). Un tick applique le
        nouveau sens à toute la flotte au refresh suivant."""
        if mode not in SeasonMode.ALL or mode == self.season_mode():
            return
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, CONF_SEASON_MODE: mode}
        )
        await self.async_request_refresh()

    async def async_set_precool_enabled(self, enabled: bool) -> None:
        """Active/désactive le pré-refroidissement matinal (interrupteur système)."""
        if bool(enabled) == self._precool_enabled():
            return
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, CONF_PRECOOL_ENABLED: bool(enabled)}
        )
        await self.async_request_refresh()

    async def async_set_zone_precool(self, zone_id: str, enabled: bool) -> None:
        """Active/désactive le pré-refroidissement POUR UNE ZONE (interrupteur de
        zone + toggle de la carte). Persisté dans entry.options comme les autres
        réglages de zone."""
        zone = self._zones.get(zone_id)
        if zone is None or zone.config.precool == bool(enabled):
            return
        self.update_zone_config(zone_id, precool=bool(enabled))
        await self.async_request_refresh()

    def precool_enabled(self) -> bool:
        """Exposé aux plateformes (switch)."""
        return self._precool_enabled()

    def precool_window_open(self) -> bool:
        """Fenêtre de pré-refroidissement ouverte au dernier tick évalué."""
        return self._precool_window_open

    def _resolve_season_direction(self) -> str:
        """Sens dicté par la saison ('cool' | 'heat').

        - été  → froid ; hiver → chaud (override manuel).
        - auto → hystérésis large sur la T° moyenne bâtiment ; entre les deux
          seuils on garde le dernier sens (mémoire persistée). Défaut froid si
          aucune mémoire ni température.
        """
        prev = self._season_direction
        mode = self.season_mode()
        if mode == SEASON_SUMMER:
            self._season_direction = "cool"
        elif mode == SEASON_WINTER:
            self._season_direction = "heat"
        else:  # auto
            avg = self._building_avg_temperature()
            if avg is not None:
                if avg >= SEASON_AUTO_COOL_ABOVE:
                    self._season_direction = "cool"
                elif avg <= SEASON_AUTO_HEAT_BELOW:
                    self._season_direction = "heat"
                elif self._season_direction is None:
                    # Première décision sans mémoire : point milieu de l'hystérésis.
                    mid = (SEASON_AUTO_COOL_ABOVE + SEASON_AUTO_HEAT_BELOW) / 2
                    self._season_direction = "cool" if avg >= mid else "heat"
        # Vraie bascule froid ↔ chaud (pas la toute première décision) : le tick
        # remettra les cibles au neutre avant de piloter (_apply_season_flip).
        if prev is not None and self._season_direction not in (None, prev):
            self._season_flip_pending = True
        return self._season_direction or "cool"

    def _reset_targets_for_season(self) -> None:
        """Bascule de saison : cible de chaque zone = SEASON_CHANGE_NEUTRAL_TARGET,
        cibles par split repassées en « hérité » (elles suivent donc la zone).

        Une cible d'été (25 °C) devient sinon une cible de CHAUFFE en hiver (et
        une cible d'hiver une cible de froid en été). Effet immédiat en mémoire,
        persisté en UNE seule écriture d'options (un seul reload des zones).
        """
        neutral = SEASON_CHANGE_NEUTRAL_TARGET
        for zone in self._zones.values():
            zone.config.target_temp = neutral
            for split_cfg in zone.config.splits_config.values():
                split_cfg["target"] = None
        zones = []
        for z in self.entry.options.get(CONF_ZONES, []):
            new_z = {**z, "target_temp": neutral}
            if z.get("splits_config"):
                new_z["splits_config"] = {
                    ent: {**cfg, "target": None} for ent, cfg in z["splits_config"].items()
                }
            zones.append(new_z)
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, CONF_ZONES: zones}
        )
        _LOGGER.info(
            "Bascule de saison (%s) → cibles remises à %.1f °C, splits en hérité",
            self._season_direction, neutral,
        )

    def _compute_system_direction(self) -> str:
        """Sens effectif imposé à toute la flotte ce tick : le hors-gel (quand un
        cycle tourne, bâtiment armé) prime sur la saison."""
        if self._frost_active() and self._frost_direction:
            return self._frost_direction
        return self._resolve_season_direction()

    # Champs "pilotage" portés à la fois par la config et par les profils. Quand
    # l'un d'eux change (intensité collègue, seuils admin), on le propage aux
    # profils en mémoire pour un effet immédiat (modèle boulot = 1 profil/zone).
    _DRIVER_FIELDS = frozenset(
        {
            "power",
            "fan_intensity",
            "seuil_debut_chauffage",
            "seuil_fin_chauffage",
            "seuil_debut_refroidissement",
            "seuil_fin_refroidissement",
        }
    )

    def update_zone_config(self, zone_id: str, **kwargs: Any) -> None:
        """Update a zone's static config (e.g. thresholds from number entities)."""
        zone = self._zones.get(zone_id)
        if not zone:
            return
        for k, v in kwargs.items():
            if hasattr(zone.config, k):
                setattr(zone.config, k, v)
        # Propage les champs de pilotage aux profils en mémoire (effet immédiat).
        for p in zone.config.profiles:
            for k in self._DRIVER_FIELDS & set(kwargs):
                setattr(p, k, getattr(zone.config, k))
        self._persist_zone_config(zone_id, **kwargs)
        self.async_set_updated_data(self._build_coordinator_data())

    def reset_all_zones_to_default(self) -> None:
        """Reset quotidien (déclenché au désarmement) : chaque zone repasse ON +
        profil par défaut (Normal) et tout override de la veille est purgé."""
        now = utc_now_ts()
        for zone in self._zones.values():
            zone.daily_reset(now, default_power=DEFAULT_POWER)
        self._persist_all_zones_power(DEFAULT_POWER)
        self.async_set_updated_data(self._build_coordinator_data())
        self.hass.async_create_task(self.async_request_refresh())

    def _persist_all_zones_power(self, power: str) -> None:
        """Écrit le power par défaut sur toutes les zones — niveau zone ET profils
        (sinon un reload reconstruit les profils avec l'ancienne valeur, cf.
        _persist_zone_config)."""
        zones = list(self.entry.options.get(CONF_ZONES, []))
        changed = False
        for i, z in enumerate(zones):
            profs = z.get("profiles") or []
            if z.get("power") != power or any(p.get("power") != power for p in profs):
                new_z = {**z, "power": power}
                if profs:
                    new_z["profiles"] = [{**p, "power": power} for p in profs]
                zones[i] = new_z
                changed = True
        if changed:
            new_opts = {**self.entry.options, CONF_ZONES: zones}
            self.hass.config_entries.async_update_entry(self.entry, options=new_opts)

    def update_zone_profiles(self, zone_id: str, profiles: list[dict[str, Any]]) -> None:
        """Replace the cascade of profiles for a zone (called by the card via service).

        Persists the full list to ConfigEntry.options and hot-reloads the
        zone's in-memory config — the active cycle is preserved (we do not
        rebuild the Zone, only swap the profile list).
        """
        zone = self._zones.get(zone_id)
        if not zone:
            return
        parsed = [Profile.from_dict(p) for p in profiles]
        zone.config.profiles = parsed
        self._persist_zone_config(zone_id, profiles=[p.to_dict() for p in parsed])
        self.async_set_updated_data(self._build_coordinator_data())

    def update_split_config(
        self,
        zone_id: str,
        climate_entity: str,
        *,
        target: float | None = ...,  # type: ignore[assignment]
        power: str | None = ...,      # type: ignore[assignment]
        swing: str | None = ...,      # type: ignore[assignment]
    ) -> None:
        """Met à jour la config d'un split individuel dans une zone (§3).

        Seules les clés explicitement fournies sont modifiées ; les autres
        restent inchangées (None = hériter du niveau zone). Persiste dans
        ConfigEntry.options → CONF_ZONES → zone → splits_config.
        """
        zone = self._zones.get(zone_id)
        if not zone:
            return
        split_cfg: dict[str, Any] = dict(zone.config.splits_config.get(climate_entity, {}))
        if target is not ...:
            split_cfg["target"] = target
        if power is not ...:
            split_cfg["power"] = power
        if swing is not ...:
            split_cfg["swing"] = swing
        zone.config.splits_config[climate_entity] = split_cfg
        # Persiste : tout le splits_config de la zone dans options
        new_sc = {k: dict(v) for k, v in zone.config.splits_config.items()}
        self._persist_zone_config(zone_id, splits_config=new_sc)
        self.async_set_updated_data(self._build_coordinator_data())

    async def async_tick_now(self) -> None:
        """Force an immediate tick (used after a service call)."""
        await self.async_request_refresh()

    # === DataUpdateCoordinator hooks ===

    async def _async_setup(self) -> None:
        """Register state-change listeners — called once before first refresh."""
        await self._load_runtime_state()
        await self._setup_state_listeners()

    async def _async_update_data(self) -> dict[str, Any]:
        """Tick all zones — sauf en mode observation où on se contente de lire."""
        if not self.control_enabled():
            # Aucune mutation d'état, aucune commande : la carte reflète juste
            # les températures et l'état réel des splits. On réévalue quand même
            # la fenêtre de pré-refroidissement (calcul pur) pour que l'affichage
            # ne mente pas, mais SANS le reset du front d'ouverture.
            self._precool_window_open = self._compute_precool_window()
            return self._build_coordinator_data()
        now = utc_now_ts()
        # Évaluation du cycle hors-gel avant de ticker les zones
        self._tick_frost(now)
        # Fenêtre de pré-refroidissement matinal (+ reset sur front d'ouverture)
        self._tick_precool(now)
        # Sens global du groupe extérieur pour ce tick (hors-gel > saison).
        # Toutes les zones seront contraintes à ce sens unique (mono-mode).
        self._current_system_direction = self._compute_system_direction()
        # Bascule de saison → cibles au neutre AVANT de ticker les zones, pour que
        # ce tick pilote déjà le nouveau sens vers 22 °C et non vers la cible
        # de la saison précédente.
        if self._season_flip_pending:
            self._season_flip_pending = False
            self._reset_targets_for_season()
        for zone in self._zones.values():
            # Hors-gel : forcer la direction sur les zones qui se retrouveraient
            # en IDLE / SCHEDULE_OFF alors que le cycle doit les maintenir actives.
            if self._frost_active():
                self._ensure_frost_direction(zone, now)
            inputs = self._gather_inputs(zone)
            commands = zone.tick(inputs)
            for cmd in commands:
                await self._apply_command(cmd)
        await self._save_runtime_state_if_changed()
        return self._build_coordinator_data()

    async def _load_runtime_state(self) -> None:
        """Restore per-zone runtime state from disk.

        v0.17.3+ stores the full ZoneRuntimeState under ``zones``. Older
        releases stored only completed cycle history in ``*_cycles_*``; if no
        runtime payload exists yet, import that history so the UI does not lose
        past sessions on upgrade.
        """
        data = await self._runtime_store.async_load() or {}
        zones_data = data.get("zones", {}) if isinstance(data, dict) else {}

        if zones_data:
            for zid, zone in self._zones.items():
                restored = ZoneRuntimeState.from_dict(zones_data.get(zid))
                # Keep the fresh ZoneConfig, restore only runtime.
                zone.state = restored
            # Restore frost state if present in the payload
            frost_data = data.get("frost") or {}
            self._frost_start_ts = _as_float(frost_data.get("start_ts"))
            self._frost_direction = frost_data.get("direction")
            # Mémoire du sens auto (hystérésis saison)
            self._season_direction = data.get("season_direction")
            self._last_runtime_payload = self._runtime_payload()
            return

        legacy = await self._legacy_cycle_store.async_load() or {}
        legacy_zones = legacy.get("zones", {}) if isinstance(legacy, dict) else {}
        for zid, zone in self._zones.items():
            zone.state.completed_cycles = list(legacy_zones.get(zid, []))
        # Installation fraîche en mode observation : on affiche toutes les zones
        # éteintes (rien n'est piloté de toute façon). L'utilisateur les remet en
        # Marche après avoir activé le pilotage.
        if not self.control_enabled():
            for zone in self._zones.values():
                zone.state.mode = ZoneMode.OFF
        self._last_runtime_payload = self._runtime_payload()

    def _runtime_payload(self) -> dict[str, Any]:
        return {
            "zones": {zid: zone.state.to_dict() for zid, zone in self._zones.items()},
            # Cycle hors-gel (§2) — persisté pour survivre aux restarts HA.
            "frost": {
                "start_ts": self._frost_start_ts,
                "direction": self._frost_direction,
            },
            # Mémoire du sens auto (hystérésis saison) — survit aux restarts.
            "season_direction": self._season_direction,
        }

    async def _save_runtime_state_if_changed(self) -> None:
        """Persist runtime state when it changed since the last tick.

        This is deliberately broader than completed-history persistence: timed
        phases and cycle anchors are safety-critical after a HA restart.
        """
        payload = self._runtime_payload()
        if payload != self._last_runtime_payload:
            await self._runtime_store.async_save(payload)
            self._last_runtime_payload = payload

    # === Zone setup / rebuild ===

    def _rebuild_zones(self) -> None:
        """(Re)build zones from ConfigEntry.options['zones'].

        Le flag pendulum_idle est système (entry.data) : on le propage à tous
        les ZoneConfig reconstruits pour que la logique Zone puisse le lire
        directement sans remonter au coordinator à chaque tick.
        """
        pendulum_idle = bool(
            self.entry.data.get(CONF_PENDULUM_IDLE, DEFAULT_PENDULUM_IDLE)
        )
        # Défaut fork LOKRIS : override jusqu'au reset du matin. from_dict retombe
        # sur False quand la clé est absente (comportement maison) ; on la force au
        # défaut fork pour les zones qui ne la fixent PAS explicitement (ex. zones
        # créées via le flow d'options, qui n'expose pas ce flag). Les zones seed
        # la portent déjà à True et ne sont pas touchées.
        override_until_reset_default = bool(
            self.entry.data.get(CONF_OVERRIDE_UNTIL_RESET, DEFAULT_OVERRIDE_UNTIL_RESET)
        )
        zones_cfg = self.entry.options.get(CONF_ZONES, [])
        new_zones: dict[str, Zone] = {}
        for cfg_dict in zones_cfg:
            zc = ZoneConfig.from_dict(cfg_dict)
            zc.pendulum_idle = pendulum_idle  # flag système → toutes les zones
            if CONF_OVERRIDE_UNTIL_RESET not in cfg_dict:
                zc.override_until_reset = override_until_reset_default
            existing = self._zones.get(zc.zone_id)
            new_zones[zc.zone_id] = Zone(
                zc, state=existing.state if existing else ZoneRuntimeState()
            )
        self._zones = new_zones

    async def _setup_state_listeners(self) -> None:
        """Re-register state listeners on each rebuild."""
        if self._unsub_state_listener:
            self._unsub_state_listener()
            self._unsub_state_listener = None
        # A rebuild invalidates any pending override decisions: the zones may
        # be different, and we'd resolve against a stale Zone reference.
        self._cancel_pending_overrides()
        self._setup_alarm_listener()
        if not self._zones:
            return
        # Multi-splits : on écoute TOUS les splits de toutes les zones.
        entities: list[str] = []
        for z in self._zones.values():
            entities.extend(z.config.climate_entities or [z.config.climate_entity])
        entities = list(dict.fromkeys(e for e in entities if e))
        if entities:
            self._unsub_state_listener = async_track_state_change_event(
                self.hass, entities, self._on_clim_state_changed
            )

    def _alarm_entity(self) -> str | None:
        """Entité présence/alarme globale (sert au gating + reset au désarmement)."""
        return self.entry.data.get(CONF_PRESENCE_ENTITY)

    def _setup_alarm_listener(self) -> None:
        """(Re)pose le listener sur l'alarme pour le reset au désarmement."""
        if self._unsub_alarm_listener:
            self._unsub_alarm_listener()
            self._unsub_alarm_listener = None
        ent = self._alarm_entity()
        if not ent:
            return
        self._unsub_alarm_listener = async_track_state_change_event(
            self.hass, [ent], self._on_alarm_state_changed
        )

    @callback
    def _on_alarm_state_changed(self, event: Event[EventStateChangedData]) -> None:
        """Front de désarmement → reset quotidien de toutes les zones.

        Quand le 1er arrivant désarme l'alarme le matin, on remet chaque zone au
        profil par défaut (ON + Normal) et on purge tout override laissé par un
        collègue la veille. L'extinction du soir est gérée par le gating
        (alarme armée → schedule_off → splits coupés), pas ici.
        """
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None or old_state is None:
            return
        if new_state.state == "disarmed" and old_state.state != "disarmed":
            _LOGGER.info("Alarme désarmée → reset quotidien des zones")
            self.reset_all_zones_to_default()

    async def async_reload_zones(self) -> None:
        """Rebuild zones (after a config update)."""
        self._rebuild_zones()
        await self._setup_state_listeners()
        await self.async_request_refresh()

    # === State listener: detect external overrides ===

    # Attributes on a climate.* entity that a user (or app) actively chooses.
    # A change to current_temperature, last_updated, etc. is the integration's
    # own polling — NOT an override. Detecting override on those was the v0.1.x
    # bug where every Daikin poll silently flipped the zone to MANUAL_OVERRIDE_TIMED.
    _OVERRIDE_TRIGGER_ATTRS = frozenset(
        {
            "temperature",  # setpoint
            "fan_mode",
            "swing_mode",
            "swing_horizontal_mode",
            "preset_mode",
            "target_temp_high",
            "target_temp_low",
        }
    )

    @callback
    def _on_clim_state_changed(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None:
            return
        # Une entrée en indisponibilité (le split qui se déconnecte) n'est jamais
        # une action utilisateur — on l'ignore.
        if new_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        zone = next(
            (
                z
                for z in self._zones.values()
                if entity_id in (z.config.climate_entities or [z.config.climate_entity])
            ),
            None,
        )
        if zone is None:
            return
        if self._context_tracker.is_ours(event.context):
            return
        # Did anything user-actionable actually change? If old_state is None this
        # is the initial state (HA boot or integration reload) — not an override.
        # De même, une SORTIE d'indisponibilité (unavailable/unknown → cool) est
        # la reconnexion de l'intégration (modbus/Hitachi au reload), pas une
        # action utilisateur : sinon TOUT le bâtiment se fige en override au
        # moindre redémarrage/reconnexion (incident 2026-07-01, 6 zones d'un coup).
        if old_state is None or old_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        if old_state.state == new_state.state and not self._user_action_changed(
            old_state, new_state
        ):
            return
        self._foreign_changes[entity_id] = self.hass.loop.time()
        # Debounce: the Daikin BRP integration occasionally emits temperature
        # flaps (X→Y→X) on poll, in two events at the same timestamp. Reacting
        # to the first wrongly trips MANUAL_OVERRIDE_TIMED. Coalesce events per
        # entity, then at fire time compare the cumulative diff to what we last
        # commanded — if it's an echo of our intent, ignore it.
        pending = self._pending_overrides.get(entity_id)
        if pending is None:
            pending = {"old_state": old_state, "new_state": new_state, "handle": None}
            self._pending_overrides[entity_id] = pending
        else:
            pending["new_state"] = new_state
            if pending["handle"] is not None:
                pending["handle"].cancel()
        pending["handle"] = self.hass.loop.call_later(
            OVERRIDE_DEBOUNCE_SECONDS,
            self._resolve_pending_override,
            entity_id,
            zone,
        )

    @callback
    def _resolve_pending_override(self, entity_id: str, zone: Zone) -> None:
        """Fire after the debounce window. Decide if it's a real override."""
        pending = self._pending_overrides.pop(entity_id, None)
        if pending is None:
            return
        old_state = pending["old_state"]
        new_state = pending["new_state"]
        # Echo check: latest state matches what we last intended → no override.
        if _is_echo_of_intent(zone, new_state):
            return
        # No-intent guard: tant que le module n'a pas établi d'intention pour
        # cette zone (cold start, reprise pas encore confirmée par un tick), on
        # ne déclenche pas d'override sur l'état pré-existant du device — sinon,
        # sur du matériel en polling, la zone retombe en boucle en override
        # avant même d'avoir pu être pilotée.
        if zone.state.last_hvac_sent is None and zone.state.last_setpoint_sent is None:
            return
        # Cumulative diff: in the X→Y→X flap, old.temperature == new.temperature
        # so _user_action_changed returns False here and we bail.
        if old_state.state == new_state.state and not self._user_action_changed(
            old_state, new_state
        ):
            return
        if self._is_mass_change():
            _LOGGER.warning(
                "%s: %s changé en même temps que d'autres splits (coupure de courant "
                "ou bus) : pas une prise en main, le module réapplique son intention",
                zone.config.name,
                entity_id,
            )
            self.hass.async_create_task(self.async_request_refresh())
            return
        now = utc_now_ts()
        schedule_on = self._active_profile(zone) is not None
        zone.on_external_override(now, schedule_on)
        self.hass.async_create_task(self.async_request_refresh())

    def _is_mass_change(self) -> bool:
        """Plusieurs splits ont changé ensemble hors du module : équipement, pas humain."""
        now = self.hass.loop.time()
        recent = [
            e for e, ts in self._foreign_changes.items()
            if now - ts <= MASS_CHANGE_WINDOW_SECONDS
        ]
        return len(recent) >= MASS_CHANGE_MIN_ENTITIES

    def _cancel_pending_overrides(self) -> None:
        for pending in self._pending_overrides.values():
            handle = pending.get("handle")
            if handle is not None:
                handle.cancel()
        self._pending_overrides.clear()

    async def async_shutdown(self) -> None:  # type: ignore[override]
        self._cancel_pending_overrides()
        if self._unsub_state_listener:
            self._unsub_state_listener()
            self._unsub_state_listener = None
        if self._unsub_alarm_listener:
            self._unsub_alarm_listener()
            self._unsub_alarm_listener = None
        await super().async_shutdown()

    def _user_action_changed(self, old_state, new_state) -> bool:
        """Return True iff a user-actionable attribute differs between old and new."""
        old_attrs = old_state.attributes or {}
        new_attrs = new_state.attributes or {}
        for attr in self._OVERRIDE_TRIGGER_ATTRS:
            if old_attrs.get(attr) != new_attrs.get(attr):
                return True
        return False

    # === Apply commands ===

    async def _apply_command(self, cmd: Command) -> None:
        ctx = Context()
        self._context_tracker.track(ctx)
        try:
            await self.hass.services.async_call(
                cmd.domain, cmd.service, cmd.data, blocking=False, context=ctx
            )
        except Exception:
            _LOGGER.exception("Failed to call %s.%s with %s", cmd.domain, cmd.service, cmd.data)

    # === Inputs gathering ===

    def _active_profile(self, zone: Zone) -> Profile | None:
        """Return the first profile whose gate matches the current state, or None.

        Cascade rules:
        - A profile's schedule entity must be ON (or be None, meaning "always on")
        - If presence_entity is set, its current state must be in the
          presence_required_state (str or list of str). Both being None means
          no presence condition.

        Order matters: the user puts the more specific conditions (e.g. needing
        absence) at the top of the list, and a generic fallback last.
        """
        for p in zone.config.profiles:
            if not self._profile_schedule_on(p):
                continue
            if not self._profile_presence_match(p):
                continue
            return p
        return None

    def _profile_schedule_on(self, p: Profile) -> bool:
        if not p.schedule_entity:
            return True
        st = self.hass.states.get(p.schedule_entity)
        if not st or st.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return True  # fail-open like _read_schedule_on for the zone-level entity
        return st.state == STATE_ON

    def _profile_presence_match(self, p: Profile) -> bool:
        if not p.presence_entity:
            return True
        required = p.presence_required_state
        if required is None:
            return True
        st = self.hass.states.get(p.presence_entity)
        if not st or st.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False  # fail-closed on presence: don't assume the condition holds
        if isinstance(required, str):
            return st.state == required
        return st.state in required

    def _gather_inputs(self, zone: Zone) -> ZoneInputs:
        now = utc_now_ts()
        room_temperature = self._average_temperature(zone.config.temperature_sensors)
        splits = zone.config.climate_entities or [zone.config.climate_entity]

        internals: list[float] = []
        internals_by_entity: dict[str, float] = {}
        modes_by_entity: dict[str, str] = {}
        setpoints_by_entity: dict[str, float] = {}
        setpoints: list[float] = []
        modes: list[str] = []
        fans: set[Any] = set()
        swings: set[Any] = set()
        clim_last_changed_ts: float | None = None
        clim_setpoint_step = DEFAULT_SETPOINT_STEP
        # Capabilities : lues sur le 1er split disponible (même modèle dans une
        # zone). None tant qu'aucun split lisible → defaults permissifs ensuite.
        supports_cool: bool | None = None
        supports_heat: bool | None = None
        supports_fan_mode: bool | None = None
        supports_windnice: bool | None = None

        for ent in splits:
            st = self.hass.states.get(ent)
            if not st or st.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                continue
            attrs = st.attributes
            modes.append(st.state)
            modes_by_entity[ent] = st.state
            it = _as_float(attrs.get(ATTR_CURRENT_TEMPERATURE))
            if it is not None:
                internals.append(it)
                internals_by_entity[ent] = it  # sonde par split pour §3
            sp = _as_float(attrs.get(ATTR_TEMPERATURE))
            if sp is not None:
                setpoints.append(sp)
                setpoints_by_entity[ent] = sp
            fans.add(attrs.get(ATTR_FAN_MODE))
            swings.add(attrs.get(ATTR_SWING_MODE))
            step = _as_float(attrs.get("target_temp_step"))
            if step:
                clim_setpoint_step = step
            if supports_cool is None:
                supports_cool = "cool" in (attrs.get("hvac_modes") or [])
                supports_heat = "heat" in (attrs.get("hvac_modes") or [])
                supports_fan_mode = bool(attrs.get("fan_modes") or [])
                supports_windnice = "windnice" in (attrs.get("swing_modes") or [])
            if st.last_changed is not None:
                clim_last_changed_ts = st.last_changed.timestamp()

        if supports_cool is None:  # aucun split lisible → permissif
            supports_cool = supports_heat = supports_fan_mode = supports_windnice = True

        # Représentant consensuel pour les comparaisons "déjà dans le bon état ?".
        clim_hvac = _consensus_mode(modes)
        clim_internal = (sum(internals) / len(internals)) if internals else None
        clim_setpoint = _consensus_setpoint(setpoints)
        clim_fan = fans.pop() if len(fans) == 1 else None
        clim_swing = swings.pop() if len(swings) == 1 else None

        active_profile = self._active_profile(zone)
        # Gating boulot : le système n'est actif que lorsque l'alarme est
        # désarmée (bâtiment occupé). Armée → schedule_off → splits coupés.
        # Exceptions : cycle hors-gel (§2) et pré-refroidissement matinal, qui
        # forcent system_enabled à True bâtiment armé — le premier pour tout le
        # bâtiment, le second uniquement pour les zones listées.
        precool = self._precool_active_for(zone)
        system_enabled = not self._house_is_absent() or self._frost_active() or precool
        # Pendant le pré-refroidissement, la cible configurée prime sur celle de
        # la zone (None = la zone garde la sienne).
        target_override = self._precool_target_temp() if precool else None
        return ZoneInputs(
            now_ts=now,
            room_temperature=room_temperature,
            clim_internal_temperature=clim_internal,
            clim_current_hvac_mode=clim_hvac,
            clim_current_setpoint=clim_setpoint,
            clim_current_fan_mode=clim_fan,
            clim_current_swing_mode=clim_swing,
            schedule_is_on=system_enabled and active_profile is not None,
            any_window_open=self._any_window_open(zone),
            house_is_absent=self._house_is_absent(),
            supports_cool=supports_cool,
            supports_heat=supports_heat,
            supports_fan_mode=supports_fan_mode,
            supports_windnice=supports_windnice,
            clim_state_last_changed_ts=clim_last_changed_ts,
            active_profile=active_profile,
            clim_internal_temperatures=tuple(internals),
            clim_setpoint_step=clim_setpoint_step,
            clim_internal_by_entity=internals_by_entity,
            system_direction=self._current_system_direction,
            target_override=target_override,
            clim_hvac_by_entity=modes_by_entity,
            clim_setpoint_by_entity=setpoints_by_entity,
        )

    def _average_temperature(self, sensors: list[str]) -> float | None:
        values: list[float] = []
        for sid in sensors:
            st = self.hass.states.get(sid)
            if not st or st.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                continue
            v = _as_float(st.state)
            if v is not None:
                values.append(v)
        if not values:
            return None
        return sum(values) / len(values)

    def _schedule_next_event(self, zone: Zone) -> str | None:
        """ISO timestamp of the next schedule transition, or None.

        With multi-profile, we surface the next transition of the *currently
        active* profile's schedule if there is one; otherwise the first
        upcoming transition across the configured profiles.
        """
        active = self._active_profile(zone)
        candidates = []
        if active and active.schedule_entity:
            candidates.append(active.schedule_entity)
        for p in zone.config.profiles:
            if p.schedule_entity and p.schedule_entity not in candidates:
                candidates.append(p.schedule_entity)
        for ent in candidates:
            st = self.hass.states.get(ent)
            if not st:
                continue
            nxt = st.attributes.get("next_event")
            if nxt:
                return str(nxt)
        return None

    def _any_window_open(self, zone: Zone) -> bool:
        for ent in zone.config.window_sensors:
            st = self.hass.states.get(ent)
            if st and st.state == STATE_ON:
                return True
        return False

    def _window_counts(self, zone: Zone) -> tuple[int, int]:
        """Return (open_count, total_count) for the zone's window sensors."""
        total = len(zone.config.window_sensors)
        open_n = 0
        for ent in zone.config.window_sensors:
            st = self.hass.states.get(ent)
            if st and st.state == STATE_ON:
                open_n += 1
        return open_n, total

    # === Protection hors-gel (§2) ===

    def _frost_protection_enabled(self) -> bool:
        return bool(self.entry.data.get(CONF_FROST_PROTECTION_ENABLED, DEFAULT_FROST_PROTECTION_ENABLED))

    def _frost_min_temp(self) -> float:
        return float(self.entry.data.get(CONF_FROST_MIN_TEMP, DEFAULT_FROST_MIN_TEMP))

    def _frost_max_temp(self) -> float:
        return float(self.entry.data.get(CONF_FROST_MAX_TEMP, DEFAULT_FROST_MAX_TEMP))

    def _frost_duration_min(self) -> int:
        return int(self.entry.data.get(CONF_FROST_DURATION_MIN, DEFAULT_FROST_DURATION_MIN))

    def _frost_active(self) -> bool:
        """True si un cycle hors-gel est en cours (démarré et non expiré)."""
        return self._frost_start_ts is not None

    def _tick_frost(self, now: float) -> None:
        """Évalue le déclenchement / l'arrêt du cycle hors-gel à chaque tick.

        - Si un cycle est en cours et sa durée fixe est écoulée → arrêt.
        - Si aucun cycle et conditions remplies (bâtiment absent + frost activé
          + T° moyenne hors bornes) → démarrage.
        """
        if not self._frost_protection_enabled():
            if self._frost_active():
                self._end_frost_cycle()
            return

        if not self._house_is_absent():
            # Bâtiment occupé → pas de hors-gel (la régulation normale prend le relais)
            if self._frost_active():
                self._end_frost_cycle()
            return

        # Vérifier fin de cycle en cours
        if self._frost_start_ts is not None:
            elapsed = now - self._frost_start_ts
            if elapsed >= self._frost_duration_min() * 60:
                _LOGGER.info("Hors-gel : cycle terminé après %d min", self._frost_duration_min())
                self._end_frost_cycle()
            return  # cycle en cours, rien à déclencher

        # Vérifier déclenchement sur T° bâtiment
        avg = self._building_avg_temperature()
        if avg is None:
            return
        if avg <= self._frost_min_temp():
            _LOGGER.info(
                "Hors-gel : T° bâtiment %.1f°C ≤ seuil %.1f°C → chauffage",
                avg, self._frost_min_temp(),
            )
            self._start_frost_cycle("heat", now)
        elif avg >= self._frost_max_temp():
            _LOGGER.info(
                "Hors-gel : T° bâtiment %.1f°C ≥ seuil %.1f°C → refroidissement",
                avg, self._frost_max_temp(),
            )
            self._start_frost_cycle("cool", now)

    def _start_frost_cycle(self, direction: str, now: float) -> None:
        self._frost_start_ts = now
        self._frost_direction = direction

    def _end_frost_cycle(self) -> None:
        self._frost_start_ts = None
        self._frost_direction = None

    def _ensure_frost_direction(self, zone: Zone, now: float) -> None:
        """Pendant le hors-gel, s'assurer que la zone va s'activer dans la bonne direction.

        On appelle force_start() seulement si la zone est dans un état passif
        (IDLE, SCHEDULE_OFF, COOLDOWN, WINDOW_OPEN) pour ne pas interrompre un
        cycle actif déjà dans le bon sens.

        Note : _frost_direction est 'heat' ou 'cool' — correspond directement
        aux valeurs HVACMode (chaînes identiques) → on passe la chaîne brute.
        """
        direction = self._frost_direction
        if direction is None:
            return
        passive_states = (
            ZoneState.IDLE, ZoneState.SCHEDULE_OFF,
            ZoneState.COOLDOWN, ZoneState.WINDOW_OPEN,
        )
        if zone.state.state in passive_states:
            zone.force_start(direction, now)

    # === Pré-refroidissement matinal ===

    def _precool_enabled(self) -> bool:
        return bool(self.entry.data.get(CONF_PRECOOL_ENABLED, DEFAULT_PRECOOL_ENABLED))

    def _precool_start_hour(self) -> float:
        return float(self.entry.data.get(CONF_PRECOOL_START_HOUR, DEFAULT_PRECOOL_START_HOUR))

    def _precool_end_hour(self) -> float:
        return float(self.entry.data.get(CONF_PRECOOL_END_HOUR, DEFAULT_PRECOOL_END_HOUR))

    def _precool_target_temp(self) -> float | None:
        """Cible imposée pendant la fenêtre. None = chaque zone garde la sienne."""
        raw = self.entry.data.get(CONF_PRECOOL_TARGET_TEMP)
        return _as_float(raw)

    def _precool_zone_ids(self) -> list[str]:
        """Zones qui portent le flag `precool` (interrupteur par zone)."""
        return [zid for zid, zone in self._zones.items() if zone.config.precool]

    def _precool_weekdays(self) -> list[int]:
        raw = self.entry.data.get(CONF_PRECOOL_WEEKDAYS)
        if raw is None:
            return list(DEFAULT_PRECOOL_WEEKDAYS)
        out: list[int] = []
        for d in raw:
            try:
                out.append(int(d))
            except (TypeError, ValueError):
                continue
        return out

    def _compute_precool_window(self, now_local: Any | None = None) -> bool:
        """La fenêtre de pré-refroidissement est-elle ouverte à cet instant ?

        Heure LOCALE (dt_util.now()), pas UTC : une fenêtre « 4h-8h » doit
        rester 4h-8h à l'heure du bâtiment quel que soit le décalage saisonnier.

        Le filtre par jour porte sur le jour d'OUVERTURE de la fenêtre : pour une
        fenêtre qui enjambe minuit (ex. 22h→7h), les heures d'après-minuit sont
        rattachées à la veille — « nuit du lundi » = lundi 22h → mardi 7h.
        """
        if not self._precool_enabled() or not self._precool_zone_ids():
            return False
        start = self._precool_start_hour()
        end = self._precool_end_hour()
        if start == end:
            return False
        now_local = now_local or dt_util.now()
        h = now_local.hour + now_local.minute / 60.0
        if start < end:
            in_window = start <= h < end
            anchor_day = now_local.weekday()
        else:  # fenêtre à cheval sur minuit
            in_window = h >= start or h < end
            anchor_day = now_local.weekday() if h >= start else (now_local.weekday() - 1) % 7
        return in_window and anchor_day in self._precool_weekdays()

    def _precool_active_for(self, zone: Zone) -> bool:
        """Cette zone doit-elle être pilotée malgré le gating, à ce tick ?

        Deux conditions : la fenêtre système est ouverte, et la zone porte le
        flag `precool` (son interrupteur dédié).

        Restreint au sens FROID : le groupe extérieur est mono-mode, et en hiver
        `_compute_system_direction` renvoie 'heat' — laisser passer voudrait dire
        pré-CHAUFFER les bureaux à 4h du matin, ce qui n'est pas ce qu'on a
        demandé. La fonctionnalité se neutralise donc d'elle-même hors saison
        chaude, sans réglage supplémentaire.
        """
        if not self._precool_window_open:
            return False
        if not zone.config.precool:
            return False
        direction = self._current_system_direction or self._compute_system_direction()
        return direction == "cool"

    def _tick_precool(self, now: float) -> None:
        """Réévalue la fenêtre et, sur le FRONT d'ouverture, remet les zones
        concernées à zéro.

        Sans ce reset, une zone qu'un collègue a coupée la veille (mode OFF, qui
        tient « jusqu'au reset du matin ») resterait éteinte pendant toute la
        fenêtre : le pré-refroidissement ne servirait à rien précisément les
        matins où la pièce en a le plus besoin. L'ouverture de la fenêtre EST le
        matin — on y applique donc le reset quotidien, restreint aux zones
        concernées (le reset global au désarmement reste inchangé).
        """
        self._precool_window_open = self._compute_precool_window()
        if self._precool_window_open and not self._precool_window_was_open:
            ids = self._precool_zone_ids()
            _LOGGER.info(
                "Pré-refroidissement : ouverture de la fenêtre %sh-%sh → reset de %d zone(s)",
                self._precool_start_hour(), self._precool_end_hour(), len(ids),
            )
            for zid in ids:
                zone = self._zones.get(zid)
                if zone is not None:
                    zone.daily_reset(now)
        self._precool_window_was_open = self._precool_window_open

    def _building_avg_temperature(self) -> float | None:
        """Température moyenne de toutes les sondes de pièce de toutes les zones."""
        all_sensors: list[str] = []
        for zone in self._zones.values():
            all_sensors.extend(zone.config.temperature_sensors)
        if not all_sensors:
            return None
        return self._average_temperature(all_sensors)

    def _house_is_absent(self) -> bool:
        ent = self.entry.data.get(CONF_PRESENCE_ENTITY)
        absent_states = self.entry.data.get(CONF_PRESENCE_ABSENT_STATES, [])
        if not ent or not absent_states:
            return False
        st = self.hass.states.get(ent)
        if not st:
            return False
        return st.state in absent_states

    # === Persistence of mutable zone config ===

    def _persist_zone_config(self, zone_id: str, **kwargs: Any) -> None:
        """Save changed zone fields back to ConfigEntry.options.

        Les champs de pilotage (power, fan_intensity, seuils…) sont AUSSI
        recopiés dans le tableau `profiles` persisté. Sinon, à chaque update
        d'options, le listener déclenche async_reload_zones → ZoneConfig.from_dict
        reconstruit les profils depuis leurs valeurs d'origine et écrase le
        réglage en mémoire (bug : la ventilation choisie via le select ne
        s'appliquait jamais au split — le profil actif restait sur l'ancienne
        valeur alors que zone.config, lui, était bien à jour).
        """
        driver_updates = {k: v for k, v in kwargs.items() if k in self._DRIVER_FIELDS}
        zones = list(self.entry.options.get(CONF_ZONES, []))
        for i, z in enumerate(zones):
            if z.get("id") == zone_id:
                new_z = {**z, **kwargs}
                if driver_updates and new_z.get("profiles"):
                    new_z["profiles"] = [
                        {**p, **driver_updates} for p in new_z["profiles"]
                    ]
                zones[i] = new_z
                break
        new_opts = {**self.entry.options, CONF_ZONES: zones}
        self.hass.config_entries.async_update_entry(self.entry, options=new_opts)

    # === Data exposed to platforms ===

    def _build_coordinator_data(self) -> dict[str, Any]:
        # Données système : frost
        frost_ends_ts: float | None = None
        if self._frost_start_ts is not None:
            frost_ends_ts = self._frost_start_ts + self._frost_duration_min() * 60
        out: dict[str, Any] = {
            "zones": {},
            "frost": {
                "active": self._frost_active(),
                "direction": self._frost_direction,
                "start_ts": self._frost_start_ts,
                "ends_ts": frost_ends_ts,
                "enabled": self._frost_protection_enabled(),
                "min_temp": self._frost_min_temp(),
                "max_temp": self._frost_max_temp(),
                "duration_min": self._frost_duration_min(),
            },
            # Sens global du groupe extérieur (mono-mode) : mode choisi + sens
            # effectif appliqué à toute la flotte ('cool' | 'heat').
            "season": {
                "mode": self.season_mode(),
                "direction": self._current_system_direction or self._compute_system_direction(),
                "auto_cool_above": SEASON_AUTO_COOL_ABOVE,
                "auto_heat_below": SEASON_AUTO_HEAT_BELOW,
            },
            # Pré-refroidissement matinal : réglages + fenêtre ouverte ou non.
            "precool": {
                "enabled": self._precool_enabled(),
                "active": self._precool_window_open,
                "start_hour": self._precool_start_hour(),
                "end_hour": self._precool_end_hour(),
                "target_temp": self._precool_target_temp(),
                "weekdays": self._precool_weekdays(),
                "zones": self._precool_zone_ids(),
            },
        }
        for zid, zone in self._zones.items():
            inputs = self._gather_inputs(zone)
            # Derived: when we entered the current state, and (for timed states)
            # when we'll leave it. Exposing these lets the Lovelace card render
            # narrative timers like "stabilisation jusqu'à 11:25".
            entered_ts = zone.state.last_state_transition_ts or None
            stabilization_ends_ts = None
            cooldown_ends_ts = None
            if zone.state.state == ZoneState.STABILIZING and entered_ts:
                stabilization_ends_ts = entered_ts + zone.config.duree_stabilisation_min * 60
            if zone.state.state == ZoneState.COOLDOWN and entered_ts:
                cooldown_ends_ts = entered_ts + zone.config.duree_cooldown_min * 60

            # Direction & target temperature inferred from underlying clim mode
            # (more reliable than guessing from thresholds + room temp).
            # Thresholds come from the active profile when there is one;
            # fallback to zone defaults if not (e.g. zone idle without a
            # matching profile, or transition gap).
            active = inputs.active_profile or zone.config.profiles[0]
            # Seuils effectifs : dérivés de la cible de zone si elle est définie.
            active = _apply_target_temp(active, zone.config.target_temp)
            clim_mode = inputs.clim_current_hvac_mode
            direction: str | None = None
            target_temperature: float | None = None
            if clim_mode == "cool":
                direction = "cool"
                target_temperature = active.seuil_fin_refroidissement
            elif clim_mode == "heat":
                direction = "heat"
                target_temperature = active.seuil_fin_chauffage
            elif zone.state.state in (ZoneState.STARTING, ZoneState.RUNNING):
                rt = inputs.room_temperature
                if rt is not None and rt > active.seuil_debut_refroidissement:
                    direction, target_temperature = "cool", active.seuil_fin_refroidissement
                elif rt is not None and rt < active.seuil_debut_chauffage:
                    direction, target_temperature = "heat", active.seuil_fin_chauffage
            # En maintien chaud OFF, le thermostat conserve son cycle et sa
            # cible : le mode réel du split n'indique plus la direction active.
            if (
                zone.config.pendulum_idle and zone.state.active_direction == "heat"
                and zone.state.state == ZoneState.RUNNING
            ):
                direction, target_temperature = "heat", active.seuil_fin_chauffage

            # Offset du pendule effectivement appliqué (°, signé) : décalage de la
            # consigne par rapport à la sonde. Négatif = plus froid que la sonde,
            # positif = plus chaud. Attaque cool = -attaque ; relachement cool =
            # +release (le pendule bascule au-dessus pour laisser idler). Source :
            # POWER_PROFILES (même valeurs que le pilotage). None si zone au repos.
            offset: float | None = None
            if direction in ("cool", "heat"):
                prof = POWER_PROFILES.get(active.power, POWER_PROFILES[DEFAULT_POWER])
                if zone.state.regime == Regime.ATTAQUE:
                    mag = prof["attaque"]
                    offset = -mag if direction == "cool" else mag
                elif zone.state.regime == Regime.STABILISATION:
                    # Le relâchement est borné par la cible (pas un offset fixe
                    # sur la sonde) : on affiche l'écart réel consigne - sonde.
                    sp = zone.state.last_setpoint_sent
                    probe = inputs.clim_internal_temperature
                    if sp is not None and probe is not None:
                        offset = round(sp - probe, 1)
                    else:
                        mag = prof["release"]
                        offset = mag if direction == "cool" else -mag
                if direction == "heat" and zone.config.pendulum_idle:
                    sp = zone.state.last_setpoint_sent
                    probe = inputs.clim_internal_temperature
                    offset = (
                        round(sp - probe, 1)
                        if zone.state.heat_output_on and sp is not None and probe is not None
                        else None
                    )

            out["zones"][zid] = {
                "config": zone.config,
                "state": zone.state.state,
                "regime": zone.state.regime,
                "mode": zone.state.mode,
                "room_temperature": inputs.room_temperature,
                "clim_internal_temperature": inputs.clim_internal_temperature,
                "clim_current_setpoint": inputs.clim_current_setpoint,
                "last_setpoint_sent": zone.state.last_setpoint_sent,
                "override_until_ts": zone.state.override_until_ts,
                "boost_until_ts": zone.state.boost_until_ts,
                "schedule_on": inputs.schedule_is_on,
                "any_window_open": inputs.any_window_open,
                "house_is_absent": inputs.house_is_absent,
                "in_override": zone.state.state
                in (ZoneState.MANUAL_OVERRIDE_TIMED, ZoneState.MANUAL_OVERRIDE_FREE),
                "is_off_mode": zone.state.mode == ZoneMode.OFF,
                "state_entered_ts": entered_ts,
                "stabilization_ends_ts": stabilization_ends_ts,
                "cooldown_ends_ts": cooldown_ends_ts,
                "cycle_started_ts": zone.state.cycle_started_ts,
                "direction": direction,
                "target_temperature": target_temperature,
                "offset": offset,  # offset pendule appliqué (°, signé) — cf. carte
                "aggressivity": zone.config.aggressivity,  # legacy alias
                "power": active.power,
                "fan_intensity": active.fan_intensity,
                "supports_cool": inputs.supports_cool,
                "supports_heat": inputs.supports_heat,
                "supports_fan_mode": inputs.supports_fan_mode,
                "supports_windnice": inputs.supports_windnice,
                "schedule_next_event": self._schedule_next_event(zone),
                "windows_open": self._window_counts(zone)[0],
                "windows_total": self._window_counts(zone)[1],
                # Profiles surfaced for the card §2: list of profiles in priority
                # order + the name of the currently active one (or None when no
                # profile matches → zone gated off).
                "profiles": [p.to_dict() for p in zone.config.profiles],
                "active_profile_name": (
                    inputs.active_profile.name if inputs.active_profile else None
                ),
                # Cible de zone (thermostat) — None = 4 seuils classiques.
                "target_temp": zone.config.target_temp,
                # Historical cycles for §5 of the card. List of dicts, newest
                # at the end; coordinator persists across HA restarts.
                "cycle_history": zone.state.completed_cycles,
                # Données par split pour la carte (§3). Pour chaque split de
                # la zone, expose les paramètres actuels + hérités + état clim.
                "splits": self._build_splits_data(zone, inputs),
                # Direction pendule verrouillée (§1)
                "active_direction": zone.state.active_direction,
                # Pré-refroidissement : flag de la zone + est-il en train de
                # s'appliquer à ce tick (fenêtre ouverte ET sens froid) ?
                "precool": zone.config.precool,
                "precool_running": self._precool_active_for(zone),
            }
        return out

    def _build_splits_data(self, zone: Zone, inputs: ZoneInputs) -> list[dict[str, Any]]:
        """Données par split exposées à la carte pour l'affichage et l'édition.

        Format :
        {
            entity_id: str,
            name: str,            # simplifié depuis l'entity_id
            internal_temp: float|None,
            current_setpoint: float|None,
            current_swing: str|None,
            hvac_mode: str,       # état hvac réel de CE split
            # Paramètres configurés (None = hérité du niveau zone)
            target: float|None,
            power: str|None,
            swing: str|None,
        }
        """
        splits_data: list[dict[str, Any]] = []
        splits = zone.config.climate_entities or [zone.config.climate_entity]
        active = inputs.active_profile or (zone.config.profiles[0] if zone.config.profiles else None)
        # Seuils effectifs (dérivés de la cible de zone) pour l'héritage des splits.
        if active is not None:
            active = _apply_target_temp(active, zone.config.target_temp)

        for ent in splits:
            st = self.hass.states.get(ent)
            split_cfg = zone.config.splits_config.get(ent, {})
            attrs = st.attributes if st else {}

            # Nom court : dernier segment du entity_id après le point, sans le préfixe domaine
            short_name = ent.split(".")[-1] if "." in ent else ent

            internal_temp = inputs.clim_internal_by_entity.get(ent)
            current_sp = _as_float(attrs.get(ATTR_TEMPERATURE)) if attrs else None
            current_swing = attrs.get(ATTR_SWING_MODE) if attrs else None
            hvac_mode = st.state if st else "unavailable"

            # target héritée : seuil_fin du sens actif du profil si non défini
            inherited_target: float | None = None
            if active:
                dir_ = zone.state.active_direction or inputs.clim_current_hvac_mode
                if dir_ == "cool":
                    inherited_target = active.seuil_fin_refroidissement
                elif dir_ == "heat":
                    inherited_target = active.seuil_fin_chauffage

            splits_data.append({
                "entity_id": ent,
                "name": short_name,
                "internal_temp": internal_temp,
                "current_setpoint": current_sp,
                "current_swing": current_swing,
                "hvac_mode": hvac_mode,
                "target": split_cfg.get("target"),          # None = hérité
                "power": split_cfg.get("power"),            # None = hérité
                "swing": split_cfg.get("swing"),            # None = hérité
                "effective_target": split_cfg.get("target") if split_cfg.get("target") is not None else inherited_target,
            })
        return splits_data


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _consensus_mode(modes: list[str]) -> str:
    """Mode hvac représentatif d'une zone multi-splits.

    Tous d'accord → ce mode. Désaccord → on privilégie cool puis heat (si un
    split chauffe/refroidit, la zone est considérée active dans ce sens), ce qui
    force la resynchronisation des splits en retard au tick suivant.
    """
    if not modes:
        return STATE_OFF
    uniq = set(modes)
    if len(uniq) == 1:
        return modes[0]
    if "cool" in uniq:
        return "cool"
    if "heat" in uniq:
        return "heat"
    return STATE_OFF


def _consensus_setpoint(setpoints: list[float]) -> float | None:
    """Consigne représentative. Splits alignés (écart < delta) → moyenne ;
    désaccord → None pour forcer la réémission (dans la limite du rate-limit)."""
    if not setpoints:
        return None
    if max(setpoints) - min(setpoints) < SETPOINT_NOOP_DELTA:
        return sum(setpoints) / len(setpoints)
    return None


def _is_echo_of_intent(zone: Zone, new_state: Any) -> bool:
    """Pure helper: True iff the device's post-debounce state matches what the
    zone last *intended* (hvac mode + setpoint + fan) — i.e. this state_changed
    is just the clim reflecting our own writes back at us.

    Value-based on purpose: polling integrations (Hitachi/Modbus) re-emit their
    state periodically with a *fresh* context, so the ContextTracker can't catch
    those echoes. By comparing the reported state to our recorded intent we stay
    robust regardless of which context produced the event. Whoever moved the
    unit, if it now matches what we want, it is not a manual override.

    Intent is recorded on every tick (even when the command is a no-op because
    the unit was already there), so `last_*_sent` reflects our desired state,
    not merely the last dispatched service call.
    """
    st = zone.state
    intent_mode = st.last_hvac_sent
    intent_sp = st.last_setpoint_sent
    if intent_mode is None and intent_sp is None:
        return False  # aucune intention établie → laisser le no-intent guard décider
    attrs = (new_state.attributes or {}) if new_state is not None else {}
    # Mode : si on a une intention de direction, l'état doit correspondre.
    if intent_mode is not None and new_state is not None and new_state.state != intent_mode:
        return False
    if intent_mode == "off":
        return True  # consigne et ventilation résiduelles : aucune intention en OFF
    # Consigne : pertinente seulement hors "off", et seulement en mono-split
    # (en multi-splits, last_setpoint_sent ne porte qu'un seul split → on se
    # contente alors du mode + ventilo).
    if (
        intent_mode != "off" and not zone.config.splits_config
        and len(zone.config.climate_entities) <= 1 and intent_sp is not None
    ):
        cur_sp = _as_float(attrs.get(ATTR_TEMPERATURE))
        # Tolérance = un cran d'arrondi de l'unité. Certaines clims "plafonnent"
        # une consigne d'attaque sous leur minimum effectif (ex. on commande 18,
        # l'unité retient 19) et re-signalent cette valeur au polling avec un
        # contexte neuf. Sans cette marge, ce simple arrondi matériel déclenchait
        # un faux override (incident cutover Hitachi du 2026-06-30, plancher 19).
        step = _as_float(attrs.get("target_temp_step")) or 0.0
        sp_tol = step + SETPOINT_NOOP_DELTA if step > SETPOINT_NOOP_DELTA else SETPOINT_NOOP_DELTA
        if cur_sp is None or abs(cur_sp - intent_sp) >= sp_tol:
            return False
    last_fan = st.last_fan_sent
    if last_fan is not None and attrs.get(ATTR_FAN_MODE) not in (None, last_fan):
        return False
    return True
