"""Consola del panel (como el CLI de un FortiGate): una lista fija de comandos, nunca un bash.

* Comandos de red (ping, traceroute, dig, ip, nmap, arp-scan) corren aquí, dentro de netwatch,
  sin shell y con argumentos validados. nmap solo a redes privadas.
* «show …» lee lo que netwatch ya sabe (equipos, eventos, AP).
* Lo que necesita root (status, restart, logs, lite, bridge…) se le pide a homelab-apply.sh,
  que vuelve a validar con su propia lista (scripts/lib/console_root.py).
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import ipaddress
import json
import re
import shlex
import shutil
import time

HOST = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)*\.?$")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
MAX_OUT = 64_000

ROOT = {"status", "ps", "check", "restart", "logs", "lite", "roam", "bridge", "disks", "backup", "test-backup",
        "bots", "bot", "mute", "unmute", "vps", "crowdsec", "photos", "honeypot", "wazuh", "scan", "update"}

HELP_LOCAL = [
    ("ping HOST [N]", "N paquetes (4); HOST = IP o nombre"),
    ("traceroute HOST", "camino hasta HOST"),
    ("dig NOMBRE [@SERVIDOR] [A|AAAA|MX|TXT|NS|CNAME|PTR]", "consulta DNS (ej. @192.168.1.69 para AdGuard)"),
    ("ip addr|route|neigh|link", "interfaces, rutas, vecinos ARP"),
    ("nmap IP|RED [full]", "puertos (solo redes privadas; «full» = 1000 puertos y versiones)"),
    ("arp-scan [INTERFAZ]", "quién está en la red local"),
    ("show devices [online|TEXTO]", "equipos que conoce el panel"),
    ("show events [N]", "últimos eventos"), ("show infra", "módem, routers y AP"),
    ("whoami", "tu usuario"), ("help / ?", "esta ayuda"), ("clear", "limpia la pantalla"),
]
HELP_ROOT = [
    ("status", "contenedores y si están sanos"), ("ps", "servicios de la Pi"),
    ("check", "diagnóstico completo"), ("restart SERVICIO", "reinicia un servicio"),
    ("logs SERVICIO [N]", "últimas N líneas (100)"),
    ("lite [status|on|off]", "modo ligero; lite on --keep immich"),
    ("roam [check|now]", "Wi-Fi de la Pi entre tus SSID"),
    ("bridge [status|diagnose]", "modo puente"), ("disks", "salud de los discos"),
    ("backup", "respaldo cifrado ahora"), ("test-backup", "prueba el último respaldo"),
    ("bots", "tus otros bots"), ("bot start|stop|restart NOMBRE", "un bot"),
    ("mute NOMBRE / unmute NOMBRE", "avisos de «no responde»"),
    ("vps [--mute|--unmute]", "por qué no se ve el VPS"),
    ("crowdsec [status|unban IP]", "IPs bloqueadas"), ("photos", "estado de Immich"),
    ("honeypot / wazuh", "estado"), ("scan", "vulnerabilidades (Trivy)"), ("update [--all]", "actualizar"),
]


class ConsoleError(Exception):
    pass


def commands() -> list[str]:
    """Para el autocompletar."""
    base = {u.split()[0] for u, _ in HELP_LOCAL + HELP_ROOT} | ROOT
    return sorted(base - {"help"} | {"help", "?", "show", "clear"})


def help_text() -> str:
    w = max(len(u) for u, _ in HELP_LOCAL + HELP_ROOT) + 2
    out = ["Red y diagnóstico (aquí mismo):"]
    out += [f"  {u.ljust(w)}{h}" for u, h in HELP_LOCAL]
    out += ["", "Homelab (los corre la Pi como root; pueden tardar):"]
    out += [f"  {u.ljust(w)}{h}" for u, h in HELP_ROOT]
    out += ["", "No es un bash: solo estos comandos. Tab completa · ↑ historial · Ctrl+L limpia."]
    return "\n".join(out)


def _host(a: str) -> str:
    with_ip = _maybe_ip(a)
    if with_ip:
        return with_ip
    if not HOST.match(a):
        raise ConsoleError(f"HOST inválido: {a}")
    return a


def _maybe_ip(a: str) -> str:
    try:
        return str(ipaddress.ip_address(a))
    except ValueError:
        return ""


def _private_target(a: str) -> str:
    try:
        net = ipaddress.ip_network(a, strict=False)
    except ValueError:
        raise ConsoleError("nmap solo acepta una IP o red (ej. 192.168.1.20 o 192.168.1.0/24)") from None
    if not (net.is_private or net.is_link_local) or net.is_loopback:
        raise ConsoleError("nmap solo a tus redes privadas (192.168.x.x, 10.x.x.x, 172.16-31.x.x)")
    if net.version == 4 and net.prefixlen < 22 or net.version == 6 and net.prefixlen < 120:
        raise ConsoleError("red demasiado grande: usa /22 o más chica")
    return str(net) if net.num_addresses > 1 else str(net.network_address)


def local_argv(argv: list[str], ifaces: list[str]) -> list[str]:
    c, a = argv[0], argv[1:]
    if c == "ping":
        if not 1 <= len(a) <= 2:
            raise ConsoleError("ping HOST [N]")
        n = a[1] if len(a) == 2 else "4"
        if not n.isdigit() or not 1 <= int(n) <= 20:
            raise ConsoleError("N entre 1 y 20")
        return ["ping", "-c", n, "-W", "2", _host(a[0])]
    if c in ("traceroute", "tracepath"):
        if len(a) != 1:
            raise ConsoleError("traceroute HOST")
        return ["tracepath", "-n", "-m", "20", _host(a[0])] if shutil.which("tracepath") else \
            ["traceroute", "-n", "-m", "20", _host(a[0])]
    if c in ("dig", "nslookup"):
        if not 1 <= len(a) <= 3:
            raise ConsoleError("dig NOMBRE [@SERVIDOR] [TIPO]")
        out = ["dig", "+time=3", "+tries=1", _host(a[0])]
        for x in a[1:]:
            if x.startswith("@"):
                out.append("@" + _host(x[1:]))
            elif x.upper() in ("A", "AAAA", "MX", "TXT", "NS", "CNAME", "PTR", "SOA"):
                out.append(x.upper())
            else:
                raise ConsoleError(f"no entiendo «{x}»")
        return out
    if c == "ip":
        sub = (a or ["addr"])[0]
        table = {"addr": ["ip", "-br", "addr"], "a": ["ip", "-br", "addr"], "route": ["ip", "route"],
                 "r": ["ip", "route"], "neigh": ["ip", "neigh"], "n": ["ip", "neigh"], "link": ["ip", "-br", "link"]}
        if len(a) > 1 or sub not in table:
            raise ConsoleError("ip addr|route|neigh|link")
        return table[sub]
    if c == "nmap":
        if not 1 <= len(a) <= 2 or (len(a) == 2 and a[1] != "full"):
            raise ConsoleError("nmap IP|RED [full]")
        t = _private_target(a[0])
        mode = ["-sV", "--top-ports", "1000"] if len(a) == 2 else ["-F"]
        return ["nmap", "-Pn", "-T4", "--max-retries", "1", "--host-timeout", "60s", *mode, t]
    if c == "arp-scan":
        if len(a) > 1 or (a and a[0] not in ifaces):
            raise ConsoleError("arp-scan [INTERFAZ]  (" + ", ".join(ifaces) + ")")
        return ["arp-scan", "--localnet", "--plain", "--retry=2"] + (["-I", a[0]] if a else [])
    raise ConsoleError(f"comando desconocido: {c} (escribe help)")


def _when(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%d/%m %H:%M") if ts else "—"


def show(a: list[str], db, mon) -> str:
    what = (a or ["?"])[0]
    if what in ("devices", "dispositivos"):
        q = " ".join(a[1:]).lower()
        rows = db.devices()
        if q == "online":
            rows = [d for d in rows if d.get("online")]
        elif q:
            rows = [d for d in rows if q in " ".join(str(d.get(k) or "") for k in
                                                     ("ip", "mac", "name", "hostname", "vendor")).lower()]
        rows.sort(key=lambda d: (not d.get("online"), tuple(int(x) if x.isdigit() else 0 for x in str(d.get("ip") or "").split("."))))
        out = [f"{'':2}{'IP':16}{'MAC':19}{'NOMBRE':28}VISTO"]
        for d in rows[:200]:
            name = d.get("name") or d.get("hostname") or d.get("vendor") or ""
            out.append(f"{'●' if d.get('online') else '○'} {str(d.get('ip') or ''):16}{d['mac']:19}{name[:27]:28}{_when(d.get('last_seen') or 0)}")
        return "\n".join(out) + f"\n{len(rows)} equipo(s)"
    if what in ("events", "eventos"):
        n = int(a[1]) if len(a) > 1 and a[1].isdigit() else 20
        evs = db.events(limit=min(n, 200))
        return "\n".join(f"{_when(e['ts'])}  {e['level'][:4]:5}{e['kind'][:14]:15}{e['title']}" for e in evs) or "Sin eventos."
    if what == "infra":
        st = getattr(mon, "infra_status", {}) or {}
        out = []
        for name, s in st.items():
            how = {"arp": " (por ARP)", "wifi": " (se oye su Wi-Fi)", "web": " (su página)"}.get(s.get("how", ""), "")
            lat = f"{s['latency']:.0f} ms" if s.get("latency") is not None else ""
            out.append(f"{'✅' if s.get('up') else '❌'} {name:24}{s.get('ip', ''):16}{lat}{how}")
        return "\n".join(out) or "Sin infraestructura configurada."
    raise ConsoleError("show devices [online|TEXTO] · show events [N] · show infra")


async def run_local(argv: list[str], timeout: float = 90) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, f"✘ tardó más de {int(timeout)} s; lo detuve"
    text = ANSI.sub("", out.decode("utf-8", "replace"))
    if len(text) > MAX_OUT:
        text = text[:MAX_OUT] + "\n… (cortado)"
    return proc.returncode or 0, text


def parse(line: str) -> list[str]:
    line = line.strip()
    if len(line) > 300:
        raise ConsoleError("línea demasiado larga")
    if any(ch in line for ch in "\n\r\x00`$;|&<>"):
        raise ConsoleError("eso no es un bash: sin ; | & > $ ni comillas invertidas")
    try:
        argv = shlex.split(line)
    except ValueError as e:
        raise ConsoleError(f"no entendí la línea: {e}") from None
    if len(argv) > 8:
        raise ConsoleError("demasiados argumentos")
    return argv


def root_action(argv: list[str]) -> str:
    """Acción para homelab-apply.sh (él vuelve a validar)."""
    return "console:" + base64.urlsafe_b64encode(json.dumps(argv).encode()).decode()


async def execute(line: str, user: str, db, mon, request_apply, ifaces: list[str]) -> dict:
    argv = parse(line)
    if not argv:
        return {"kind": "local", "code": 0, "output": ""}
    c = argv[0].lower()
    argv[0] = c
    if c in ("help", "?", "ayuda"):
        return {"kind": "local", "code": 0, "output": help_text()}
    if c == "whoami":
        return {"kind": "local", "code": 0, "output": user}
    db.add_event("info", "consola", f"{user}: {' '.join(argv)}"[:200])
    if c == "show":
        return {"kind": "local", "code": 0, "output": show(argv[1:], db, mon)}
    if c in ROOT:
        req = request_apply(action=root_action(argv))
        return {"kind": "root", "ts": req["ts"]}
    code, out = await run_local(local_argv(argv, ifaces))
    return {"kind": "local", "code": code, "output": out}
