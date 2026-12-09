"""Constants for the Climate Manager integration."""

from __future__ import annotations

from typing import ClassVar

from homeassistant.const import Platform

DOMAIN = "climate_manager"

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.BUTTON,
]

UPDATE_INTERVAL_SECONDS = 30

# ConfigEntry.data keys
CONF_PRESENCE_ENTITY = "presence_entity"
CONF_PRESENCE_ABSENT_STATES = "presence_absent_states"
# Interrupteur maître : quand False, le composant lit tout (températures, états
# des splits) et alimente la carte, mais N'ENVOIE AUCUNE commande aux clims
# (mode observation). Le seed LOKRIS démarre à False pour voir le rendu sans
# rien piloter ; defaut True partout ailleurs (comportement historique).
CONF_CONTROL_ENABLED = "control_enabled"

# Mode pendule : le cycle reste engagé cible atteinte. En froid, relâchement
# par consigne ; en chaud Hitachi, OFF réel temporisé (v1.4.24).
# Flag système (ConfigEntry.data).
CONF_PENDULUM_IDLE = "pendulum_idle"
DEFAULT_PENDULUM_IDLE = False

# Prise-en-main manuelle : jusqu'au reset du matin (True) plutôt qu'un timer.
# Clé par zone (chaque zone seed la fixe explicitement à True) ET défaut système
# du fork LOKRIS : les zones qui ne la fixent PAS (typiquement celles créées via
# le flow d'options, qui n'exposent pas ce flag) héritent de DEFAULT_OVERRIDE_
# UNTIL_RESET. Peut être surchargé globalement via ConfigEntry.data.
CONF_OVERRIDE_UNTIL_RESET = "override_until_reset"
DEFAULT_OVERRIDE_UNTIL_RESET = True

# Protection hors-gel (système — ConfigEntry.data, pas par zone)
CONF_FROST_PROTECTION_ENABLED = "frost_protection_enabled"
CONF_FROST_MIN_TEMP = "frost_min_temp"       # °C : déclenche le chauffage si T° moy. ≤ ce seuil
CONF_FROST_MAX_TEMP = "frost_max_temp"       # °C : déclenche la climatisation si T° moy. ≥ ce seuil
CONF_FROST_DURATION_MIN = "frost_duration_min"  # durée FIXE du cycle hors-gel (minutes)

DEFAULT_FROST_PROTECTION_ENABLED = True
DEFAULT_FROST_MIN_TEMP = 19.0   # hiver : chauffe si T° moy. bâtiment ≤ 19 °C (bâtiment armé)
DEFAULT_FROST_MAX_TEMP = 28.0   # été : climatise si T° moy. bâtiment ≥ 28 °C (bâtiment armé)
DEFAULT_FROST_DURATION_MIN = 120

# Sens global du groupe extérieur (système — ConfigEntry.data).
# TOUS les splits sont raccordés à UN seul groupe extérieur qui ne fait que froid
# OU chaud à un instant donné (jamais les deux). Le sens n'est donc PAS une
# décision de zone : c'est une décision bâtiment. Chaque zone ne peut ensuite
# qu'appeler le service autorisé (climatiser/chauffer) ou rester au repos —
# jamais partir dans le sens opposé, sinon le groupe se bloque.
CONF_SEASON_MODE = "season_mode"
SEASON_AUTO = "auto"       # le système choisit le sens sur la T° moyenne bâtiment
SEASON_SUMMER = "ete"      # override manuel : force le FROID
SEASON_WINTER = "hiver"    # override manuel : force le CHAUD
DEFAULT_SEASON_MODE = SEASON_AUTO

# Mode auto : bascule froid/chaud sur la T° moyenne bâtiment, avec une TRÈS large
# hystérésis (un groupe mono-compresseur n'aime pas les changements de sens
# fréquents — chaque bascule est disruptive). Entre les deux seuils, on garde le
# dernier sens choisi (mémoire persistée dans le runtime store).
SEASON_AUTO_COOL_ABOVE = 24.0   # T° moy. ≥ 24 °C → froid
SEASON_AUTO_HEAT_BELOW = 20.0   # T° moy. ≤ 20 °C → chaud

# Bascule de saison (froid ↔ chaud, manuelle ou auto) : toutes les cibles de zone
# repartent de cette valeur neutre et les cibles par split repassent en « hérité ».
# Sans ça, une cible d'été (25 °C) devenait une cible de CHAUFFE en hiver.
SEASON_CHANGE_NEUTRAL_TARGET = 22.0

# === Pré-refroidissement matinal (système — ConfigEntry.data) ===
#
# Problème résolu (analyse du 2026-08-26) : le gating par l'alarme coupe TOUT le
# bâtiment de ~18h à ~8h. Les bureaux du secteur chaud (Baptiste, Jonathan,
# Openspace, Salle Appel, Détente/Dev) passent la nuit à 26-27 °C avec des pics
# à 29-30 °C et les collègues arrivent à 26.2 °C, contre 23.4 °C au Bureau RDC.
# Le hors-gel aurait pu servir, mais il se déclenche sur la MOYENNE bâtiment,
# diluée par les pièces déjà fraîches : sur 10 nuits mesurées il n'a franchi le
# seuil de 28 °C qu'une seule fois.
#
# Le pré-refroidissement est donc une exception de gating CIBLÉE : sur une
# fenêtre horaire locale et une liste de zones explicites, `system_enabled` est
# forcé à True même bâtiment armé. Les zones régulent alors normalement (pendule
# inclus) vers `precool_target_temp` — ou leur propre cible si elle n'est pas
# renseignée. Hors fenêtre, le gating reprend et coupe les splits.
CONF_PRECOOL_ENABLED = "precool_enabled"
CONF_PRECOOL_START_HOUR = "precool_start_hour"    # heure LOCALE de début (float, 4.0 = 04:00)
CONF_PRECOOL_END_HOUR = "precool_end_hour"        # heure LOCALE de fin (float, 8.0 = 08:00)
CONF_PRECOOL_TARGET_TEMP = "precool_target_temp"  # °C ; None = cible propre de chaque zone
CONF_PRECOOL_WEEKDAYS = "precool_weekdays"        # list[int], 0 = lundi (jour d'OUVERTURE de la fenêtre)

DEFAULT_PRECOOL_ENABLED = False
DEFAULT_PRECOOL_START_HOUR = 4.0
DEFAULT_PRECOOL_END_HOUR = 8.0
# Lun-ven : on prépare les matins ouvrés, pas le week-end pour un bâtiment vide.
DEFAULT_PRECOOL_WEEKDAYS: list[int] = [0, 1, 2, 3, 4]

# Clé PAR ZONE : cette zone échappe-t-elle au gating pendant la fenêtre ?
# Portée par ZoneConfig (persistée dans entry.options), pilotable depuis la carte
# et depuis une entité switch dédiée. La fenêtre, elle, reste système : un seul
# groupe extérieur, donc démarrer les zones à des heures différentes ne ferait
# que multiplier les cycles du compresseur.
CONF_ZONE_PRECOOL = "precool"
DEFAULT_ZONE_PRECOOL = False

# Cible de zone (thermostat) : demi-bande d'hystérésis. La zone se stabilise à
# target_temp, engage le froid au-dessus de target+bande, le chaud en-dessous
# de target-bande. 1.0°C = réactif sans flip-flop (le pendule garde l'unité ON).
DEFAULT_TARGET_DEADBAND = 1.0

# Zone config keys
CONF_ZONES = "zones"
CONF_ZONE_ID = "id"
CONF_ZONE_NAME = "name"
CONF_CLIMATE_ENTITY = "climate_entity"
CONF_CLIMATE_ENTITIES = "climate_entities"
CONF_TEMPERATURE_SENSORS = "temperature_sensors"
CONF_SCHEDULE_ENTITY = "schedule_entity"
CONF_WINDOW_SENSORS = "window_sensors"
CONF_SEUIL_DEBUT_CHAUFFAGE = "seuil_debut_chauffage"
CONF_SEUIL_FIN_CHAUFFAGE = "seuil_fin_chauffage"
CONF_SEUIL_DEBUT_REFROIDISSEMENT = "seuil_debut_refroidissement"
CONF_SEUIL_FIN_REFROIDISSEMENT = "seuil_fin_refroidissement"
CONF_DUREE_STABILISATION_MIN = "duree_stabilisation_min"
CONF_DUREE_COOLDOWN_MIN = "duree_cooldown_min"
CONF_OVERRIDE_DUREE_MIN = "override_duree_min"
CONF_AGGRESSIVE_WHEN_ABSENT = "aggressive_when_absent"
CONF_AGGRESSIVITY = "aggressivity"          # legacy alias
CONF_POWER = "power"
CONF_FAN_INTENSITY = "fan_intensity"

DEFAULT_AGGRESSIVITY = "normal"
DEFAULT_POWER = "doux"          # intensité par défaut : douce (offset d'attaque le plus faible)
DEFAULT_FAN_INTENSITY = "doux"   # ventilation par défaut : basse (souffle discret)

# Defaults
DEFAULT_SEUIL_DEBUT_CHAUFFAGE = 19.5
DEFAULT_SEUIL_FIN_CHAUFFAGE = 21.0
DEFAULT_SEUIL_DEBUT_REFROIDISSEMENT = 26.5
DEFAULT_SEUIL_FIN_REFROIDISSEMENT = 25.0
DEFAULT_DUREE_STABILISATION_MIN = 60
DEFAULT_DUREE_COOLDOWN_MIN = 10
DEFAULT_OVERRIDE_DUREE_MIN = 30

# Hard limits
MIN_SEUIL = 5.0
MAX_SEUIL = 35.0
MIN_DUREE_MIN = 0
MAX_DUREE_MIN = 240
MIN_OVERRIDE_DUREE_MIN = 5
MAX_OVERRIDE_DUREE_MIN = 240

# Algorithme — bornes consigne envoyée à la clim
CLIM_MIN_SETPOINT = 18.0
CLIM_MAX_SETPOINT = 32.0

# Architecture D (juin 2026) : ATTAQUE pendant tout le RUNNING, STABILISATION
# quand seuil_fin atteint. Plus de CROISIERE ni APPROCHE. Daikin module
# elle-même via son inverter quand sa T° interne approche la consigne — on
# ne lui retire pas la marge nous-mêmes. Les offsets ne sont conservés ici que
# pour les tests historiques ; la valeur runtime vient de POWER_PROFILES.
OFFSET_ATTAQUE = 5.0
OFFSET_STABILISATION = 0.0

# Rate limiting
RATE_LIMIT_SECONDS = 60
SETPOINT_NOOP_DELTA = 0.5  # ne pas réémettre si delta < 0.5°C

# Context tracker window
CONTEXT_WINDOW_SECONDS = 30

# Override debounce — Daikin emits brief temperature flaps (X→Y→X) when its
# integration polls the unit, with both events on the same tick. Without
# debounce, the first event trips on_external_override before the second can
# resolve it. 2s is enough to coalesce the flap; UX impact on a real user
# action is invisible.
OVERRIDE_DEBOUNCE_SECONDS = 2

# Changement simultané sur plusieurs splits sans contexte HA : coupure de
# courant, retour du bus Modbus ou reboot de la passerelle, jamais une main
# humaine (incident 2026-12-09 08:30 : coupure secteur, 13 splits repassés en
# OFF en 50 ms, 9 zones figées en prise en main jusqu'au lendemain).
MASS_CHANGE_WINDOW_SECONDS = 5
MASS_CHANGE_MIN_ENTITIES = 3

# Mode boost
BOOST_DURATION_MIN = 15
BOOST_OFFSET = 5.0
# Ventilation max pendant le boost. Hitachi/Modbus expose auto/low/medium/high/top
# (la version Daikin utilisait "4"). On prend le cran le plus fort.
BOOST_FAN_MODE = "top"

# Swing : géré uniquement si la clim expose un mode confort dédié ("windnice"
# côté Daikin). Les splits Hitachi/Modbus n'ont que swing on/off → la capacité
# `supports_windnice` reste False et le composant ne touche jamais au swing
# (on laisse l'orientation manuelle des collègues tranquille).
DEFAULT_SWING_MODE = "windnice"

# Pas de consigne. Daikin = 0.5°C. Les splits Hitachi/Modbus du boulot ont un
# target_temp_step de 1.0 → on arrondit la consigne envoyée à l'entier. La vraie
# valeur est lue par tick sur l'attribut target_temp_step de chaque split
# (coordinator) ; cette constante n'est que le repli quand l'attribut manque.
DEFAULT_SETPOINT_STEP = 0.5


# === State machine ===

class ZoneState:
    """Valeurs possibles de l'état d'une zone."""

    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    STABILIZING = "stabilizing"
    COOLDOWN = "cooldown"
    SCHEDULE_OFF = "schedule_off"
    MANUAL_OVERRIDE_TIMED = "manual_override_timed"
    MANUAL_OVERRIDE_FREE = "manual_override_free"
    WINDOW_OPEN = "window_open"

    ALL: ClassVar[list[str]] = [
        IDLE, STARTING, RUNNING, STABILIZING, COOLDOWN,
        SCHEDULE_OFF, MANUAL_OVERRIDE_TIMED, MANUAL_OVERRIDE_FREE, WINDOW_OPEN,
    ]


class Regime:
    """Régime de pilotage actif."""

    NONE = "none"
    ATTAQUE = "attaque"
    STABILISATION = "stabilisation"
    BOOST = "boost"

    ALL: ClassVar[list[str]] = [NONE, ATTAQUE, STABILISATION, BOOST]


class ZoneMode:
    """Mode global d'une zone (sélecteur)."""

    AUTO = "auto"
    OFF = "off"
    BOOST = "boost"

    ALL: ClassVar[list[str]] = [AUTO, OFF, BOOST]


class SeasonMode:
    """Sens global du groupe extérieur (sélecteur système)."""

    AUTO = SEASON_AUTO
    SUMMER = SEASON_SUMMER
    WINTER = SEASON_WINTER

    ALL: ClassVar[list[str]] = [AUTO, SUMMER, WINTER]


class Power:
    """Puissance de pilotage : contrôle uniquement le décalage de consigne envoyé
    à la clim (= à quel point on demande à la clim de turbiner). Dissociée de la
    ventilation pour permettre 'puissance agressif + ventilation douce' (chambre
    enfant qui dort)."""

    DOUX = "doux"
    NORMAL = "normal"
    AGRESSIF = "agressif"
    ALL: ClassVar[list[str]] = [DOUX, NORMAL, AGRESSIF]


class FanIntensity:
    """Intensité de ventilation : contrôle uniquement le fan_mode envoyé.
    Indépendante de la Puissance."""

    DOUX = "doux"
    NORMAL = "normal"
    FORT = "fort"
    ALL: ClassVar[list[str]] = [DOUX, NORMAL, FORT]


# Backward-compat — anciennes zones avaient une seule clé `aggressivity`.
class Aggressivity:
    DOUX = "doux"
    NORMAL = "normal"
    AGRESSIF = "agressif"
    ALL: ClassVar[list[str]] = [DOUX, NORMAL, AGRESSIF]


# Offsets °C par régime, signe appliqué au moment du pilotage selon hvac_mode.
# "release" : offset pendule — consigne de relâchement quand la cible est atteinte.
# En cool : consigne = max(sonde, cible) + release (AU-DESSUS → split allumé mais idle).
# En heat, le maintien utilise désormais OFF réel (_emit_heat_pendulum).
# La cible borne la consigne : une sonde qui dérive avec la chauffe (30 °C pour une
# pièce à 26) ne peut plus entraîner la consigne avec elle (incident du 2026-10-08).
# Voir zone._release_setpoint.
POWER_PROFILES: dict[str, dict] = {
    "doux":     {"attaque": 2.0, "stabilisation": 1.0, "release": 2.0},
    "normal":   {"attaque": 5.0, "stabilisation": 1.5, "release": 3.0},
    "agressif": {"attaque": 7.0, "stabilisation": 2.0, "release": 4.0},
}

# fan_mode par régime. Valeurs Hitachi/Modbus : auto, low, medium, high, top
# (la version Daikin utilisait quiet/auto/1..5). "attaque" = ventilation pendant
# RUNNING, "stabilisation" = ventilation douce pendant la phase de maintien.
# Garde-fou du relâchement : dépassement de cet écart → butée 32 °C en froid,
# OFF immédiat en chaud même avant la fin du minimum allumé.
PENDULUM_RELEASE_HARD_OVERSHOOT = 1.0

# Hitachi en chauffe : une consigne basse ne met pas le split en veille tant
# que le groupe chauffe. Le maintien coupe donc réellement toute la zone.
# Le dépassement HARD_OVERSHOOT prime sur le minimum allumé ; les coupures
# explicites (fenêtre, alarme, zone OFF) restent également immédiates.
HEAT_MIN_ON_SECONDS = 15 * 60
HEAT_MIN_OFF_SECONDS = 15 * 60
# Mesure pièce absente : délai avant de couper une chauffe (redémarrage de HA).
ROOM_SENSOR_GRACE_SECONDS = 5 * 60
HEAT_APPROACH_BAND = 2.0
HEAT_APPROACH_HEADROOM = 1.0

FAN_PROFILES: dict[str, dict] = {
    "doux":   {"attaque": "low",  "stabilisation": "low"},
    "normal": {"attaque": "auto", "stabilisation": "low"},
    "fort":   {"attaque": "high", "stabilisation": "low"},
}
