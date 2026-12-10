#!/usr/bin/env bash
# Wazuh: SIEM del homelab (registros de tus equipos, integridad de archivos, configuración
# insegura según CIS y vulnerabilidades de sus programas). Pila oficial «single-node».
#
#   sudo ./hl wazuh                 instala y levanta (revisa RAM, CPU y disco antes)
#   sudo ./hl wazuh --force         instalar aunque falte memoria (la Pi puede ir lenta)
#   ./hl wazuh status               contenedores y dirección del tablero
#   ./hl wazuh agent                cómo instalar el agente en Linux / Windows / Mac
#   sudo ./hl wazuh password        cambia la contraseña del usuario «admin» del tablero
#   sudo ./hl wazuh remove          lo apaga (con --purge borra también sus datos)
#
# Pide 4 núcleos y 6-8 GB de RAM. Lo ideal es la PC del homelab; en una Pi 4 de 8 GB arranca,
# pero ella sola ya corre muchas cosas. Tablero: https://IP:9443 (WAZUH_PORT en .env).
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
REPO="$PWD"
WDIR="${WAZUH_DIR:-/srv/homelab-wazuh}"
WVER="${WAZUH_VERSION:-4.14.8}"
PORT="$(grep -E '^WAZUH_PORT=' .env 2>/dev/null | cut -d= -f2- || true)"; PORT="${PORT:-9443}"
G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; B=$'\e[1m'; N=$'\e[0m'
cmd="${1:-install}"; shift || true
DC=(docker compose --project-name homelab-wazuh -f "$WDIR/single-node/docker-compose.yml")
my_ip() { hostname -I 2>/dev/null | awk '{print $1}'; }
lan_nets() { python3 -c '
import yaml; c=yaml.safe_load(open("config/homelab.yml")) or {}
fw=c.get("firewall") or {}; nets=[n.get("cidr") for n in (c.get("network") or {}).get("networks") or [] if n.get("cidr")]
print("\n".join(fw.get("lan_networks") or nets or ["192.168.1.0/24"]))' 2>/dev/null || echo 192.168.1.0/24; }

case "$cmd" in
  install|--force)
    [[ $EUID -eq 0 ]] || exec sudo "$0" install "$@"
    FORCE=0; [[ $cmd == --force || "${1:-}" == --force ]] && FORCE=1
    arch="$(uname -m)"; cores="$(nproc)"
    mem_gb=$(( $(awk '/MemTotal/ {print $2}' /proc/meminfo) / 1024 / 1024 ))
    avail_gb=$(( $(awk '/MemAvailable/ {print $2}' /proc/meminfo) / 1024 / 1024 ))
    d=/srv; [[ -d $d ]] || d=/
    disk_gb=$(( $(df --output=avail -k "$d" | tail -1) / 1024 / 1024 ))
    echo "${B}Equipo:${N} $arch · $cores núcleos · RAM $mem_gb GB (libre ~$avail_gb GB) · disco libre $disk_gb GB"
    [[ $arch =~ ^(x86_64|aarch64)$ ]] || { echo "${R}Wazuh necesita 64 bits (x86_64 o arm64).${N}"; exit 1; }
    probs=()
    ((cores >= 4)) || probs+=("pide 4 núcleos")
    ((mem_gb >= 7)) || probs+=("pide 8 GB de RAM")
    ((avail_gb >= 3)) || probs+=("hay solo ~$avail_gb GB libres (necesita ~3)")
    ((disk_gb >= 30)) || probs+=("hay $disk_gb GB de disco libre (pide 50)")
    if ((${#probs[@]})) && ((!FORCE)); then
      echo "${Y}No lo instalo todavía:${N} ${probs[*]}."
      echo "  Lo ideal es la PC del homelab. Si quieres probar aquí de todos modos:  sudo ./hl wazuh --force"
      exit 1
    fi
    ((${#probs[@]})) && echo "${Y}Sigo con --force: ${probs[*]}.${N}"
    command -v git >/dev/null || apt-get install -y -qq git
    # OpenSearch lo necesita
    sysctl -w vm.max_map_count=262144 >/dev/null
    echo "vm.max_map_count=262144" > /etc/sysctl.d/90-homelab-wazuh.conf
    if [[ ! -d $WDIR/.git ]]; then
      tag="v$WVER"
      if ! git ls-remote --exit-code --tags https://github.com/wazuh/wazuh-docker "$tag" >/dev/null 2>&1; then
        tag="$(git ls-remote --tags --refs https://github.com/wazuh/wazuh-docker 'v4.*' | awk -F/ '{print $3}' \
               | grep -E '^v4\.[0-9]+\.[0-9]+$' | sort -V | tail -1)"
        echo "  No existe v$WVER; uso la más nueva: $tag"
      fi
      git clone -q --depth 1 -b "$tag" https://github.com/wazuh/wazuh-docker "$WDIR"
    fi
    cd "$WDIR/single-node"
    # Puertos: el tablero no en 443 (lo usa tu nginx/Caddy) y sin 514/udp (ya es el syslog del panel)
    python3 - "$PORT" <<'PY'
import re, sys
p = "docker-compose.yml"; s = open(p).read()
s = re.sub(r'"?443:5601"?', f'"{sys.argv[1]}:5601"', s)
s = re.sub(r'\n\s*- "?514:514/udp"?', "", s)
open(p, "w").write(s)
PY
    if [[ ! -f config/wazuh_indexer_ssl_certs/root-ca.pem ]]; then
      echo "  Generando certificados internos…"
      docker compose -f generate-indexer-certs.yml run --rm generator >/dev/null
    fi
    echo "  Bajando imágenes (≈3 GB la primera vez) y arrancando…"
    "${DC[@]}" up -d
    # firewall: tablero y agentes solo desde tus redes
    if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
      for n in $(lan_nets); do
        for p in "$PORT/tcp" 1514/tcp 1515/tcp 55000/tcp; do ufw allow from "$n" to any port "${p%/*}" proto "${p#*/}" comment wazuh >/dev/null; done
      done
      echo "  UFW: Wazuh abierto solo para $(lan_nets | paste -sd' ' -)"
    fi
    grep -q '^WAZUH_PORT=' "$REPO/.env" || echo "WAZUH_PORT=$PORT" >> "$REPO/.env"
    cd "$REPO"
    echo
    echo "${G}✔ Wazuh arrancando${N} (el tablero tarda 2-5 min la primera vez)."
    echo "  Tablero:  ${B}https://$(my_ip):$PORT${N}   usuario admin / contraseña SecretPassword"
    echo "  ${Y}Cámbiala ya:${N}  sudo ./hl wazuh password"
    echo "  Agentes:  ./hl wazuh agent" ;;

  status|estado)
    [[ -f $WDIR/single-node/docker-compose.yml ]] || { echo "Wazuh no está instalado. sudo ./hl wazuh"; exit 0; }
    "${DC[@]}" ps
    echo "  Tablero: https://$(my_ip):$PORT"
    curl -sk -m 5 -o /dev/null -w "  Respuesta del tablero: %{http_code}\n" "https://127.0.0.1:$PORT" || echo "  El tablero aún no responde" ;;

  agent|agente)
    ip="$(my_ip)"
    cat <<EOF
${B}Agente de Wazuh${N} (manager: $ip). En cada equipo, como administrador:

${B}Linux (Debian/Ubuntu, Raspberry Pi):${N}
  curl -s https://packages.wazuh.com/key/GPG-KEY-WAZUH | sudo gpg --dearmor -o /usr/share/keyrings/wazuh.gpg
  echo "deb [signed-by=/usr/share/keyrings/wazuh.gpg] https://packages.wazuh.com/4.x/apt/ stable main" | sudo tee /etc/apt/sources.list.d/wazuh.list
  sudo apt update && sudo WAZUH_MANAGER="$ip" WAZUH_AGENT_NAME="\$(hostname)" apt install -y wazuh-agent
  sudo systemctl enable --now wazuh-agent

${B}Windows (PowerShell como administrador):${N}
  Invoke-WebRequest -Uri https://packages.wazuh.com/4.x/windows/wazuh-agent-$WVER-1.msi -OutFile \$env:tmp\\wazuh-agent.msi
  msiexec.exe /i \$env:tmp\\wazuh-agent.msi /q WAZUH_MANAGER="$ip" WAZUH_AGENT_NAME="\$env:COMPUTERNAME"
  NET START WazuhSvc

${B}Mac:${N} en el tablero → Agents → Deploy new agent → macOS (te da el comando con tu IP).

Esta misma Pi también puede tener su agente (comando de Linux de arriba).
También en el tablero: ${B}Agents → Deploy new agent${N} arma el comando por ti.
EOF
    ;;

  password|contraseña)
    [[ $EUID -eq 0 ]] || exec sudo "$0" password
    read -rsp "Nueva contraseña para admin (8+ caracteres, mayúscula, número y símbolo): " pw; echo
    [[ ${#pw} -ge 8 ]] || { echo "Muy corta."; exit 1; }
    c="$("${DC[@]}" ps -q wazuh.indexer)"
    [[ -n $c ]] || { echo "El indexador no está corriendo."; exit 1; }
    docker exec "$c" bash -c 'export JAVA_HOME=/usr/share/wazuh-indexer/jdk;
      bash /usr/share/wazuh-indexer/plugins/opensearch-security/tools/wazuh-passwords-tool.sh -u admin -p "$1"' _ "$pw" \
      && echo "${G}✔ Listo.${N} Si el tablero dice que no puede conectarse, pon la misma en INDEXER_PASSWORD de $WDIR/single-node/docker-compose.yml y corre: sudo ./hl wazuh" \
      || echo "${R}No se pudo.${N} Guía oficial: documentation.wazuh.com → Docker → Change the password of Wazuh users" ;;

  remove|quitar)
    [[ $EUID -eq 0 ]] || exec sudo "$0" remove "$@"
    [[ -f $WDIR/single-node/docker-compose.yml ]] || { echo "No está instalado."; exit 0; }
    if [[ "${1:-}" == --purge ]]; then
      read -rp "¿Borrar TODOS los datos de Wazuh (alertas, agentes)? escribe SI: " ok; [[ $ok == SI ]] || exit 1
      "${DC[@]}" down -v; rm -rf "$WDIR"
    else
      "${DC[@]}" down
    fi
    command -v ufw >/dev/null && for n in $(ufw status numbered | grep -i "# wazuh" | sed -E 's/^\[ *([0-9]+)\].*/\1/' | sort -rn); do ufw --force delete "$n" >/dev/null; done
    echo "${G}✔ Wazuh apagado.${N}" ;;

  -h|--help|help) sed -n 2,14p "$0" ;;
  *) echo "Comando desconocido: $cmd"; sed -n 2,14p "$0"; exit 1 ;;
esac
