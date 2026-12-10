"""¿Con quién habla cada equipo? — inteligencia de amenazas, GeoIP, huellas TLS y señuelos.

Funciona SIN modo puente: todos los equipos le preguntan al DNS de la Pi (AdGuard), así que
cada consulta trae qué equipo pidió qué dominio y a qué IP se resolvió. Con eso:

* **IP o dominio en listas de amenazas** (abuse.ch Feodo/C2, FireHOL nivel 1, ThreatFox,
  URLhaus) → crítico: casi siempre es malware hablando con su servidor de control.
* **País nuevo para ese equipo** (tras 7 días aprendiendo qué es lo normal) → aviso.
* **Países vigilados** (``threat.watch_countries``) → aviso siempre.
* **Huella TLS (JA3/JA4) de malware conocido** en lo que ve Suricata (abuse.ch SSLBL) → crítico.
  Sin modo puente Suricata solo ve el tráfico de la propia Pi.
* **Señuelos (canary tokens)**: enlaces, archivos y carpetas trampa que avisan si alguien los
  abre (por la web del panel o por una consulta DNS a la Pi).

Las listas se bajan solas una vez al día (datos públicos y gratuitos; GeoIP de DB-IP, CC BY 4.0).
"""
from __future__ import annotations

import bisect
import contextlib
import csv
import gzip
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

log = logging.getLogger("netwatch.threat")
DIR = Path(os.environ.get("NETWATCH_DATA", "/data")) / "threat"

FEEDS = {
    # nombre: (url, tipo, descripción)
    "feodo": ("https://feodotracker.abuse.ch/downloads/ipblocklist.txt", "ip", "servidor de control de botnet (Feodo)"),
    "firehol1": ("https://raw.githubusercontent.com/firehol/blocklist-ipsets/master/firehol_level1.netset", "net",
                 "red maliciosa conocida (FireHOL nivel 1)"),
    "threatfox": ("https://threatfox.abuse.ch/downloads/hostfile/", "domain", "dominio de malware (ThreatFox)"),
    "urlhaus": ("https://urlhaus.abuse.ch/downloads/hostfile/", "domain", "dominio que reparte malware (URLhaus)"),
    "ja3": ("https://sslbl.abuse.ch/blacklist/ja3_fingerprints.csv", "ja3", "huella TLS de malware (SSLBL)"),
}
GEO_URL = "https://download.db-ip.com/free/dbip-country-lite-{ym}.csv.gz"
PRIVATE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
                                             "100.64.0.0/10", "169.254.0.0/16", "0.0.0.0/8", "224.0.0.0/4")]
COUNTRY = {"MX": "México", "US": "Estados Unidos", "CA": "Canadá", "CN": "China", "RU": "Rusia", "KP": "Corea del Norte",
           "IR": "Irán", "BR": "Brasil", "DE": "Alemania", "NL": "Países Bajos", "FR": "Francia", "GB": "Reino Unido",
           "JP": "Japón", "KR": "Corea del Sur", "IN": "India", "SG": "Singapur", "IE": "Irlanda", "HK": "Hong Kong",
           "UA": "Ucrania", "VN": "Vietnam", "TR": "Turquía", "ES": "España", "SE": "Suecia", "FI": "Finlandia"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS dev_countries (
    mac TEXT, cc TEXT, first REAL, last REAL, hits INTEGER DEFAULT 1, PRIMARY KEY (mac, cc)
);
CREATE TABLE IF NOT EXISTS talks (            -- últimos destinos por equipo (para la vista)
    mac TEXT, ip TEXT, domain TEXT, cc TEXT, bad TEXT, last REAL, hits INTEGER DEFAULT 1,
    PRIMARY KEY (mac, ip)
);
CREATE TABLE IF NOT EXISTS canaries (
    token TEXT PRIMARY KEY, kind TEXT, name TEXT, note TEXT, created REAL, hits INTEGER DEFAULT 0, last REAL
);
"""


def _private(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return True
    return a.version != 4 or any(a in n for n in PRIVATE)


def _fetch(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "MyHomeLab-netwatch/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_feed(kind: str, data: bytes) -> set:
    text = data.decode("utf-8", "replace")
    out: set = set()
    if kind == "ja3":
        for row in csv.reader(l for l in text.splitlines() if l and not l.startswith("#")):
            if row and re.fullmatch(r"[0-9a-f]{32}", row[0].strip()):
                out.add((row[0].strip(), (row[3] if len(row) > 3 else "").strip()))
        return out
    for line in text.splitlines():
        line = line.split("#")[0].strip()
        if not line:
            continue
        if kind == "domain":
            parts = line.split()
            d = parts[-1].lower().strip(".")
            if "." in d and d not in ("localhost", "localhost.localdomain"):
                out.add(d)
        elif kind == "ip":
            with contextlib.suppress(ValueError):
                out.add(str(ipaddress.ip_address(line.split()[0])))
        elif kind == "net":
            with contextlib.suppress(ValueError):
                n = ipaddress.ip_network(line.split()[0], strict=False)
                if n.version == 4 and n.prefixlen >= 8 and not any(n.overlaps(p) for p in PRIVATE):
                    out.add(n)
    return out


class Geo:
    """IPv4 → país (rangos de DB-IP lite, búsqueda binaria)."""

    def __init__(self) -> None:
        self.starts: list[int] = []
        self.ends: list[int] = []
        self.cc: list[str] = []

    def load_csv(self, text: str) -> None:
        s, e, c = [], [], []
        for row in csv.reader(io.StringIO(text)):
            if len(row) < 3 or ":" in row[0]:
                continue
            try:
                s.append(int(ipaddress.IPv4Address(row[0])))
                e.append(int(ipaddress.IPv4Address(row[1])))
                c.append(row[2])
            except ValueError:
                continue
        self.starts, self.ends, self.cc = s, e, c

    def country(self, ip: str) -> str:
        try:
            n = int(ipaddress.IPv4Address(ip))
        except ValueError:
            return ""
        i = bisect.bisect_right(self.starts, n) - 1
        return self.cc[i] if i >= 0 and n <= self.ends[i] else ""


class Intel:
    LEARN_DAYS = 7

    def __init__(self, db, cfg: dict, names=None) -> None:
        self.db, self.cfg = db, cfg
        self.names = names or (lambda ip: ip)
        with db.lock:
            db.conn.executescript(SCHEMA)
            db.conn.commit()
        self.ips: dict[str, str] = {}          # ip → descripción
        self.nets: list[tuple] = []            # (red, descripción)
        self.domains: dict[str, str] = {}
        self.ja3: dict[str, str] = {}          # hash → malware
        self.geo = Geo()
        self.updated = 0.0
        self.status: dict = {}
        self._lock = threading.Lock()
        self._eve_pos = 0
        self.load_cache()

    # ---------------------------------------------------------------- listas
    @property
    def conf(self) -> dict:
        return self.cfg.get("threat") or {}

    def load_cache(self) -> None:
        for name, (_, kind, desc) in FEEDS.items():
            f = DIR / f"{name}.txt"
            with contextlib.suppress(OSError):
                self._apply(name, kind, desc, parse_feed(kind, f.read_bytes()))
                self.status[name] = {"n": self._count(name), "ts": f.stat().st_mtime}
        g = DIR / "geo.csv"
        with contextlib.suppress(OSError):
            self.geo.load_csv(g.read_text())
            self.status["geo"] = {"n": len(self.geo.cc), "ts": g.stat().st_mtime}
            self.updated = g.stat().st_mtime

    def _count(self, name: str) -> int:
        return self.status.get(name, {}).get("n", 0)

    def _apply(self, name: str, kind: str, desc: str, items: set) -> None:
        with self._lock:
            if kind == "ip":
                self.ips = {**{k: v for k, v in self.ips.items() if not v.endswith(f"[{name}]")},
                            **{i: f"{desc} [{name}]" for i in items}}
            elif kind == "net":
                self.nets = sorted([(n, f"{desc} [{name}]") for n in items], key=lambda x: x[0].prefixlen)
            elif kind == "domain":
                self.domains = {**{k: v for k, v in self.domains.items() if not v.endswith(f"[{name}]")},
                                **{d: f"{desc} [{name}]" for d in items}}
            elif kind == "ja3":
                self.ja3 = {h: m or "malware" for h, m in items}
        self.status[name] = {"n": len(items), "ts": time.time()}

    def update(self, force: bool = False) -> dict:
        """Baja las listas (una vez al día)."""
        if not force and time.time() - self.updated < 86400:
            return self.status
        DIR.mkdir(parents=True, exist_ok=True)
        self.updated = time.time()
        for name, (url, kind, desc) in FEEDS.items():
            if name in (self.conf.get("disable_feeds") or []):
                continue
            try:
                data = _fetch(url)
                items = parse_feed(kind, data)
                if items:
                    (DIR / f"{name}.txt").write_bytes(data)
                    self._apply(name, kind, desc, items)
            except Exception as e:  # noqa: BLE001 - una lista caída no tumba las demás
                self.status[name] = {**self.status.get(name, {}), "error": str(e)[:120]}
                log.warning("Lista %s: %s", name, e)
        ym = time.strftime("%Y-%m")
        prev = time.strftime("%Y-%m", time.localtime(time.time() - 32 * 86400))
        for m in (ym, prev):                     # al inicio de mes la nueva tarda unos días
            try:
                text = gzip.decompress(_fetch(GEO_URL.format(ym=m), 120)).decode()
                self.geo.load_csv(text)
                (DIR / "geo.csv").write_text(text)
                self.status["geo"] = {"n": len(self.geo.cc), "ts": time.time()}
                break
            except Exception as e:  # noqa: BLE001
                self.status["geo"] = {**self.status.get("geo", {}), "error": str(e)[:120]}
        return self.status

    # ------------------------------------------------------------- consultas
    def bad_ip(self, ip: str) -> str:
        if ip in self.ips:
            return self.ips[ip]
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return ""
        for n, desc in self.nets:
            if a in n:
                return desc
        return ""

    def bad_domain(self, d: str) -> str:
        d = d.lower().strip(".")
        parts = d.split(".")
        for i in range(len(parts) - 1):            # sub.malo.com también cuenta
            hit = self.domains.get(".".join(parts[i:]))
            if hit:
                return hit
        return ""

    def check(self, mac: str, client: str, domain: str, ips: list[str]) -> None:
        """Una consulta DNS de un equipo: dominio + IPs a las que se resolvió."""
        now = time.time()
        who = f"{self.names(client)} ({client})"
        bad_d = self.bad_domain(domain) if domain else ""
        if bad_d and not self.db.recent_event("threat", f"{client}|{domain}", 6 * 3600):
            self.db.add_event("critical", "threat", f"{self.names(client)} buscó un dominio malicioso: {domain}",
                              f"{bad_d}. Lo pidió {who}. Si no lo abriste tú, ese equipo puede tener malware: "
                              "revísalo con un antivirus y cámbiale las contraseñas.", f"{client}|{domain}")
        for ip in ips:
            if _private(ip):
                continue
            cc = self.geo.country(ip)
            bad = self.bad_ip(ip)
            self.db.x("INSERT INTO talks (mac, ip, domain, cc, bad, last) VALUES (?,?,?,?,?,?) ON CONFLICT(mac, ip) "
                      "DO UPDATE SET hits=hits+1, last=excluded.last, domain=excluded.domain",
                      (mac or client, ip, domain, cc, bad or bad_d, now))
            if bad and not self.db.recent_event("threat", f"{client}|{ip}", 6 * 3600):
                self.db.add_event("critical", "threat", f"{self.names(client)} habla con una IP maliciosa: {ip}",
                                  f"{bad}{f' — dominio {domain}' if domain else ''}{f', país {COUNTRY.get(cc, cc)}' if cc else ''}. "
                                  f"Equipo: {who}.", f"{client}|{ip}")
            if cc:
                self._country(mac or client, client, cc, ip, domain, now)
        if self.db.q("SELECT COUNT(*) n FROM talks")[0]["n"] > 50_000:
            self.db.x("DELETE FROM talks WHERE last < ?", (now - 14 * 86400,))

    def _country(self, key: str, client: str, cc: str, ip: str, domain: str, now: float) -> None:
        row = self.db.q("SELECT * FROM dev_countries WHERE mac=? AND cc=?", (key, cc))
        if row:
            self.db.x("UPDATE dev_countries SET last=?, hits=hits+1 WHERE mac=? AND cc=?", (now, key, cc))
        else:
            self.db.x("INSERT INTO dev_countries (mac, cc, first, last) VALUES (?,?,?,?)", (key, cc, now, now))
        watch = {c.upper() for c in self.conf.get("watch_countries") or []}
        ignore = {c.upper() for c in self.conf.get("ignore_countries") or ["MX", "US"]}
        first = self.db.q("SELECT MIN(first) f FROM dev_countries WHERE mac=?", (key,))[0]["f"] or now
        learning = now - first < self.LEARN_DAYS * 86400
        name = COUNTRY.get(cc, cc)
        if cc in watch and not self.db.recent_event("country", f"{client}|{cc}", 86400):
            self.db.add_event("warning", "country", f"{self.names(client)} se conectó a {name}",
                              f"{domain or ip} ({ip}). {name} está en tu lista de países vigilados.", f"{client}|{cc}")
        elif not row and not learning and cc not in ignore and self.conf.get("new_country_alerts", True):
            self.db.add_event("info", "country", f"{self.names(client)} habló por primera vez con {name}",
                              f"{domain or ip} ({ip}). No es malo por sí solo (CDN, juegos, apps); "
                              "si el equipo no debería, revísalo.", f"{client}|{cc}")

    def talks(self, mac: str = "", limit: int = 300) -> list[dict]:
        sql = "SELECT * FROM talks" + (" WHERE mac=?" if mac else "") + " ORDER BY (bad != '') DESC, last DESC LIMIT ?"
        return self.db.q(sql, (mac, limit) if mac else (limit,))

    def countries(self) -> list[dict]:
        rows = self.db.q("SELECT cc, COUNT(DISTINCT mac) devices, SUM(hits) hits, MIN(first) first FROM dev_countries "
                         "GROUP BY cc ORDER BY hits DESC")
        return [{**r, "name": COUNTRY.get(r["cc"], r["cc"])} for r in rows]

    # --------------------------------------------------------------- JA3/JA4
    def read_tls(self, eve_path: Path) -> None:
        """Lee los eventos «tls» de Suricata y compara su huella con las de malware conocidas."""
        try:
            size = eve_path.stat().st_size
        except OSError:
            return
        if size < self._eve_pos:
            self._eve_pos = 0
        if self._eve_pos == 0 and size > 5_000_000:
            self._eve_pos = size
        with open(eve_path, encoding="utf-8", errors="replace") as f:
            f.seek(self._eve_pos)
            for line in f:
                if '"tls"' not in line:
                    continue
                with contextlib.suppress(ValueError):
                    self.tls_event(json.loads(line))
            self._eve_pos = f.tell()

    def tls_event(self, ev: dict) -> None:
        if ev.get("event_type") != "tls":
            return
        tls = ev.get("tls") or {}
        h = (tls.get("ja3") or {}).get("hash", "")
        ja4 = tls.get("ja4", "")
        mal = self.ja3.get(h)
        extra = [ja4.strip()] if isinstance(ja4, str) and ja4 else []
        bad4 = next((x for x in extra if x in set(self.conf.get("ja4_block") or [])), "")
        if not mal and not bad4:
            return
        src = ev.get("src_ip", "")
        key = f"{src}|{h or bad4}"
        if self.db.recent_event("ja3", key, 6 * 3600):
            return
        self.db.add_event("critical", "ja3", f"{self.names(src)}: conexión cifrada con huella de malware",
                          f"Huella TLS {'JA3 ' + h if mal else 'JA4 ' + bad4} = {mal or 'tu lista ja4_block'}. "
                          f"De {src} a {ev.get('dest_ip')}:{ev.get('dest_port')} "
                          f"({tls.get('sni') or 'sin nombre'}). Aunque vaya cifrado, así se conecta ese malware.", key)

    # --------------------------------------------------------------- señuelos
    def canary_new(self, kind: str, name: str, note: str = "") -> dict:
        if kind not in ("link", "html", "folder", "dns", "docx"):
            raise ValueError("Tipo desconocido")
        tok = secrets.token_hex(8)
        self.db.x("INSERT INTO canaries (token, kind, name, note, created) VALUES (?,?,?,?,?)",
                  (tok, kind, name[:80] or kind, note[:300], time.time()))
        return {"token": tok, "kind": kind, "name": name}

    def canaries(self) -> list[dict]:
        return self.db.q("SELECT * FROM canaries ORDER BY created DESC")

    def canary_delete(self, tok: str) -> None:
        self.db.x("DELETE FROM canaries WHERE token=?", (tok,))

    def canary_hit(self, tok: str, how: str, src: str, extra: str = "") -> bool:
        c = self.db.q("SELECT * FROM canaries WHERE token=?", (tok,))
        if not c:
            return False
        c = c[0]
        self.db.x("UPDATE canaries SET hits=hits+1, last=? WHERE token=?", (time.time(), tok))
        if not self.db.recent_event("canary", f"{tok}|{src}", 300):
            self.db.add_event("critical", "canary", f"🪤 Alguien abrió el señuelo «{c['name']}»",
                              f"{how} desde {self.names(src)} ({src}). {extra} "
                              f"{('Nota: ' + c['note']) if c['note'] else ''} Si no fuiste tú, alguien está "
                              "revisando tus archivos.", f"{tok}|{src}")
        return True

    def canary_dns(self, client: str, domain: str) -> None:
        m = re.match(r"^([0-9a-f]{16})\.", domain.lower())
        if m and (domain.lower().endswith(".canary.lan") or ".canary." in domain.lower()):
            self.canary_hit(m.group(1), f"Consulta DNS de {domain}", client)


# ------------------------------------------------------------------ archivos señuelo
def canary_files(c: dict, base_url: str, pi_ip: str) -> tuple[str, bytes, str]:
    """(nombre de archivo, contenido, tipo MIME) del señuelo para descargar."""
    tok, name = c["token"], re.sub(r"[^\w .-]", "_", c["name"]) or "documento"
    url = f"{base_url.rstrip('/')}/c/{tok}"
    host = f"{tok}.canary.lan"
    if c["kind"] == "html":
        body = (f"<!doctype html><meta charset='utf-8'><title>{name}</title>"
                f"<img src='{url}.png' width=1 height=1 alt=''>"
                "<h2>Contraseñas</h2><p>Cargando…</p>")
        return f"{name}.html", body.encode(), "text/html"
    if c["kind"] == "folder":
        # Al abrir la carpeta en Windows, el Explorador busca el ícono → consulta DNS a la Pi
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr(f"{name}/desktop.ini",
                       f"[.ShellClassInfo]\r\nIconResource=\\\\{host}\\resource\\icon.ico,0\r\n")
            z.writestr(f"{name}/LEEME.url", f"[InternetShortcut]\r\nURL={url}\r\nIconFile=\\\\{host}\\s\\i.ico\r\n"
                                            "IconIndex=0\r\n")
            z.writestr(f"{name}/presupuesto.txt", "Presupuesto 2026 — ver carpeta compartida.\n")
        return f"{name}.zip", buf.getvalue(), "application/zip"
    if c["kind"] == "docx":
        return f"{name}.docx", _docx(url + ".png"), \
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if c["kind"] == "dns":
        txt = (f"# Señuelo DNS: si algo resuelve este nombre usando la Pi como DNS, te llega un aviso.\n"
               f"# Ponlo en un archivo de configuración falso (servidor de respaldos, base de datos…).\n"
               f"DB_HOST={host}\nDB_USER=admin\nDB_PASSWORD={secrets.token_urlsafe(12)}\n")
        return f"{name}.env", txt.encode(), "text/plain"
    return f"{name}.url", f"[InternetShortcut]\r\nURL={url}\r\n".encode(), "application/octet-stream"


def _docx(img_url: str) -> bytes:
    """Un .docx mínimo con una imagen externa: Word la pide al abrirlo (si no está en vista protegida)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                   '</Types>')
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
                   '</Relationships>')
        z.writestr("word/_rels/document.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   f'<Relationship Id="rIdImg" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="{img_url}" TargetMode="External"/>'
                   '</Relationships>')
        z.writestr("word/document.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
                   'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
                   'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                   'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"><w:body>'
                   '<w:p><w:r><w:t>Contraseñas y cuentas — confidencial</w:t></w:r></w:p>'
                   '<w:p><w:r><w:drawing><wp:inline><wp:extent cx="9525" cy="9525"/><wp:docPr id="1" name="i"/>'
                   '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic>'
                   '<pic:nvPicPr><pic:cNvPr id="1" name="i"/><pic:cNvPicPr/></pic:nvPicPr>'
                   '<pic:blipFill><a:blip r:link="rIdImg"/></pic:blipFill>'
                   '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="9525" cy="9525"/></a:xfrm>'
                   '<a:prstGeom prst="rect"/></pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>'
                   '</w:body></w:document>')
    return buf.getvalue()


PIXEL = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
         b"\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7\x35\x81\x84\x00\x00\x00\x00IEND\xaeB`\x82")
