"""Vigía: reglas de comportamiento, cámara tapada/movida, postura y la API.

    python -m pytest tests/test_vigia.py -q
"""
import datetime as dt
import io
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "services" / "common"), str(ROOT / "services" / "vigia")]

from vigia import rules, vision  # noqa: E402

PIL = pytest.importorskip("PIL.Image")
from PIL import Image, ImageDraw  # noqa: E402

CFG = {
    "min_score": 0.6, "cooldown": 300, "notify_labels": ["person"], "basic_cooldown": 600,
    "night": {"start": "23:00", "end": "06:00"},
    "vehicles": {"window_min": 60, "plate_repeat": 3, "stops": 4, "min_stop": 20},
    "cameras": {
        "porton": {"loiter": 60, "zones": {"entrada": {"loiter": 40}, "barda": {"restricted": True, "climb": True}}},
        "sala": {"away": True, "night": False},
        "vieja": {"ignore": True},
    },
    "mute": ["basic:sala"],
}
DAY = dt.datetime(2026, 12, 10, 14, 0)
NIGHT = dt.datetime(2026, 12, 10, 2, 0)


def ev(cam="porton", label="person", start=1000.0, end=None, zones=(), score=0.8, eid="e1", **data):
    return {"id": eid, "camera": cam, "label": label, "start_time": start, "end_time": end,
            "top_score": score, "entered_zones": list(zones), "zones": [], "data": data}


def rules_of(alerts):
    return sorted(a.rule for a in alerts)


def test_ventana_que_cruza_medianoche():
    assert rules.in_window(dt.time(2, 0), "23:00", "06:00")
    assert rules.in_window(dt.time(23, 30), "23:00", "06:00")
    assert not rules.in_window(dt.time(14, 0), "23:00", "06:00")
    assert rules.in_window(dt.time(10, 0), "09:00", "18:00")


def test_persona_de_dia_solo_aviso_basico():
    e = rules.Engine(CFG)
    assert rules_of(e.evaluate(ev(), now=1005, local=DAY)) == ["basic"]
    # El mismo evento no se repite
    assert e.evaluate(ev(), now=1010, local=DAY) == []


def test_baja_confianza_y_camara_ignorada():
    e = rules.Engine(CFG)
    assert e.evaluate(ev(score=0.3), now=1005, local=DAY) == []
    assert e.evaluate(ev(cam="vieja"), now=1005, local=DAY) == []


def test_merodeo_por_zona_y_camara():
    e = rules.Engine(CFG)
    out = e.evaluate(ev(zones=["entrada"], start=1000), now=1045, local=DAY)
    assert "loiter" in rules_of(out)
    e2 = rules.Engine(CFG)
    assert "loiter" not in rules_of(e2.evaluate(ev(start=1000), now=1030, local=DAY))
    assert "loiter" in rules_of(e2.evaluate(ev(start=1000, eid="e2"), now=1070, local=DAY))


def test_zona_restringida_y_noche():
    e = rules.Engine(CFG)
    out = rules_of(e.evaluate(ev(zones=["barda"]), now=1005, local=NIGHT))
    assert "restricted" in out and "night" in out


def test_noche_desactivada_en_sala_y_casa_sola():
    e = rules.Engine(CFG)
    assert "night" not in rules_of(e.evaluate(ev(cam="sala"), now=1005, local=NIGHT))
    e = rules.Engine(CFG)
    e.home = True
    assert "away" not in rules_of(e.evaluate(ev(cam="sala"), now=1005, local=DAY))
    e = rules.Engine(CFG)
    e.home = False
    out = rules_of(e.evaluate(ev(cam="sala"), now=1005, local=DAY))
    assert "away" in out and "basic" not in out          # basic:sala silenciado


def test_vehiculo_que_regresa_por_placa():
    e = rules.Engine(CFG)
    got = []
    for i in range(3):
        t = 1000 + i * 600
        got += e.evaluate(ev(label="car", eid=f"c{i}", start=t, end=t + 30, recognized_license_plate="ABC123"),
                          now=t + 31, local=DAY)
    assert "vehicle" in rules_of(got)


def test_silenciar_regla_por_camara():
    e = rules.Engine({**CFG, "mute": ["night:porton", "basic"]})
    assert e.evaluate(ev(), now=1005, local=NIGHT) == []


def jpg(img):
    b = io.BytesIO()
    img.save(b, "JPEG")
    return b.getvalue()


def escena(shift=0):
    im = Image.new("RGB", (320, 180), (90, 120, 80))
    d = ImageDraw.Draw(im)
    for i in range(0, 320, 40):
        d.rectangle([i + shift, 40, i + 20 + shift, 140], fill=(200, 60, 40))
    d.ellipse([200 - shift, 10, 260 - shift, 70], fill=(240, 240, 200))
    return jpg(im)


def test_camara_tapada_y_movida():
    t = vision.Tamper()
    for _ in range(6):
        assert t.check("porton", vision.frame_stats(escena())) == ""
    negro = vision.frame_stats(jpg(Image.new("RGB", (320, 180), (3, 3, 3))))
    res = [t.check("porton", negro) for _ in range(4)]
    assert res.count("tamper") == 1
    for _ in range(6):
        t.check("patio", vision.frame_stats(escena()))
    im = Image.open(io.BytesIO(escena(shift=0))).transpose(Image.ROTATE_180)
    girada = vision.frame_stats(jpg(im))
    res = [t.check("patio", girada) for _ in range(4)]
    assert "moved" in res


def kp(points):
    k = [[0.0, 0.0, 0.0]] * 17
    k = [list(x) for x in k]
    for i, (x, y) in points.items():
        k[i] = [x, y, 0.9]
    return k


def test_heuristica_de_trepar():
    # nariz 0, muñecas 9/10, caderas 11/12, rodillas 13/14 (y crece hacia abajo)
    trepa = kp({0: (100, 100), 9: (90, 60), 10: (110, 120), 11: (95, 200), 12: (105, 200), 13: (95, 190), 14: (105, 290)})
    parado = kp({0: (100, 100), 9: (90, 220), 10: (110, 220), 11: (95, 200), 12: (105, 200), 13: (95, 290), 14: (105, 290)})
    assert vision.climbing(trepa)
    assert not vision.climbing(parado)


def test_api_avisos_veredicto_y_dataset(tmp_path, monkeypatch):
    pytest.importorskip("starlette")
    from starlette.testclient import TestClient
    monkeypatch.setenv("VIGIA_DATA", str(tmp_path))
    monkeypatch.setenv("VIGIA_TOKEN", "t0k")
    import importlib
    from vigia import app as A
    importlib.reload(A)
    v = A.Vigia(cfg=CFG, store=A.Store(tmp_path / "v.db"))
    v.snapshot = lambda e: escena()
    ids = v.handle_event(ev(zones=["barda"], score=0.9))
    assert ids
    c = TestClient(A.make_app(v))
    assert c.get("/api/alerts").status_code == 401
    h = {"Authorization": "Bearer t0k"}
    al = c.get("/api/alerts", headers=h).json()["alerts"]
    assert {a["rule"] for a in al} >= {"restricted"}
    assert c.get(f"/api/alerts/{al[0]['id']}/snapshot.jpg", headers=h).content[:2] == b"\xff\xd8"
    assert c.post(f"/api/alerts/{al[0]['id']}/verdict", json={"verdict": "real"}, headers=h).json()["ok"]
    c.post("/api/presence", json={"home": False}, headers=h)
    assert v.engine.home is False
    z = zipfile.ZipFile(io.BytesIO(c.get("/api/dataset.zip", headers=h).content))
    names = z.namelist()
    assert "etiquetas.csv" in names and any(n.startswith("real/") for n in names)
    assert c.get("/api/status", headers=h).json()["home"] is False
