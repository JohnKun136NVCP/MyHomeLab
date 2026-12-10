"""Reglas de seguridad sobre los eventos de Frigate. Todo aquí es lógica pura (fácil de probar).

Un evento de Frigate trae: id, camera, label (person/car/…), start_time, end_time (None si
sigue), zones / entered_zones, top_score, sub_label, data.{recognized_license_plate,…}.

Detecta COMPORTAMIENTOS, no apariencias:
* loiter      — una persona se queda más de N segundos en una zona (merodeo)
* night       — persona en una cámara/zona a deshoras
* away        — persona cuando no hay nadie de la familia en casa
* restricted  — persona en una zona prohibida (azotea, patio de atrás…) a cualquier hora
* vehicle     — el mismo vehículo (placa, si Frigate la lee) o muchos autos que se detienen
                frente a la casa en poco tiempo
* basic       — el aviso de siempre: «persona en la cámara X» (cameras.notify_labels)
"""
from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass, field

LEVEL = {"basic": "info", "night": "warning", "loiter": "warning", "vehicle": "warning",
         "restricted": "critical", "away": "critical", "climb": "critical",
         "tamper": "critical", "offline": "warning", "moved": "warning"}
TITLE = {"loiter": "🚶 Merodeo", "night": "🌙 Persona a deshoras", "away": "🏠 Persona y no hay nadie en casa",
         "restricted": "⛔ Persona en zona prohibida", "vehicle": "🚗 Vehículo que regresa", "basic": "📷 Detección",
         "climb": "🧗 Posible persona trepando", "tamper": "🙈 Cámara tapada", "moved": "↪️ Cámara movida",
         "offline": "📴 Cámara sin imagen"}


def in_window(now: dt.datetime | dt.time, start: str, end: str) -> bool:
    """¿now está entre start y end (HH:MM)? Admite cruzar la medianoche (23:00–06:00)."""
    s = dt.time(*map(int, start.split(":")))
    e = dt.time(*map(int, end.split(":")))
    t = now.time() if isinstance(now, dt.datetime) else now
    return s <= t < e if s <= e else (t >= s or t < e)


@dataclass
class Alert:
    rule: str
    camera: str
    event_id: str
    label: str
    zone: str = ""
    detail: str = ""
    ts: float = field(default_factory=time.time)

    @property
    def level(self) -> str:
        return LEVEL.get(self.rule, "warning")

    @property
    def title(self) -> str:
        return f"{TITLE.get(self.rule, self.rule)} · {self.camera}" + (f" ({self.zone})" if self.zone else "")


class Engine:
    """cfg = config/vigia.yml ya leído (ver config/vigia.example.yml)."""

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg or {}
        self.fired: dict[tuple, float] = {}           # (regla, cámara, zona|evento) → cuándo
        self.vehicles: dict[str, list[float]] = {}     # cámara|placa → horas en que se vio
        self.home: bool | None = None                  # ¿hay alguien de la familia en casa?

    # ------------------------------------------------------------- ayudas
    def cam(self, name: str) -> dict:
        return (self.cfg.get("cameras") or {}).get(name) or {}

    def zone(self, cam: str, z: str) -> dict:
        return (self.cam(cam).get("zones") or {}).get(z) or {}

    def muted(self, rule: str, cam: str) -> bool:
        m = self.cfg.get("mute") or []
        return rule in m or f"{rule}:{cam}" in m or cam in m

    def _once(self, key: tuple, cooldown: float, now: float) -> bool:
        if key in self.fired and now - self.fired[key] < cooldown:
            return False
        self.fired[key] = now
        if len(self.fired) > 5000:
            for k in sorted(self.fired, key=self.fired.get)[:2500]:
                self.fired.pop(k, None)
        return True

    # -------------------------------------------------------------- reglas
    def evaluate(self, e: dict, now: float | None = None, local: dt.datetime | None = None) -> list[Alert]:
        now = now or time.time()
        local = local or dt.datetime.fromtimestamp(now)
        cam, label, eid = e.get("camera", ""), e.get("label", ""), e.get("id", "")
        zones = list(dict.fromkeys((e.get("entered_zones") or []) + (e.get("zones") or [])))
        out: list[Alert] = []
        cool = float(self.cfg.get("cooldown", 300))
        c = self.cam(cam)
        if c.get("ignore"):
            return out
        min_score = float(c.get("min_score", self.cfg.get("min_score", 0.65)))
        score = float(e.get("top_score") or (e.get("data") or {}).get("top_score") or e.get("score") or 0)
        if score and score < min_score:
            return out

        if label == "person":
            dur = (e.get("end_time") or now) - float(e.get("start_time") or now)
            # merodeo: por zona (o la cámara entera con cameras.X.loiter)
            for z in zones or [""]:
                lim = self.zone(cam, z).get("loiter") if z else c.get("loiter")
                if lim and dur >= float(lim) and not self.muted("loiter", cam) \
                        and self._once(("loiter", cam, eid, z), 10**9, now):
                    out.append(Alert("loiter", cam, eid, label, z, f"Lleva {int(dur)} s (límite {int(lim)} s)."))
            # zona prohibida
            for z in zones:
                if self.zone(cam, z).get("restricted") and not self.muted("restricted", cam) \
                        and self._once(("restricted", cam, z), cool, now):
                    out.append(Alert("restricted", cam, eid, label, z, "Nadie debería estar ahí."))
            # a deshoras
            night = self.cfg.get("night") or {}
            if night and (c.get("night", True)) and in_window(local, night.get("start", "23:00"), night.get("end", "06:00")) \
                    and not self.muted("night", cam):
                zs = [z for z in zones if self.zone(cam, z).get("night", True)] if zones else [""]
                if zs and self._once(("night", cam, ""), cool, now):
                    out.append(Alert("night", cam, eid, label, zs[0], f"A las {local:%H:%M}."))
            # casa sola
            if self.home is False and c.get("away", True) and not self.muted("away", cam) \
                    and self._once(("away", cam, ""), cool, now):
                out.append(Alert("away", cam, eid, label, zones[0] if zones else "",
                                 "Ningún celular de la familia está conectado a la Wi-Fi."))

        if label in ("car", "motorcycle", "truck") and not self.muted("vehicle", cam):
            v = self.cfg.get("vehicles") or {}
            plate = ((e.get("data") or {}).get("recognized_license_plate") or
                     (e.get("recognized_license_plate") or "") or "")
            if isinstance(plate, (list, tuple)):
                plate = plate[0] if plate else ""
            stopped = (e.get("end_time") or now) - float(e.get("start_time") or now) >= float(v.get("min_stop", 20))
            if plate or stopped:
                key = f"{cam}|{plate}" if plate else cam
                win = float(v.get("window_min", 60)) * 60
                seen = [t for t in self.vehicles.get(key, []) if now - t < win]
                if eid not in self.vehicles.get(f"ids|{key}", []):
                    seen.append(now)
                    self.vehicles.setdefault(f"ids|{key}", []).append(eid)
                    self.vehicles[f"ids|{key}"] = self.vehicles[f"ids|{key}"][-50:]
                self.vehicles[key] = seen
                need = int(v.get("plate_repeat", 3) if plate else v.get("stops", 4))
                if len(seen) >= need and self._once(("vehicle", key, ""), win, now):
                    out.append(Alert("vehicle", cam, eid, label, "",
                                     (f"La placa {plate} pasó {len(seen)} veces" if plate else
                                      f"{len(seen)} vehículos se detuvieron") + f" en {int(win // 60)} min."))

        basic = set(self.cfg.get("notify_labels") or [])
        if label in basic and not out and not self.muted("basic", cam) \
                and self._once(("basic", cam, label), float(self.cfg.get("basic_cooldown", cool)), now):
            out.append(Alert("basic", cam, eid, label, zones[0] if zones else "", ""))
        return out
