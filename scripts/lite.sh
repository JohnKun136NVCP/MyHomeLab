#!/usr/bin/env bash
# ======================================================================
#  Modo ligero: apaga lo pesado del homelab sin borrar nada (se prende igual que estaba).
#
#    ./hl lite              qué consume más ahora (RAM, CPU, temperatura, voltaje)
#    ./hl lite on           apaga lo pesado: Suricata, ntopng, honeypot, speedtest, Diun,
#                           Immich y Wazuh (si están aquí)
#    ./hl lite on --keep immich,suricata    igual, pero deja esos prendidos
#    ./hl lite off          prende otra vez exactamente lo que se apagó
#
#  Se queda prendido lo básico: panel (netwatch + Caddy), bot, AdGuard, Vaultwarden,
#  Authelia, Prometheus/Grafana/Alertmanager y tu servidor de Bot API.
#  Los datos no se tocan: fotos, alertas, contraseñas y configuración quedan igual.
# ======================================================================
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
if docker info >/dev/null 2>&1; then D=(docker); else D=(sudo docker); fi
B=$'\e[1m'; G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; N=$'\e[0m'
STATE=run/lite.state
mkdir -p run
cmd="${1:-status}"; shift || true
KEEP=""
while [[ $# -gt 0 ]]; do
  case "$1" in --keep|--dejar) KEEP=",${2:-},"; shift 2 ;; *) shift ;; esac
done

# Perfiles de la Pi que son pesados (los demás son lo básico)
HEAVY_PROFILES=(ids ntopng honeypot speedtest diun)
declare -A ALIAS=([suricata]=ids [ids]=ids [ntopng]=ntopng [honeypot]=honeypot [speedtest]=speedtest [diun]=diun)

envget() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d "\"'"; }
putv() { local tmp; tmp="$(mktemp)"; K="$1" V="$2" awk 'BEGIN{k=ENVIRON["K"];v=ENVIRON["V"];d=0} $0~"^"k"=" {if(!d)print k"="v;d=1;next} {print} END{if(!d)print k"="v}' .env > "$tmp"; cat "$tmp" > .env; rm -f "$tmp"; }
kept() { [[ $KEEP == *",$1,"* ]]; }

# Contenedores de cada grupo pesado (por etiqueta de compose o por nombre)
group_ids() {
  case "$1" in
    ids|ntopng|honeypot|speedtest|diun)
      local svcs; case "$1" in ids) svcs=suricata ;; ntopng) svcs="ntopng ntopng-redis" ;; *) svcs="$1" ;; esac
      for s in $svcs; do "${D[@]}" ps -q --filter label=com.docker.compose.project=homelab-pi --filter "label=com.docker.compose.service=$s"; done ;;
    immich) "${D[@]}" ps -q --filter name=immich_ ;;
    wazuh)  "${D[@]}" ps -q --filter label=com.docker.compose.project=single-node ;;
  esac
}

case "$cmd" in
  status|estado|"")
    echo "${B}Lo que más consume ahora${N} (RAM · CPU):"
    "${D[@]}" stats --no-stream --format '{{.MemUsage}}\t{{.CPUPerc}}\t{{.Name}}' \
      | awk -F'\t' '{split($1,m," "); v=m[1]; u=v; gsub(/[0-9.]/,"",u); n=v+0;
                     if(u=="GiB")n*=1024; else if(u=="KiB")n/=1024; printf "%8.0f MB  %7s  %s\n", n, $2, $3}' \
      | sort -rn | head -15
    echo
    free -h | awk 'NR<=2'
    echo "Carga: $(cut -d' ' -f1-3 /proc/loadavg)   Temperatura: $(( $(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null || echo 0) / 1000 )) °C"
    command -v vcgencmd >/dev/null && echo "Voltaje: $(vcgencmd get_throttled) (0x0 = bien)"
    echo
    if [[ -f $STATE ]]; then echo "${Y}Modo ligero ACTIVO${N} desde $(stat -c %y $STATE | cut -d. -f1).  ./hl lite off  para prender todo."
    else echo "Para apagar lo pesado sin borrar nada:  ${B}./hl lite on${N}   (ver arriba: Suricata, Immich y Wazuh suelen ser lo más grande)"; fi ;;

  on|encender)
    [[ -f .env ]] || { echo "Falta .env"; exit 1; }
    [[ -f $STATE ]] && { echo "El modo ligero ya está activo (./hl lite off para regresar)."; exit 0; }
    prof="$(envget COMPOSE_PROFILES)"
    echo "PROFILES=$prof" > "$STATE"
    newprof="$prof"
    for g in "${HEAVY_PROFILES[@]}" immich wazuh; do
      for k in "${!ALIAS[@]}"; do [[ ${ALIAS[$k]} == "$g" ]] && kept "$k" && continue 2; done
      kept "$g" && continue
      ids="$(group_ids "$g" | tr '\n' ' ')"
      if [[ " ${HEAVY_PROFILES[*]} " == *" $g "* ]]; then
        newprof="$(tr ',' '\n' <<<"$newprof" | grep -vx "$g" | paste -sd, -)"
      fi
      [[ -z ${ids// /} ]] && continue
      echo "STOP $g $ids" >> "$STATE"
      "${D[@]}" stop $ids >/dev/null && echo "  ${G}✔${N} apagado: $g"
    done
    [[ "$newprof" != "$prof" ]] && putv COMPOSE_PROFILES "$newprof"
    grep -q '^STOP' "$STATE" || echo "  No había nada pesado prendido."
    echo
    echo "Listo. Lo básico sigue funcionando. Mira el cambio con ${B}./hl lite${N}."
    echo "Si la Pi está en modo puente, Suricata era lo que más trabajo le daba por cada paquete." ;;

  off|apagar|restore)
    [[ -f $STATE ]] || { echo "El modo ligero no está activo."; exit 0; }
    prof="$(sed -n 's/^PROFILES=//p' "$STATE")"
    putv COMPOSE_PROFILES "$prof"
    while read -r _ g ids; do
      [[ -n $ids ]] && "${D[@]}" start $ids >/dev/null 2>&1 && echo "  ${G}✔${N} prendido: $g" || echo "  ${R}✘${N} no pude prender $g (prueba: docker compose … up -d)"
    done < <(grep '^STOP' "$STATE")
    rm -f "$STATE"
    echo "Todo como estaba." ;;

  -h|--help|help) sed -n 2,16p "$0" | sed -E 's/^# ?//' ;;
  *) echo "Comando desconocido: $cmd"; sed -n 2,16p "$0" | sed -E 's/^# ?//'; exit 1 ;;
esac
