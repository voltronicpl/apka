"""Sekurak – alarmy na telefon przez apkę Sekurak i Companion App."""

from __future__ import annotations

import asyncio
from collections import deque
from time import time as _now_ts
import logging
import secrets
from uuid import uuid4
from typing import Any
from urllib.parse import quote

from aiohttp import web

from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util import dt as dt_util

from .const import (
    ACTION_START,
    ACTION_STOP,
    ACTION_OFF_DOMAINS,
    CONF_ALARM_ACTIONS,
    CONF_ARM_CODE,
    CONF_AUTO_DELAY,
    CONF_AUTO_ON,
    CONF_AUTO_TRACKERS,
    DEFAULT_AUTO_DELAY,
    CONF_ARM_ENTITY,
    SENSOR_ACTIONS,
    CONF_EXIT_DELAY,
    CONF_SENSORS,
    DEFAULT_EXIT_DELAY,
    MANUAL_SOURCE,
    CONF_EXTERNAL,
    CONF_NOTIFY,
    CONF_SECRET,
    DEFAULT_EXTERNAL,
    DOMAIN,
    ONE_TIME_TTL,
    LEGACY_HELPERS,
    TURN_OFF_DOMAINS,
    PACKAGE,
    SIGNAL_UPDATE,
    TRIGGER_TYPES,
    is_armed,
    sensor_active,
    TYPES,
    conf_entities,
    fix_external,
)

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.SWITCH, Platform.BUTTON]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Karta „Sekurak” w lewym menu (czujniki, czuwanie)."""
    from .panel import async_setup_panel

    await async_setup_panel(hass)
    return True


def build_webhook_url(hass: HomeAssistant, external: str, webhook_id: str) -> str:
    """Adres webhooka z zewnątrz: pole z opcji, inaczej z HA (zewnętrzny / Nabu Casa),
    a w ostateczności lokalny."""
    path = webhook.async_generate_path(webhook_id)
    if external:
        return f"{external.rstrip('/')}{path}"
    try:
        return get_url(hass, allow_internal=False, allow_cloud=True, prefer_external=True) + path
    except NoURLAvailableError:
        return webhook.async_generate_url(hass, webhook_id)


class Sekurak:
    """Stan alarmów jednej konfiguracji + wysyłka do telefonu."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.active: dict[str, bool] = {t: False for t in TYPES}
        self._unsubs: list = []
        # jednorazowy webhook: losowe ID na czas alarmu, kasowane po wyciszeniu / max 15 min
        self.one_time_id: str | None = None
        self._expire_unsub = None
        # czuwanie alarmu: do kiedy trwa czas na wyjście (monotonic), zaplanowane sprawdzenie
        self._in_exit: bool = False
        # encje odpalone przy alarmie (typ -> encje), gaszone po wyciszeniu
        self._fired: dict[str, set[str]] = {}
        # auto-uzbrojenie: zaplanowane uzbrojenie po wyjściu wszystkich
        self._auto_unsub = None
        self.auto_at: float | None = None  # timestamp (UTC) planowanego uzbrojenia
        self._was_away = False
        # czuwanie: czas na wyjście minął, gdy centrala jeszcze odliczała ("arming")
        self._check_on_armed = False
        # ostatnie zdarzenia (przeżywają przeładowanie wpisu)
        self.events: deque = hass.data.setdefault(f"{DOMAIN}_events", {}).setdefault(
            entry.entry_id, deque(maxlen=30)
        )
        self._exit_unsub = None

    @property
    def sensors(self) -> list[dict]:
        return list(self.options.get(CONF_SENSORS, []) or [])

    @property
    def options(self) -> dict[str, Any]:
        return {**self.entry.data, **self.entry.options}

    @property
    def external_base(self) -> str:
        return fix_external(self.options.get(CONF_EXTERNAL, DEFAULT_EXTERNAL))

    # ---------- jednorazowy webhook ----------
    @callback
    def _ensure_one_time(self) -> str:
        """Losowe ID webhooka na ten alarm. Wspólne dla typów, które dzwonią naraz."""
        if self.one_time_id is None:
            wid = f"sekurak_{secrets.token_urlsafe(24)}"
            webhook.async_register(
                self.hass, DOMAIN, f"Sekurak ({self.entry.title})", wid,
                self.handle_webhook, allowed_methods=["POST"],
            )
            self.one_time_id = wid
            self._expire_unsub = async_call_later(self.hass, ONE_TIME_TTL, self._expire)
            _LOGGER.info("Sekurak: nowy jednorazowy webhook (ważny %s s)", ONE_TIME_TTL)
        return self.one_time_id

    @callback
    def _drop_one_time(self) -> None:
        if self._expire_unsub:
            self._expire_unsub()
            self._expire_unsub = None
        if self.one_time_id:
            webhook.async_unregister(self.hass, self.one_time_id)
            _LOGGER.info("Sekurak: jednorazowy webhook skasowany")
            self.one_time_id = None

    @callback
    def _expire(self, _now) -> None:
        self._expire_unsub = None
        self._drop_one_time()

    def url_for(self, wid: str) -> str:
        return build_webhook_url(self.hass, self.external_base, wid)

    def url_local_for(self, wid: str) -> str:
        return webhook.async_generate_url(self.hass, wid, allow_external=False)

    # ---------- wysyłka do telefonu ----------
    async def _send(
        self, action: str, typ: str, wid: str | None = None, source: str | None = None
    ) -> None:
        notify = self.options[CONF_NOTIFY].removeprefix("notify.")
        parts = [f"typ:{typ}"]
        if source:
            # nazwa czujnika wpisana w Konfiguruj – apka pokazuje ją na ekranie alarmu
            parts.append(f"czujnik:{quote(source, safe='')}:urlencoded")
        if wid:
            # jednorazowy adres wyciszenia jedzie razem z alarmem
            url = self.url_for(wid)
            parts.append(f"webhook:{quote(url, safe='')}:urlencoded")
            try:
                local = self.url_local_for(wid)
                if local != url:
                    parts.append(f"webhook2:{quote(local, safe='')}:urlencoded")
            except Exception:  # noqa: BLE001 – brak adresu lokalnego
                pass
        secret = (self.options.get(CONF_SECRET) or "").strip()
        if secret:
            parts.append(f"secret:{secret}")
        await self.hass.services.async_call(
            "notify",
            notify,
            {
                "message": "command_broadcast_intent",
                "data": {
                    "intent_action": action,
                    "intent_package_name": PACKAGE,
                    "intent_extras": ",".join(parts),
                    "priority": "high",
                    "ttl": 0,
                },
            },
            blocking=False,
        )

    async def async_start(self, typ: str, source: str | None = None) -> None:
        """Włącz alarm typu. START idzie 2x co 3 s (jak w starej automatyzacji),
        powtórka leci w tle, żeby nie blokować przycisku/usługi.
        Gdy typ już dzwoni, a odpalił kolejny czujnik – jeden START z jego nazwą
        (apka dopisze nazwę, nie zacznie dzwonić od nowa)."""
        if self.active.get(typ):
            if source and self.one_time_id:
                await self._send(ACTION_START, typ, self.one_time_id, source)
            return
        self._set(typ, True)
        await self._send(ACTION_START, typ, self._ensure_one_time(), source)
        self.hass.async_create_background_task(
            self._repeat_start(typ, source), f"sekurak_repeat_{typ}"
        )

    async def _repeat_start(self, typ: str, source: str | None) -> None:
        await asyncio.sleep(3)
        if self.active.get(typ) and self.one_time_id:
            await self._send(ACTION_START, typ, self.one_time_id, source)

    async def async_stop(self, typ: str, notify_phone: bool = True) -> None:
        """Wyłącz alarm typu (z HA albo po wyciszeniu na telefonie)."""
        was = self.active.get(typ)
        self._set(typ, False)
        if was and notify_phone:
            await self._send(ACTION_STOP, typ)
        await self._actions_off(typ)

    # ---------- dodatkowe encje przy alarmie (syrena, skrypt, ...) ----------
    def _actions_for(self, sensor: dict) -> list[str]:
        ents: list[str] = []
        if sensor.get("typ") == "alarm":
            ents += list(self.options.get(CONF_ALARM_ACTIONS) or [])
        ents += list(sensor.get(SENSOR_ACTIONS) or [])
        return [e for e in dict.fromkeys(ents) if isinstance(e, str) and "." in e]

    async def _actions_on(self, typ: str, ents: list[str]) -> None:
        for ent in ents:
            domain = ent.split(".", 1)[0]
            if domain in ("script", "scene"):
                svc, d = (domain, "turn_on")
            elif domain == "automation":
                svc, d = ("automation", "trigger")
            elif domain in ("button", "input_button"):
                svc, d = (domain, "press")
            else:
                svc, d = ("homeassistant", "turn_on")
            _LOGGER.info("Sekurak: alarm %s – odpalam %s", typ, ent)
            try:
                await self.hass.services.async_call(svc, d, {"entity_id": ent}, blocking=False)
            except Exception:  # noqa: BLE001 – jedna zła encja nie może zablokować alarmu
                _LOGGER.exception("Sekurak: nie udało się odpalić %s", ent)
                continue
            if domain in ACTION_OFF_DOMAINS:
                self._fired.setdefault(typ, set()).add(ent)

    async def _actions_off(self, typ: str) -> None:
        for ent in sorted(self._fired.pop(typ, set())):
            _LOGGER.info("Sekurak: koniec alarmu %s – gaszę %s", typ, ent)
            try:
                await self.hass.services.async_call(
                    "homeassistant", "turn_off", {"entity_id": ent}, blocking=False
                )
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Sekurak: nie udało się zgasić %s", ent)

    async def _trigger(self, sensor: dict) -> None:
        """Czujnik odpalił: alarm na fon + jego encje (wspólne dla Alarmu i własne)."""
        typ = sensor["typ"]
        await self.async_start(typ, sensor.get("name"))
        ents = self._actions_for(sensor)
        if ents:
            await self._actions_on(typ, ents)

    def _set(self, typ: str, value: bool) -> None:
        self.active[typ] = value
        if not any(self.active.values()):
            self._drop_one_time()
        async_dispatcher_send(self.hass, SIGNAL_UPDATE.format(self.entry.entry_id))

    # ---------- encje wyzwalające ----------
    # ---------- czuwanie alarmu ----------
    @property
    def arm_entity(self) -> str | None:
        return self.options.get(CONF_ARM_ENTITY) or None

    @property
    def exit_delay(self) -> int:
        try:
            return int(self.options.get(CONF_EXIT_DELAY, DEFAULT_EXIT_DELAY))
        except (TypeError, ValueError):
            return DEFAULT_EXIT_DELAY

    def alarm_allowed(self) -> bool:
        """Czujniki typu Alarm działają tylko przy uzbrojonym czuwaniu, po czasie na wyjście.
        Brak encji czuwania = działają zawsze."""
        ent = self.arm_entity
        if not ent:
            return True
        st = self.hass.states.get(ent)
        if not is_armed(st.state if st else None):
            return False
        return not self._in_exit

    @callback
    def _cancel_exit(self) -> None:
        self._in_exit = False
        if self._exit_unsub:
            self._exit_unsub()
            self._exit_unsub = None

    @callback
    def log(self, name: str, entity: str, state: str | None, wynik: str) -> None:
        self.events.appendleft(
            {"t": _now_ts(), "name": name, "entity_id": entity, "state": state, "wynik": wynik}
        )

    def _arm_state(self) -> str:
        st = self.hass.states.get(self.arm_entity) if self.arm_entity else None
        return st.state if st else "brak encji"

    @callback
    def _armed(self) -> None:
        """Uzbrojono: odlicz czas na wyjście, potem sprawdź wszystkie czujniki Alarmu."""
        self._cancel_exit()
        self._cancel_auto()
        self._check_on_armed = False
        delay = max(0, self.exit_delay)
        self._in_exit = delay > 0
        _LOGGER.info("Sekurak: uzbrojono, czas na wyjście %s s", delay)
        self.log("Czuwanie", self.arm_entity or "", self._arm_state(), f"start czasu na wyjście ({delay} s)")
        self._exit_unsub = async_call_later(self.hass, delay, self._check_after_exit)

    @callback
    def _check_after_exit(self, _now) -> None:
        self._exit_unsub = None
        self._in_exit = False
        if self.arm_entity and not is_armed(self._arm_state()):
            # centrala jeszcze odlicza swoje (arming) – sprawdzimy, gdy się uzbroi
            self._check_on_armed = self._arm_state() == "arming"
            return
        self._check_on_armed = False
        self.log("Czuwanie", self.arm_entity or "", self._arm_state(), "koniec czasu na wyjście – czuwa")
        for s in self.sensors:
            if s.get("typ") != "alarm":
                continue
            st = self.hass.states.get(s["entity_id"])
            if sensor_active(st.state if st else None, bool(s.get("invert"))):
                _LOGGER.info("Sekurak: po uzbrojeniu %s w złym stanie -> alarm", s["entity_id"])
                self.log(s.get("name", ""), s["entity_id"], st.state if st else None,
                         "alarm wysłany (zły stan po uzbrojeniu)")
                self.hass.async_create_task(self._trigger(s))

    # ---------- auto-uzbrojenie (wszyscy wyszli z domu) ----------
    @property
    def auto_trackers(self) -> list[str]:
        return [e for e in self.options.get(CONF_AUTO_TRACKERS) or [] if isinstance(e, str)]

    @property
    def auto_enabled(self) -> bool:
        return bool(self.options.get(CONF_AUTO_ON)) and bool(self.auto_trackers)

    @property
    def auto_delay(self) -> int:
        try:
            return max(0, int(self.options.get(CONF_AUTO_DELAY, DEFAULT_AUTO_DELAY)))
        except (TypeError, ValueError):
            return DEFAULT_AUTO_DELAY

    def everyone_away(self) -> bool:
        """Wszyscy wybrani znani i poza domem (unknown/unavailable = nie wiadomo -> nie uzbrajaj)."""
        if not self.auto_trackers:
            return False
        for ent in self.auto_trackers:
            st = self.hass.states.get(ent)
            if st is None or st.state in ("home", "unknown", "unavailable"):
                return False
        return True

    @callback
    def _cancel_auto(self) -> None:
        self.auto_at = None
        if self._auto_unsub:
            self._auto_unsub()
            self._auto_unsub = None

    @callback
    def _schedule_auto(self) -> None:
        if self._auto_unsub:
            return
        delay = self.auto_delay
        self.auto_at = dt_util.utcnow().timestamp() + delay
        _LOGGER.info("Sekurak: wszyscy wyszli – uzbrajam za %s s", delay)
        self._auto_unsub = async_call_later(self.hass, delay, self._auto_fire)

    @callback
    def _auto_fire(self, _now) -> None:
        self._auto_unsub = None
        self.auto_at = None
        if not self.auto_enabled or not self.everyone_away():
            return
        self.log("Auto-uzbrojenie", self.arm_entity or "", None, "wszyscy poza domem – uzbrajam")
        self.hass.async_create_task(self.async_arm())

    async def async_arm(self) -> bool:
        """Uzbraja encję czuwania (centrala: arm away, input_boolean/switch: on)."""
        ent = self.arm_entity
        if not ent:
            _LOGGER.warning("Sekurak: auto-uzbrojenie – brak encji czuwania")
            return False
        st = self.hass.states.get(ent)
        if is_armed(st.state if st else None):
            return False
        domain = ent.split(".", 1)[0]
        if domain == "alarm_control_panel":
            data = {"entity_id": ent}
            if self.options.get(CONF_ARM_CODE):
                data["code"] = str(self.options[CONF_ARM_CODE])
            svc = ("alarm_control_panel", "alarm_arm_away", data)
        elif domain in ("input_boolean", "switch"):
            svc = (domain, "turn_on", {"entity_id": ent})
        else:
            _LOGGER.warning("Sekurak: %s nie da się uzbroić z HA", ent)
            return False
        _LOGGER.info("Sekurak: auto-uzbrojenie %s", ent)
        try:
            await self.hass.services.async_call(*svc, blocking=False)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Sekurak: nie udało się uzbroić %s", ent)
            return False
        return True

    @callback
    def _listen_presence(self) -> None:
        if not self.auto_enabled:
            return

        # uzbrajamy tylko przy przejściu "ktoś w domu" -> "wszyscy poza domem"
        # (rozbrojenie zdalne, gdy wszyscy są poza domem, nie zostanie nadpisane)
        self._was_away = self.everyone_away()

        @callback
        def _presence(event: Event) -> None:
            away = self.everyone_away()
            if away and not self._was_away:
                st = self.hass.states.get(self.arm_entity) if self.arm_entity else None
                if not is_armed(st.state if st else None):
                    self._schedule_auto()
            elif not away:
                if self._auto_unsub:
                    _LOGGER.info("Sekurak: ktoś wrócił – nie uzbrajam")
                self._cancel_auto()
            self._was_away = away

        self._unsubs.append(
            async_track_state_change_event(self.hass, self.auto_trackers, _presence)
        )

    # ---------- czujniki ----------
    @callback
    def async_listen(self) -> None:
        self._listen_presence()
        by_entity: dict[str, list[dict]] = {}
        for s in self.sensors:
            if s.get("entity_id") and s.get("typ") in TYPES:
                by_entity.setdefault(s["entity_id"], []).append(s)

        @callback
        def _changed(event: Event) -> None:
            new = event.data.get("new_state")
            old = event.data.get("old_state")
            nst = new.state if new else None
            ost = old.state if old else None
            if nst == ost:
                return  # zmiana samych atrybutów
            for s in by_entity.get(event.data["entity_id"], []):
                inv = bool(s.get("invert"))
                name = s.get("name", "")
                if not sensor_active(nst, inv):
                    self.log(name, s["entity_id"], nst, "spoczynek – bez alarmu")
                    continue
                if old is not None and sensor_active(ost, inv):
                    self.log(name, s["entity_id"], nst, "dalej alarmowy – bez nowego alarmu")
                    continue  # tylko zmiana na stan alarmowy
                typ = s["typ"]
                if typ == "alarm" and not self.alarm_allowed():
                    if not is_armed(self._arm_state()):
                        why = f"zignorowane: rozbrojone (czuwanie: {self._arm_state()})"
                    else:
                        why = "zignorowane: czas na wyjście"
                    _LOGGER.info("Sekurak: %s (%s) %s", name, s["entity_id"], why)
                    self.log(name, s["entity_id"], nst, why)
                    continue
                _LOGGER.info("Sekurak: %s (%s) -> %s", name, s["entity_id"], typ)
                self.log(name, s["entity_id"], nst, f"alarm wysłany ({TYPES.get(typ, typ)})")
                self.hass.async_create_task(self._trigger(s))

        if by_entity:
            self._unsubs.append(
                async_track_state_change_event(self.hass, list(by_entity), _changed)
            )

        arm = self.arm_entity
        if arm:
            @callback
            def _arm_changed(event: Event) -> None:
                new = event.data.get("new_state")
                old = event.data.get("old_state")
                nst = new.state if new else None
                ost = old.state if old else None
                if nst == ost:
                    return
                now_armed = is_armed(nst)
                was_armed = is_armed(ost)
                panel = arm.startswith("alarm_control_panel.")
                if panel and nst == "arming":
                    # centrala zaczęła swój czas na wyjście – nasz liczymy od teraz
                    self._armed()
                elif now_armed and not was_armed:
                    if panel and ost == "arming":
                        # czas na wyjście już leci od "arming"
                        if self._check_on_armed:
                            self._check_after_exit(None)
                        elif not self._exit_unsub:
                            self._armed()  # np. restart HA w trakcie "arming"
                    else:
                        self._armed()
                elif not now_armed:
                    self._check_on_armed = False
                    self._cancel_exit()
                    self.log("Czuwanie", arm, nst, "rozbrojone")

            self._unsubs.append(async_track_state_change_event(self.hass, [arm], _arm_changed))
            st = self.hass.states.get(arm)
            if is_armed(st.state if st else None):
                # już uzbrojone przy starcie integracji – bez czasu na wyjście
                self._in_exit = False

    # ---------- webhook z telefonu (wyciszenie) ----------
    async def handle_webhook(
        self, hass: HomeAssistant, webhook_id: str, request: web.Request
    ) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            body = {}
        typy = [t for t in (body.get("typy") or []) if t in TYPES]
        _LOGGER.info("Sekurak: webhook wyciszenia, typy: %s", typy or "test")
        if typy:
            self.log("Telefon", "", None, "wyciszono: " + ", ".join(TYPES.get(t, t) for t in typy))
        for typ in typy:
            # telefon już wyciszył – nie wysyłamy mu STOP
            await self.async_stop(typ, notify_phone=False)
            await self._turn_off_sources(typ)
        if typy:
            # adres był jednorazowy – po wyciszeniu przestaje działać
            self._drop_one_time()
        return web.json_response({"sekurak": "ok", "wyciszone": typy})

    async def _turn_off_sources(self, typ: str) -> None:
        """Gasi przełączniki (input_boolean/switch), które odpaliły ten typ, + stare z YAML.
        Odwróconych nie ruszamy (dla nich "spoczynek" to on)."""
        ents = [
            s["entity_id"] for s in self.sensors
            if s.get("typ") == typ and not s.get("invert") and s.get("entity_id")
        ]
        if typ in LEGACY_HELPERS:
            ents.append(LEGACY_HELPERS[typ])
        for ent in dict.fromkeys(ents):
            domain = ent.split(".", 1)[0]
            st = self.hass.states.get(ent)
            if domain not in TURN_OFF_DOMAINS or st is None or st.state != "on":
                continue
            _LOGGER.info("Sekurak: wyciszono %s – gaszę %s", typ, ent)
            await self.hass.services.async_call(
                domain, "turn_off", {"entity_id": ent}, blocking=False
            )

    @callback
    def async_unload(self) -> None:
        self._drop_one_time()
        self._cancel_exit()
        self._cancel_auto()
        for u in self._unsubs:
            u()
        self._unsubs.clear()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    _migrate_sensors(hass, entry)
    sek = Sekurak(hass, entry)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = sek

    # Brak stałego webhooka – każdy alarm dostaje własny, losowy, jednorazowy.
    sek.async_listen()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


def _migrate_sensors(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Stare pola "encje_<typ>" -> lista czujników (nazwa = nazwa encji z HA)."""
    opts = dict(entry.options)
    if CONF_SENSORS in opts:
        return
    sensors: list[dict] = []
    for typ in TRIGGER_TYPES:
        for ent in opts.get(conf_entities(typ), []) or []:
            st = hass.states.get(ent)
            name = (st.name if st else None) or ent
            sensors.append(
                {"id": uuid4().hex, "entity_id": ent, "name": name, "typ": typ, "invert": False}
            )
    if not sensors and not any(k.startswith("encje_") for k in opts):
        return
    for typ in TRIGGER_TYPES:
        opts.pop(conf_entities(typ), None)
    opts[CONF_SENSORS] = sensors
    _LOGGER.info("Sekurak: przeniesiono %s czujników do nowej listy", len(sensors))
    hass.config_entries.async_update_entry(entry, options=opts)


async def _reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        sek: Sekurak = hass.data[DOMAIN].pop(entry.entry_id)
        sek.async_unload()
    return ok
