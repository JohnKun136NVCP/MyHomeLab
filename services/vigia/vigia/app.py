"""Vigía: servicio web (:5080) + ciclos que leen Frigate y aplican las reglas."""
from __future__ import annotations

import base64
import contextlib
import csv
import datetime as dt
import hmac
import io
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

import uvicorn
import yaml
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from . import vision
from .rules import LEVEL, TITLE, Alert, Engine

log = logging.getLogger("vigia")
DATA = Path(os.environ.get("VIGIA_DATA", "/data"))
CONF = Path(os.environ.get("VIGIA_CONFIG", "/config/vigia.yml"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, rule TEXT, level TEXT, camera TEXT, zone TEXT,
    label TEXT, event_id TEXT, title TEXT, detail TEXT, description TEXT, snapshot TEXT,
    verdict TEXT DEFAULT ''          -- '' · real · falsa
);
CREATE INDEX IF NOT EXISTS alerts_ts ON alerts(ts);
"""


def load_cfg() -> dict:
    for p in (CONF, CONF.with_name("vigia.example.yml")):
        with contextlib.suppress(OSError, yaml.YAMLError):
            return yaml.safe_load(p.read_text()) or {}
    return {}


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def q(self, sql: str, args=()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args)]

    def x(self, sql: str, args=()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid


class Vigia:
    def __init__(self, cfg: dict | None = None, store: Store | None = None) -> None:
        self.cfg = cfg if cfg is not None else load_cfg()
        self.engine = Engine(self.cfg)
        self.store = store or Store(DATA / "vigia.db")
        self.snaps = DATA / "snapshots"
        self.snaps.mkdir(parents=True, exist_ok=True)
        self.tamper = vision.Tamper()
        self.frigate = (os.environ.get("FRIGATE_URL") or self.cfg.get("frigate_url") or "http://frigate:5000").rstrip("/")
        self.ollama = os.environ.get("OLLAMA_URL") or (self.cfg.get("ai") or {}).get("ollama_url", "")
        self.model = os.environ.get("OLLAMA_MODEL") or (self.cfg.get("ai") or {}).get("model", "")
        self.status: dict = {"frigate": "", "cameras": {}, "home_ts": 0}
        self._climb_checked: set[str] = set()
        self.stop = threading.Event()

    # ------------------------------------------------------------- Frigate
    def get(self, path: str, raw: bool = False, timeout: int = 10):
        with urllib.request.urlopen(self.frigate + path, timeout=timeout) as r:
            data = r.read()
        return data if raw else json.loads(data or b"null")

    def snapshot(self, e: dict) -> bytes:
        for p in (f"/api/events/{e.get('id')}/snapshot.jpg?bbox=1&h=720", f"/api/{e.get('camera')}/latest.jpg?h=720"):
            with contextlib.suppress(OSError):
                return self.get(p, raw=True)
        return b""

    def events_loop(self) -> None:
        while not self.stop.is_set():
            try:
                evs = self.get(f"/api/events?after={time.time() - 900:.0f}&limit=60") or []
                self.status["frigate"] = ""
                for e in reversed(evs):
                    self.handle_event(e)
            except Exception as ex:  # noqa: BLE001
                self.status["frigate"] = f"No pude leer Frigate ({self.frigate}): {ex}"
            self.stop.wait(float(self.cfg.get("poll_seconds", 5)))

    def handle_event(self, e: dict) -> list[int]:
        alerts = self.engine.evaluate(e)
        cam, eid = e.get("camera", ""), e.get("id", "")
        zones = (e.get("entered_zones") or []) + (e.get("zones") or [])
        climb_zone = next((z for z in zones if self.engine.zone(cam, z).get("climb")), None)
        jpg = b""
        if e.get("label") == "person" and climb_zone and eid not in self._climb_checked and vision.pose_available():
            self._climb_checked.add(eid)
            jpg = self.snapshot(e)
            if jpg and vision.detect_climb(jpg) and not self.engine.muted("climb", cam):
                alerts.append(Alert("climb", cam, eid, "person", climb_zone, "Brazos arriba y una pierna levantada."))
        return [self.save(a, e, jpg) for a in alerts]

    def save(self, a: Alert, e: dict | None = None, jpg: bytes = b"") -> int:
        jpg = jpg or (self.snapshot(e) if e else b"")
        name = ""
        if jpg:
            name = f"{int(a.ts)}-{a.camera}-{a.rule}-{secrets.token_hex(3)}.jpg"
            (self.snaps / name).write_bytes(jpg)
        desc = ""
        if jpg and a.rule != "basic" and self.ollama and self.model:
            desc = vision.describe(jpg, self.ollama, self.model)
        rid = self.store.x("INSERT INTO alerts (ts, rule, level, camera, zone, label, event_id, title, detail, "
                           "description, snapshot) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (a.ts, a.rule, a.level, a.camera, a.zone, a.label, a.event_id, a.title, a.detail, desc, name))
        log.info("%s %s", a.title, a.detail)
        self.prune()
        return rid

    def prune(self) -> None:
        keep = float(self.cfg.get("keep_days", 30)) * 86400
        for r in self.store.q("SELECT id, snapshot FROM alerts WHERE ts < ? AND verdict = ''", (time.time() - keep,)):
            with contextlib.suppress(OSError):
                if r["snapshot"]:
                    (self.snaps / r["snapshot"]).unlink()
            self.store.x("DELETE FROM alerts WHERE id=?", (r["id"],))

    # ------------------------------------------------------------- cámaras tapadas / movidas
    def cameras_loop(self) -> None:
        last_off: dict[str, float] = {}
        while not self.stop.is_set():
            try:
                stats = self.get("/api/stats") or {}
                cams = stats.get("cameras") or {}
                for cam, st in cams.items():
                    if self.engine.cam(cam).get("ignore"):
                        continue
                    info = self.status["cameras"].setdefault(cam, {})
                    info["fps"] = st.get("camera_fps", 0)
                    if not st.get("camera_fps"):
                        if time.time() - last_off.get(cam, 0) > 3600 and not self.engine.muted("offline", cam):
                            last_off[cam] = time.time()
                            self.save(Alert("offline", cam, "", "", "", "Frigate no recibe imagen: ¿sin luz, sin Wi-Fi o desconectada?"))
                        continue
                    with contextlib.suppress(OSError):
                        jpg = self.get(f"/api/{cam}/latest.jpg?h=360", raw=True)
                        s = vision.frame_stats(jpg)
                        info.update({k: round(v, 1) for k, v in s.items() if k in ("mean", "std", "edges")})
                        info["night"] = s["night"]
                        what = self.tamper.check(cam, s)
                        if what and not self.engine.muted(what, cam):
                            self.save(Alert(what, cam, "", "", "",
                                            "La imagen se ve lisa (negra, blanca o tapada)." if what == "tamper"
                                            else "La escena cambió y se quedó así: alguien la giró o la movió."), None, jpg)
            except Exception as ex:  # noqa: BLE001
                self.status["frigate"] = f"No pude leer Frigate ({self.frigate}): {ex}"
            self.stop.wait(float(self.cfg.get("tamper_seconds", 60)))

    def run(self) -> None:
        for t in (self.events_loop, self.cameras_loop):
            threading.Thread(target=t, name=t.__name__, daemon=True).start()

    # ------------------------------------------------------------- datos para la web
    def summary(self) -> dict:
        rows = self.store.q("SELECT rule, verdict, COUNT(*) n FROM alerts GROUP BY rule, verdict")
        per: dict[str, dict] = {}
        for r in rows:
            p = per.setdefault(r["rule"], {"total": 0, "real": 0, "falsa": 0})
            p["total"] += r["n"]
            if r["verdict"]:
                p[r["verdict"]] += r["n"]
        return {"frigate": self.frigate, "error": self.status["frigate"], "cameras": self.status["cameras"],
                "home": self.engine.home, "home_ts": self.status["home_ts"], "rules": per,
                "pose": vision.pose_available(), "ai": bool(self.ollama and self.model), "model": self.model,
                "titles": TITLE, "levels": LEVEL}


# ======================================================================= web
def make_app(v: Vigia) -> Starlette:
    token = os.environ.get("VIGIA_TOKEN", "")
    user, pw = os.environ.get("VIGIA_USER", "admin"), os.environ.get("VIGIA_PASSWORD", "")

    def ok_token(req: Request) -> bool:
        h = req.headers.get("authorization", "")
        if token and hmac.compare_digest(h, f"Bearer {token}"):
            return True
        if pw and h.startswith("Basic "):
            with contextlib.suppress(ValueError):
                u, _, p = base64.b64decode(h[6:]).decode().partition(":")
                return hmac.compare_digest(u, user) and hmac.compare_digest(p, pw)
        return not token and not pw          # sin credenciales configuradas: abierto (solo LAN)

    def guard(fn):
        async def w(req: Request):
            if not ok_token(req):
                return Response("Necesita usuario y contraseña", 401, {"WWW-Authenticate": 'Basic realm="Vigia"'})
            return await fn(req)
        return w

    @guard
    async def index(_):
        return HTMLResponse(PAGE)

    @guard
    async def alerts(req: Request):
        after = float(req.query_params.get("after", 0))
        lim = min(int(req.query_params.get("limit", 200)), 1000)
        rule = req.query_params.get("rule", "")
        sql, a = "SELECT * FROM alerts WHERE ts > ?", [after]
        if rule:
            sql += " AND rule=?"
            a.append(rule)
        return JSONResponse({"alerts": v.store.q(sql + " ORDER BY id DESC LIMIT ?", (*a, lim)), "now": time.time()})

    @guard
    async def snapshot(req: Request):
        r = v.store.q("SELECT snapshot FROM alerts WHERE id=?", (int(req.path_params["id"]),))
        if not r or not r[0]["snapshot"]:
            return Response(status_code=404)
        return Response((v.snaps / r[0]["snapshot"]).read_bytes(), media_type="image/jpeg")

    @guard
    async def verdict(req: Request):
        b = await req.json()
        vd = b.get("verdict") if b.get("verdict") in ("real", "falsa", "") else ""
        v.store.x("UPDATE alerts SET verdict=? WHERE id=?", (vd, int(req.path_params["id"])))
        return JSONResponse({"ok": True})

    @guard
    async def presence(req: Request):
        b = await req.json()
        v.engine.home = None if b.get("home") is None else bool(b["home"])
        v.status["home_ts"] = time.time()
        return JSONResponse({"ok": True})

    @guard
    async def status(_):
        return JSONResponse(v.summary())

    @guard
    async def test(_):
        rid = v.save(Alert("loiter", "prueba", "", "person", "entrada", "Alerta de prueba del Vigía."))
        return JSONResponse({"ok": True, "id": rid})

    @guard
    async def dataset(_):
        """Fotos marcadas real/falsa + etiquetas, para entrenar o ajustar un modelo propio."""
        buf = io.BytesIO()
        rows = v.store.q("SELECT * FROM alerts WHERE verdict != '' ORDER BY id")
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            out = io.StringIO()
            w = csv.writer(out)
            w.writerow(["archivo", "veredicto", "regla", "camara", "zona", "objeto", "fecha", "detalle", "descripcion"])
            for r in rows:
                f = v.snaps / (r["snapshot"] or "-")
                if r["snapshot"] and f.exists():
                    z.write(f, f"{r['verdict']}/{r['snapshot']}")
                w.writerow([r["snapshot"], r["verdict"], r["rule"], r["camera"], r["zone"], r["label"],
                            dt.datetime.fromtimestamp(r["ts"]).isoformat(timespec="seconds"), r["detail"], r["description"]])
            z.writestr("etiquetas.csv", "﻿" + out.getvalue())
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": 'attachment; filename="vigia-dataset.zip"'})

    async def health(_):
        return JSONResponse({"ok": True})

    return Starlette(routes=[
        Route("/", index), Route("/health", health), Route("/api/alerts", alerts), Route("/api/status", status),
        Route("/api/alerts/{id:int}/snapshot.jpg", snapshot), Route("/api/alerts/{id:int}/verdict", verdict, methods=["POST"]),
        Route("/api/presence", presence, methods=["POST"]), Route("/api/test", test, methods=["POST"]),
        Route("/api/dataset.zip", dataset)])


PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Vigía · cámaras</title><style>
:root{color-scheme:light dark;--bad:#e03131;--warn:#f08c00;--ok:#2f9e44;--mut:#868e96}
body{font:15px/1.4 system-ui,sans-serif;margin:0;padding:16px;max-width:1100px;margin-inline:auto}
h1{font-size:1.4rem;margin:0}.mut{color:var(--mut);font-size:.88rem}
.bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:10px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px}
.card{border:1px solid #8884;border-radius:10px;overflow:hidden}.card img{width:100%;display:block;aspect-ratio:16/9;object-fit:cover;background:#0002}
.card div{padding:8px}.critical{border-left:5px solid var(--bad)}.warning{border-left:5px solid var(--warn)}.info{border-left:5px solid var(--mut)}
button{font:inherit;padding:4px 10px;border-radius:6px;border:1px solid #8886;background:transparent;cursor:pointer}
button.on{background:#2f9e4433}button.off{background:#e0313133}table{border-collapse:collapse}td,th{padding:3px 8px;text-align:left}
</style></head><body>
<div class="bar"><h1 style="flex:1">👁 Vigía</h1><select id="rule"><option value="">Todas</option></select>
<button id="test">Probar aviso</button><a href="/api/dataset.zip"><button>⬇ Dataset</button></a></div>
<div id="st" class="mut">…</div><div class="grid" id="list"></div>
<script>
const $=s=>document.querySelector(s);let T={};
const e=t=>String(t??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function j(u,o){const r=await fetch(u,o);if(!r.ok)throw new Error(r.status);return r.json()}
async function load(){
 const s=await j('/api/status');T=s.titles;
 if($('#rule').options.length<2)for(const k in T)$('#rule').add(new Option(T[k],k));
 const rs=Object.entries(s.rules).map(([k,v])=>`${T[k]||k}: ${v.total}${v.real+v.falsa?` (✔${v.real} ✘${v.falsa})`:''}`).join(' · ');
 $('#st').innerHTML=(s.error?`⚠ ${e(s.error)}<br>`:'')+`Frigate ${e(s.frigate)} · casa: ${s.home===null?'sin dato':s.home?'hay alguien':'¡nadie!'}`
  +` · postura ${s.pose?'✅':'—'} · IA ${s.ai?'✅ '+e(s.model):'—'}<br>Cámaras: `+Object.entries(s.cameras).map(([c,i])=>`${e(c)} ${i.fps?'🟢':'🔴'}`).join(', ')
  +`<br>${rs}`;
 const a=await j('/api/alerts?limit=120'+($('#rule').value?'&rule='+$('#rule').value:''));
 $('#list').innerHTML=a.alerts.map(x=>`<div class="card ${x.level}">${x.snapshot?`<a href="/api/alerts/${x.id}/snapshot.jpg" target=_blank><img loading=lazy src="/api/alerts/${x.id}/snapshot.jpg"></a>`:''}
  <div><b>${e(x.title)}</b><div class="mut">${new Date(x.ts*1000).toLocaleString()}</div><div>${e(x.detail)}</div>${x.description?`<div><i>🤖 ${e(x.description)}</i></div>`:''}
  <div class="bar"><button class="${x.verdict=='real'?'on':''}" onclick="vd(${x.id},'real')">✔ Sí era</button>
  <button class="${x.verdict=='falsa'?'off':''}" onclick="vd(${x.id},'falsa')">✘ Falsa alarma</button></div></div></div>`).join('')||'<p class=mut>Sin avisos todavía.</p>';
}
async function vd(id,v){await j(`/api/alerts/${id}/verdict`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({verdict:v})});load()}
$('#rule').onchange=load;$('#test').onclick=async()=>{await j('/api/test',{method:'POST'});load()};
load();setInterval(load,15000);
</script></body></html>"""


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    v = Vigia()
    v.run()
    uvicorn.run(make_app(v), host="0.0.0.0", port=int(os.environ.get("VIGIA_PORT", 5080)), log_level="warning")
