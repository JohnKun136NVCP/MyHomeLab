"""Con quién habla cada equipo, JA3 y señuelos.

    python -m pytest tests/test_amenazas.py -q
"""
import io
import json
import sys
import time
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "services" / "common"), str(ROOT / "services" / "netwatch")]

from netwatch import threat as T  # noqa: E402
from netwatch.db import DB  # noqa: E402


@pytest.fixture()
def intel(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "DIR", tmp_path / "threat")
    db = DB(tmp_path / "n.db")
    it = T.Intel(db, {"threat": {"watch_countries": ["RU"]}}, lambda ip: {"192.168.1.40": "Laptop"}.get(ip, ip))
    it._apply("feodo", "ip", "C2", T.parse_feed("ip", b"# x\n203.0.113.66\n"))
    it._apply("firehol1", "net", "red mala", T.parse_feed("net", b"198.51.100.0/24\n10.0.0.0/8\n"))
    it._apply("threatfox", "domain", "dominio malo", T.parse_feed("domain", b"127.0.0.1 evil.example\n"))
    it._apply("ja3", "ja3", "huella", T.parse_feed("ja3", b"# ja3_md5,first,last,reason\n"
                                                          b"e7d705a3286e19ea42f587b344ee6865,2020,2026,Dridex\n"))
    it.geo.load_csv("1.0.0.0,1.255.255.255,AU\n5.0.0.0,5.255.255.255,RU\n8.8.8.0,8.8.8.255,US\n")
    return it, db


def test_listas_y_geo(intel):
    it, _ = intel
    assert it.bad_ip("203.0.113.66").startswith("C2") and it.bad_ip("198.51.100.9").startswith("red mala")
    assert it.bad_ip("10.1.2.3") == "" and not it.nets[0][0].overlaps(T.PRIVATE[0])   # nada privado
    assert it.bad_domain("cdn.evil.example").startswith("dominio malo")
    assert it.geo.country("5.6.7.8") == "RU" and it.geo.country("9.9.9.9") == ""


def test_check_conexiones(intel):
    it, db = intel
    it.check("aa:aa", "192.168.1.40", "evil.example", ["203.0.113.66"])
    kinds = sorted(e["kind"] for e in db.events())
    assert kinds == ["threat", "threat"]                       # dominio e IP
    it.check("aa:aa", "192.168.1.40", "algo.ru", ["5.6.7.8"])
    assert db.events()[0]["kind"] == "country"                 # país vigilado
    # país nuevo: durante el aprendizaje no avisa; después sí
    n = len(db.events())
    it.check("aa:aa", "192.168.1.40", "x.au", ["1.1.1.1"])
    assert len(db.events()) == n
    db.x("UPDATE dev_countries SET first = ?", (time.time() - 8 * 86400,))
    it.check("aa:aa", "192.168.1.40", "y.example", ["8.8.8.8"])   # US está en ignore
    assert len(db.events()) == n
    it.geo.load_csv("2.0.0.0,2.255.255.255,BR\n")
    it.check("aa:aa", "192.168.1.40", "z.br", ["2.2.2.2"])
    assert db.events()[0]["kind"] == "country" and "Brasil" in db.events()[0]["title"]
    assert {t["ip"] for t in it.talks("aa:aa")} >= {"203.0.113.66", "5.6.7.8"}


def test_ja3(intel):
    it, db = intel
    it.tls_event({"event_type": "tls", "src_ip": "192.168.1.40", "dest_ip": "1.2.3.4", "dest_port": 443,
                  "tls": {"ja3": {"hash": "e7d705a3286e19ea42f587b344ee6865"}, "sni": "x.com"}})
    it.tls_event({"event_type": "tls", "src_ip": "192.168.1.40", "tls": {"ja3": {"hash": "0" * 32}}})
    ev = db.events()
    assert len(ev) == 1 and ev[0]["kind"] == "ja3" and "Dridex" in ev[0]["detail"]


def test_senuelos(intel):
    it, db = intel
    c = it.canary_new("folder", "Contraseñas", "carpeta compartida")
    name, body, _ = T.canary_files({**c, "name": "Contraseñas"}, "http://192.168.1.69", "192.168.1.69")
    files = zipfile.ZipFile(io.BytesIO(body)).namelist()
    assert name.endswith(".zip") and any(f.endswith("desktop.ini") for f in files)
    assert f"{c['token']}.canary.lan" in zipfile.ZipFile(io.BytesIO(body)).read(files[0]).decode()
    it.canary_dns("192.168.1.40", f"{c['token']}.canary.lan")
    ev = db.events()[0]
    assert ev["kind"] == "canary" and ev["level"] == "critical" and "Laptop" in ev["detail"]
    d = it.canary_new("docx", "Nómina", "")
    _, docx, _ = T.canary_files(d, "http://192.168.1.69", "")
    rels = zipfile.ZipFile(io.BytesIO(docx)).read("word/_rels/document.xml.rels").decode()
    assert f"http://192.168.1.69/c/{d['token']}.png" in rels
    assert not it.canary_hit("ffffffffffffffff", "x", "1.2.3.4")
    with pytest.raises(ValueError):
        it.canary_new("exe", "x")
