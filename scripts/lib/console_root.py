#!/usr/bin/env python3
"""Consola del panel, lado root: la ÚNICA lista de comandos que se pueden correr como root.

homelab-apply.sh la llama con lo que pidió el panel (JSON en base64). Aquí se vuelve a
validar todo aunque el panel ya lo haya hecho: si alguien tomara el panel, solo podría
pedir estos comandos y con estos argumentos. Nunca se usa un shell: se arma una lista
de argumentos y se ejecuta tal cual.

    python3 scripts/lib/console_root.py <base64-json>   → corre el comando (stdout/stderr)
    python3 scripts/lib/console_root.py --list          → la lista, en JSON (para la ayuda)
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
LABEL = re.compile(r"^[\w .:()\-áéíóúüñÁÉÍÓÚÜÑ]{1,60}$")
COMPOSE = ["docker", "compose", "-f", "hosts/pi/docker-compose.yml", "--env-file", ".env"]


class Bad(Exception):
    pass


def services() -> set[str]:
    try:
        out = subprocess.run(COMPOSE + ["config", "--services"], cwd=REPO, capture_output=True,
                             text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {s.strip() for s in out.splitlines() if s.strip()}


def _svc(a: str) -> str:
    if not NAME.match(a) or a not in services():
        raise Bad(f"servicio desconocido: {a} (mira «ps»)")
    return a


def _ip(a: str) -> str:
    try:
        return str(ipaddress.ip_address(a))
    except ValueError:
        raise Bad(f"IP inválida: {a}") from None


def _one_of(a: list[str], *opts: str, default: str | None = None) -> str:
    if not a and default is not None:
        return default
    if len(a) == 1 and a[0] in opts:
        return a[0]
    raise Bad("opciones: " + " | ".join(opts))


def build(argv: list[str]) -> list[str]:
    """argv del usuario → argv que se ejecuta. Lanza Bad si no está permitido."""
    if not argv:
        raise Bad("comando vacío")
    c, a = argv[0], argv[1:]
    hl = ["./hl"]
    if c in ("status", "check", "disks", "backup", "test-backup", "scan", "ps"):
        if a:
            raise Bad(f"«{c}» no lleva argumentos")
        return hl + [c]
    if c == "lite":
        if len(a) == 3 and a[:2] == ["on", "--keep"]:
            keep = [k for k in a[2].split(",") if k]
            if not keep or not all(NAME.match(k) for k in keep):
                raise Bad("lite on --keep immich,suricata")
            return hl + ["lite", "on", "--keep", ",".join(keep)]
        return hl + ["lite", _one_of(a, "status", "on", "off", default="status")]
    if c == "roam":
        return hl + ["roam", _one_of(a, "check", "now", default="check")]
    if c == "restart":
        if len(a) != 1:
            raise Bad("restart SERVICIO")
        return hl + ["restart", _svc(a[0])]
    if c == "logs":
        if not 1 <= len(a) <= 2:
            raise Bad("logs SERVICIO [LÍNEAS]")
        n = a[1] if len(a) == 2 else "100"
        if not n.isdigit() or not 1 <= int(n) <= 1000:
            raise Bad("LÍNEAS entre 1 y 1000")
        return COMPOSE + ["logs", "--no-color", "--tail", n, _svc(a[0])]
    if c == "bots":
        _one_of(a, "list", default="list")
        return hl + ["bots", "list"]
    if c == "bot":
        if len(a) != 2 or a[0] not in ("start", "stop", "restart") or not NAME.match(a[1]):
            raise Bad("bot start|stop|restart NOMBRE")
        return ["./scripts/bots.sh", a[0], a[1]]
    if c in ("mute", "unmute"):
        name = " ".join(a)
        if not LABEL.match(name):
            raise Bad(f"{c} NOMBRE  (ej. {c} vps)")
        return hl + [c, name]
    if c == "vps":
        return hl + ["vps"] + ([_one_of(a, "--mute", "--unmute")] if a else [])
    if c == "bridge":
        sub = _one_of(a, "status", "diagnose", default="status")
        return ["./scripts/pi-bridge.sh", {"status": "estado", "diagnose": "diagnostico"}[sub]]
    if c == "crowdsec":
        if a[:1] == ["unban"] and len(a) == 2:
            return hl + ["crowdsec", "unban", _ip(a[1])]
        return hl + ["crowdsec", _one_of(a, "status", default="status")]
    if c == "photos":
        _one_of(a, "status", default="status")
        return ["./scripts/immich.sh", "--status"]
    if c in ("honeypot", "wazuh"):
        return hl + [c, _one_of(a, "status", default="status")]
    if c == "update":
        if a not in ([], ["--all"]):
            raise Bad("update [--all]")
        return hl + ["update"] + a
    raise Bad(f"comando desconocido: {c}")


HELP = [
    ("status", "contenedores y si están sanos"), ("ps", "servicios de la Pi"),
    ("check", "diagnóstico completo"), ("restart SERVICIO", "reinicia un servicio"),
    ("logs SERVICIO [N]", "últimas N líneas de su bitácora (100)"),
    ("lite [status|on|off]", "modo ligero; lite on --keep immich"),
    ("roam [check|now]", "Wi-Fi de la Pi entre tus SSID"),
    ("bridge [status|diagnose]", "modo puente"), ("disks", "salud de los discos"),
    ("backup", "respaldo cifrado ahora"), ("test-backup", "prueba el último respaldo"),
    ("bots", "tus otros bots"), ("bot start|stop|restart NOMBRE", "un bot"),
    ("mute NOMBRE / unmute NOMBRE", "avisos de «no responde»"),
    ("vps [--mute|--unmute]", "por qué no se ve el VPS"),
    ("crowdsec [status|unban IP]", "IPs bloqueadas"), ("photos", "estado de Immich"),
    ("honeypot", "trampa"), ("wazuh", "SIEM"), ("scan", "vulnerabilidades de imágenes (Trivy)"),
    ("update [--all]", "actualizar el homelab"),
]


def main() -> int:
    if sys.argv[1:] == ["--list"]:
        print(json.dumps([{"usage": u, "help": h} for u, h in HELP], ensure_ascii=False))
        return 0
    try:
        argv = json.loads(base64.urlsafe_b64decode(sys.argv[1].encode()).decode())
        if not isinstance(argv, list) or not all(isinstance(x, str) and len(x) < 200 for x in argv) or len(argv) > 8:
            raise Bad("petición inválida")
        cmd = build(argv)
    except (Bad, ValueError, IndexError) as e:
        print(f"✘ {e}")
        return 2
    env = {**os.environ, "TERM": "dumb", "NO_COLOR": "1", "HL_NONINTERACTIVE": "1"}
    print("$ " + " ".join(argv), flush=True)
    try:
        return subprocess.run(cmd, cwd=REPO, stdin=subprocess.DEVNULL, env=env, timeout=900).returncode
    except subprocess.TimeoutExpired:
        print("✘ tardó más de 15 minutos; lo detuve")
        return 124


if __name__ == "__main__":
    sys.exit(main())
