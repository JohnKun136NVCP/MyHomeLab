#!/usr/bin/env bash
# ======================================================================
#  Regresa la Pi a como estaba ANTES del modo puente, en un solo paso:
#
#    sudo ./hl bridge-off            (o: sudo ./scripts/bridge-off.sh)
#    sudo ./hl bridge-off --no-test  sin la prueba de 1 minuto al final
#
#  1. Quita br0, su regla de firewall y la regla del adaptador USB.
#  2. Devuelve la conexión normal de eth0 (DHCP del módem).
#  3. homelab.yml → bridge_mode: false, interfaz de casa eth0.
#     .env → CAPTURE_INTERFACES sin br0 y HOMELAB_HOST con la IP de eth0.
#  4. Reinicia netwatch, bot y Suricata con eso.
#  5. Prueba 1 minuto: ping al módem y a internet, voltaje y la Wi-Fi de la Pi,
#     para saber de dónde viene la intermitencia.
#
#  Cables al terminar:  Módem ── switch ── (routers, Pi eth0)   y el adaptador USB fuera.
# ======================================================================
set -uo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
[[ $EUID -eq 0 ]] || exec sudo "$0" "$@"
TEST=1; [[ " $* " == *" --no-test "* ]] && TEST=0
B=$'\e[1m'; G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; N=$'\e[0m'
step() { echo; echo "${B}== $*${N}"; }
ok() { echo "  ${G}✔${N} $*"; }
warn() { echo "  ${Y}⚠${N} $*"; }
UP=eth0

echo "${B}Voy a quitar el modo puente y dejar la Pi como equipo normal de la casa.${N}"
echo "Conecta así (si no lo has hecho):  Módem → switch,  y el cable de eth0 de la Pi → switch o módem."
echo "El adaptador USB ya no hace falta: desconéctalo (le quita carga a la corriente)."
read -r -p "¿Listo? [S/n] " r; [[ -z $r || $r =~ ^[sSyY] ]] || exit 0

# ------------------------------------------------------------ 1. red
step "Red de la Pi"
if command -v nmcli >/dev/null; then
  nmcli con delete br0 bridge-br0-up bridge-br0-down >/dev/null 2>&1 && ok "br0 quitado" || ok "no había br0"
  # La conexión de cable de eth0 (la de siempre). Si no existe, se crea una por DHCP.
  con="$(nmcli -t -f NAME,TYPE con show | awk -F: '$2=="802-3-ethernet"{print $1}' | while IFS= read -r c; do
          dev="$(nmcli -g connection.interface-name con show "$c" 2>/dev/null)"
          [[ -z $dev || $dev == "$UP" ]] && { echo "$c"; break; }; done)"
  if [[ -z $con ]]; then
    con="homelab-$UP"; nmcli con add type ethernet ifname "$UP" con-name "$con" ipv4.method auto ipv6.method auto >/dev/null
  fi
  nmcli con modify "$con" connection.interface-name "$UP" connection.autoconnect yes ipv4.method auto >/dev/null 2>&1
  nmcli con up "$con" >/dev/null 2>&1 && ok "eth0 con «$con»" || warn "eth0 no levantó (¿cable conectado?)"
else
  warn "No hay NetworkManager; quita br0 a mano"
fi
systemctl disable --now homelab-bridge-fw.service >/dev/null 2>&1
rm -f /etc/systemd/system/homelab-bridge-fw.service; systemctl daemon-reload
for ch in DOCKER-USER FORWARD; do
  while iptables -D "$ch" -m physdev --physdev-is-bridged -i br0 -o br0 -j ACCEPT 2>/dev/null; do :; done
  while iptables -D "$ch" -i br0 -o br0 -j ACCEPT 2>/dev/null; do :; done
done
ok "regla de reenvío del puente quitada"
rm -f /etc/udev/rules.d/90-homelab-usb-eth.rules; udevadm control --reload-rules 2>/dev/null || true
command -v nft >/dev/null && nft delete table bridge homelab 2>/dev/null && ok "tabla nftables del puente quitada"

IP=""
for _ in $(seq 1 20); do IP="$(ip -4 -o addr show "$UP" 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -1)"; [[ -n $IP ]] && break; sleep 1; done
[[ -n $IP ]] && ok "IP de la Pi en eth0: ${B}$IP${N}" || warn "eth0 todavía sin IP"

# ------------------------------------------------------------ 2. configuración
step "Configuración del homelab"
if [[ -f config/homelab.yml ]]; then
  cp -a config/homelab.yml "config/homelab.yml.bak-$(date +%Y%m%d-%H%M%S)"
  sed -i -E 's/^(\s*bridge_mode:\s*)true/\1false/; s/^(\s*interface:\s*)br0(\b.*)?$/\1eth0\2/' config/homelab.yml
  ok "homelab.yml: bridge_mode false, interfaz de casa eth0 (copia .bak al lado)"
fi
if [[ -f .env ]]; then
  cp -a .env ".env.bak-$(date +%Y%m%d-%H%M%S)"
  setv() { local tmp; tmp="$(mktemp)"; K="$1" V="$2" awk 'BEGIN{k=ENVIRON["K"];v=ENVIRON["V"];d=0} $0~"^"k"=" {if(!d)print k"="v;d=1;next} {print} END{if(!d)print k"="v}' .env > "$tmp"; cat "$tmp" > .env; rm -f "$tmp"; }
  cur="$(grep -E '^CAPTURE_INTERFACES=' .env | tail -1 | cut -d= -f2- | tr -d "\"'")"
  if [[ -n $cur ]]; then
    new="$(tr ', ' '\n\n' <<<"$cur" | sed 's/^br0$/eth0/' | awk 'NF && !s[$0]++' | paste -sd' ' -)"
    setv CAPTURE_INTERFACES "\"$new\""; ok "CAPTURE_INTERFACES=\"$new\""
  fi
  sed -i '/^CAPTURE_INTERFACE=br0$/d' .env
  [[ -n $IP ]] && { setv HOMELAB_HOST "$IP"; ok "HOMELAB_HOST=$IP"; }
fi

# ------------------------------------------------------------ 3. servicios
step "Servicios"
if command -v docker >/dev/null && [[ -f .env ]]; then
  docker compose -f hosts/pi/docker-compose.yml --env-file .env up -d >/dev/null 2>&1 \
    && docker compose -f hosts/pi/docker-compose.yml --env-file .env restart netwatch bot >/dev/null 2>&1 \
    && ok "netwatch y bot reiniciados (Suricata con las interfaces nuevas)" \
    || warn "revisa: docker compose -f hosts/pi/docker-compose.yml --env-file .env up -d"
fi
if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q "on br0"; then
  echo "  (Hay reglas de UFW para br0; no estorban. Si quieres quitarlas: sudo ./hl firewall)"
fi

# ------------------------------------------------------------ 4. prueba
if ((TEST)); then
  step "Prueba de 1 minuto (no toques nada)"
  GW="$(ip route show default dev "$UP" 2>/dev/null | awk '{print $3; exit}')"; GW="${GW:-192.168.1.254}"
  WSSID0="$(iwgetid -r 2>/dev/null || nmcli -t -f ACTIVE,SSID dev wifi 2>/dev/null | awk -F: '$1=="yes"{print $2;exit}')"
  V0="$(dmesg 2>/dev/null | grep -c 'Undervoltage detected')"
  ping -c 60 -i 1 -W 1 "$GW" > /tmp/hl-gw.txt 2>&1 &
  ping -c 60 -i 1 -W 1 1.1.1.1 > /tmp/hl-net.txt 2>&1 &
  wait
  V1="$(dmesg 2>/dev/null | grep -c 'Undervoltage detected')"
  WSSID1="$(iwgetid -r 2>/dev/null || nmcli -t -f ACTIVE,SSID dev wifi 2>/dev/null | awk -F: '$1=="yes"{print $2;exit}')"
  loss() { grep -oE '[0-9.]+% packet loss' "$1" | cut -d% -f1; }
  rtt() { awk -F'/' '/rtt|round-trip/{printf "%.1f ms prom · %.0f ms máx", $5, $6}' "$1"; }
  lg="$(loss /tmp/hl-gw.txt)"; ln="$(loss /tmp/hl-net.txt)"
  echo "  Módem ($GW):   ${lg:-?}% perdido · $(rtt /tmp/hl-gw.txt)"
  echo "  Internet:       ${ln:-?}% perdido · $(rtt /tmp/hl-net.txt)"
  echo "  Bajo voltaje:   $((V1 - V0)) aviso(s) en este minuto · $(vcgencmd get_throttled 2>/dev/null || echo '?')"
  [[ -n $WSSID0 ]] && echo "  Wi-Fi de la Pi: $WSSID0 → $WSSID1"
  echo
  echo "${B}Qué quiere decir:${N}"
  if [[ ${lg%.*} -gt 0 ]]; then
    echo "  ${R}●${N} Se pierden paquetes hasta el MÓDEM: es local → corriente de la Pi, el cable o el switch."
    (( V1 > V0 )) && echo "    Y hubo bajo voltaje en ese minuto: es el cargador. Pon el oficial (5.1 V 3 A) o un hub con corriente."
  elif [[ ${ln%.*} -gt 0 ]]; then
    echo "  ${Y}●${N} El módem responde bien pero internet no: es tu proveedor o el módem, no la Pi."
    echo "    Prueba desde otro equipo con cable; si también falla, repórtalo al proveedor."
  else
    echo "  ${G}●${N} La Pi y el internet estuvieron estables este minuto."
    (( V1 > V0 )) && echo "    Aun así hubo bajo voltaje: la intermitencia puede volver cuando la Pi trabaje más."
  fi
  [[ -n $WSSID0 && $WSSID0 != "$WSSID1" ]] && echo "  ${Y}●${N} La Wi-Fi de la Pi cambió de red: el roaming. Si entras por Wi-Fi, eso corta tu SSH."
fi

echo
echo "${G}${B}✅ La Pi ya no está en modo puente.${N}  Panel y SSH en ${B}${IP:-la IP de eth0}${N}."
echo "Para volver al modo puente más adelante: docs/modo-puente.md"
