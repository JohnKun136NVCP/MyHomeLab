#!/usr/bin/env bash
# ======================================================================
#  Modo puente: la Raspberry queda ENTRE el módem y tus Access Points.
#
#      Módem ──cable── [eth0  Raspberry  eth1] ──cable── switch / AP Tenda
#                              br0 (con la IP de la Pi)
#
#  Así todo lo que sale a internet cruza la Pi: tráfico por dispositivo,
#  Suricata ve todo y las reglas ACL cortan de verdad.
#  Necesitas un adaptador USB 3.0 → Gigabit Ethernet (eth1).
#
#  ⚠ Si la Pi se apaga, la casa se queda sin internet hasta que conectes el
#    módem directo al AP. Deja un cable a la mano. Lee docs/modo-puente.md.
#
#    sudo ./scripts/pi-bridge.sh activar eth0 eth1
#    sudo ./scripts/pi-bridge.sh desactivar
#    sudo ./scripts/pi-bridge.sh estado
#    sudo ./scripts/pi-bridge.sh diagnostico | reparar
# ======================================================================
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/lib/flags.sh"; hl_flags "$@"; set -- "${HL_ARGS[@]}"   # opciones en inglés (acepta las de antes en español)
ACTION="${1:-estado}"; UP="${2:-eth0}"; DOWN="${3:-eth1}"
[[ $EUID -eq 0 ]] || { echo "Córrelo con sudo"; exit 1; }
command -v nmcli >/dev/null || { echo "Este script usa NetworkManager (Raspberry Pi OS Bookworm lo trae)."; exit 1; }

case "$ACTION" in
  activar)
    ip link show "$DOWN" >/dev/null 2>&1 || { echo "No veo $DOWN. ¿Conectaste el adaptador USB?"; exit 1; }
    echo "==> Creando br0 con $UP + $DOWN (IP por DHCP del módem)"
    nmcli con delete br0 bridge-br0-up bridge-br0-down >/dev/null 2>&1 || true
    nmcli con add type bridge ifname br0 con-name br0 ipv4.method auto ipv6.method auto \
          bridge.stp yes bridge.forward-delay 4   # STP: si hay un cable que cierra un círculo, corta el bucle en vez de tumbar la red
    nmcli con add type bridge-slave ifname "$UP" master br0 con-name bridge-br0-up
    nmcli con add type bridge-slave ifname "$DOWN" master br0 con-name bridge-br0-down
    # Las conexiones viejas de eth0/eth1 ya no se usan
    # (los nombres traen espacios, p. ej. «Conexión cableada 1»: leer línea por línea)
    while IFS= read -r c; do
      [[ -n $c && $c != bridge-br0-* ]] && nmcli con modify "$c" connection.autoconnect no || true
    done < <(nmcli -t -f NAME,DEVICE con show | awk -F: -v a="$UP" -v b="$DOWN" '$2==a||$2==b{print $1}')
    # Adaptadores USB baratos (p. ej. 35b5:3611 «NX7303/GIGA») arrancan como un CD de drivers
    # para Windows; al reiniciar a veces se quedan así y eth1 desaparece. Expulsarlo los pasa a red.
    cat > /etc/udev/rules.d/90-homelab-usb-eth.rules <<'RULE'
ACTION=="add", SUBSYSTEM=="block", ATTRS{idVendor}=="35b5", ATTRS{idProduct}=="3611", RUN+="/usr/bin/eject /dev/%k"
ACTION=="add", SUBSYSTEM=="block", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="8151", RUN+="/usr/bin/eject /dev/%k"
RULE
    udevadm control --reload-rules 2>/dev/null || true
    # Docker pone la cadena FORWARD de iptables en DROP y, con br_netfilter, eso también
    # aplica al tráfico que cruza br0: sin esta regla la casa se quedaría sin internet.
    cat > /etc/systemd/system/homelab-bridge-fw.service <<'UNIT'
[Unit]
Description=MyHomeLab: deja pasar el trafico del puente br0 aunque Docker/UFW esten activos
After=docker.service ufw.service network-online.target
Wants=network-online.target
# Se vuelve a aplicar cada vez que Docker arranca o se reinicia (rehace sus cadenas)
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'iptables -N DOCKER-USER 2>/dev/null; \
  iptables -C DOCKER-USER -m physdev --physdev-is-bridged -i br0 -o br0 -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER -m physdev --physdev-is-bridged -i br0 -o br0 -j ACCEPT; \
  iptables -C FORWARD -m physdev --physdev-is-bridged -i br0 -o br0 -j ACCEPT 2>/dev/null || iptables -I FORWARD 1 -m physdev --physdev-is-bridged -i br0 -o br0 -j ACCEPT'

[Install]
WantedBy=multi-user.target docker.service
UNIT
    systemctl daemon-reload
    systemctl enable homelab-bridge-fw.service
    systemctl restart homelab-bridge-fw.service
    # Las conexiones viejas siguen dueñas de eth0/eth1 hasta que se levantan las del puente
    nmcli con up bridge-br0-up || true
    nmcli con up bridge-br0-down || true
    nmcli con up br0 || true
    sleep 5
    ip -br link show br0
    ip -br link show "$UP"; ip -br link show "$DOWN"
    echo
    echo "✅ Puente activo. Ahora:"
    echo "   1) config/homelab.yml → network.bridge_mode: true, interface: br0"
    echo "   2) .env → CAPTURE_INTERFACES="br0 wlan0"  (para Suricata)"
    echo "   3) docker compose -f hosts/pi/docker-compose.yml --env-file .env up -d"
    echo "   La IP de la Pi pudo cambiar: revisa con 'ip -4 addr show br0' y ajusta HOMELAB_HOST."
    ;;
  desactivar)
    nmcli con delete br0 bridge-br0-up bridge-br0-down 2>/dev/null || true
    while IFS= read -r c; do
      [[ -n $c ]] && nmcli con modify "$c" connection.autoconnect yes || true
    done < <(nmcli -t -f NAME,TYPE con show | awk -F: '$2=="802-3-ethernet"{print $1}')
    # Solo una conexión de CABLE (antes podía agarrar un perfil de Wi-Fi y mover wlan0)
    c="$(nmcli -t -f NAME,TYPE con show | awk -F: '$2=="802-3-ethernet"{print $1}' | while IFS= read -r n; do
          d="$(nmcli -g connection.interface-name con show "$n" 2>/dev/null)"; [[ -z $d || $d == "$UP" ]] && { echo "$n"; break; }; done)"
    [[ -n $c ]] && nmcli con up "$c" || nmcli con add type ethernet ifname "$UP" con-name "homelab-$UP" ipv4.method auto || true
    systemctl disable --now homelab-bridge-fw.service 2>/dev/null || true
    for ch in DOCKER-USER FORWARD; do        # las reglas ya cargadas también (no solo el servicio)
      while iptables -D "$ch" -m physdev --physdev-is-bridged -i br0 -o br0 -j ACCEPT 2>/dev/null; do :; done
      while iptables -D "$ch" -i br0 -o br0 -j ACCEPT 2>/dev/null; do :; done
    done
    rm -f /etc/udev/rules.d/90-homelab-usb-eth.rules; udevadm control --reload-rules 2>/dev/null || true
    rm -f /etc/systemd/system/homelab-bridge-fw.service
    echo "Puente eliminado. Pon bridge_mode: false en homelab.yml (o usa sudo ./hl bridge-off, que hace todo)."
    ;;
  estado)
    ip -br link show type bridge || true
    bridge link 2>/dev/null || true
    ip -4 -br addr show br0 2>/dev/null || echo "br0 no existe (modo pasivo)"
    nft list table bridge homelab 2>/dev/null | head -20 || true
    ;;
  diagnostico|diagnose)
    echo "== Puente";            ip -br link show br0; bridge link 2>/dev/null | grep -E "eth|enx" || true
    echo "== IP y rutas";        ip -4 -br addr show br0; ip route | grep default
    echo "== Regla del puente";  systemctl is-active homelab-bridge-fw.service || true
    iptables -S DOCKER-USER 2>/dev/null | grep br0 || echo "  ✘ falta la regla en DOCKER-USER"
    iptables -S FORWARD 2>/dev/null | grep -E "^-P|br0" || true
    echo "== MAC bloqueadas por netwatch"; nft list set bridge homelab blocked 2>/dev/null | grep -A2 elements || echo "  (ninguna)"
    echo "== Internet desde la Pi"
    ping -c2 -W2 1.1.1.1 >/dev/null && echo "  ✔ 1.1.1.1" || echo "  ✘ sin salida por IP"
    getent hosts google.com >/dev/null && echo "  ✔ DNS" || echo "  ✘ DNS no resuelve"
    echo "== Corriente";         vcgencmd get_throttled 2>/dev/null || true
    ;;
  reparar|repair)
    systemctl daemon-reload; systemctl restart homelab-bridge-fw.service
    nmcli con up br0 >/dev/null 2>&1 || true
    "$0" diagnostico
    ;;
  *) echo "Uso: sudo $0 activar|desactivar|estado|diagnostico|reparar [eth_al_modem] [eth_a_los_AP]"; exit 1 ;;
esac
