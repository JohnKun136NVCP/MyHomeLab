#!/usr/bin/env bash
# Vigía: análisis de seguridad de las cámaras (en la PC, junto a Frigate).
#
#   ./hl vigia                  lo enciende (crea config/vigia.yml, usuario y token)
#   ./hl vigia --pose           con postura (trepar): instala YOLO-pose (~1.5 GB)
#   ./hl vigia --ia [MODELO]    con descripción por IA local (Ollama; por defecto qwen2.5vl:3b)
#   ./hl vigia test             manda un aviso de prueba
#   ./hl vigia status · ./hl vigia remove
#
# Después, en la Pi: cameras.vigia_url: http://IP-de-la-PC:5080 y VIGIA_TOKEN (el mismo) en su .env,
# y ./hl restart bot  → los avisos te llegan por Telegram con foto, y la Pi le dice si hay alguien en casa.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
if docker info >/dev/null 2>&1; then D=(docker); else D=(sudo docker); fi
S=("${D[@]}" compose -f hosts/server/docker-compose.yml --env-file .env)
G=$'\e[32m'; Y=$'\e[33m'; B=$'\e[1m'; N=$'\e[0m'
cmd="${1:-enable}"; shift || true
envget() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2-; }
putv() { local tmp; tmp="$(mktemp)"; K="$1" V="$2" awk 'BEGIN{k=ENVIRON["K"];v=ENVIRON["V"];d=0} $0~"^"k"=" {if(!d)print k"="v;d=1;next} {print} END{if(!d)print k"="v}' .env > "$tmp"; cat "$tmp" > .env; rm -f "$tmp"; }
profiles() { envget COMPOSE_PROFILES | tr -d "\"' "; }
addprof() { local p; p="$(profiles)"; [[ ",$p," == *",$1,"* ]] || putv COMPOSE_PROFILES "${p:+$p,}$1"; }

case "$cmd" in
  enable|--pose|--ia)
    [[ -f .env ]] || { echo "Falta .env (¿estás en la carpeta del homelab en la PC?)"; exit 1; }
    [[ -f config/vigia.yml ]] || { cp config/vigia.example.yml config/vigia.yml; echo "  Creé config/vigia.yml: pon los nombres de tus cámaras y zonas."; }
    [[ -n "$(envget VIGIA_TOKEN)" ]] || putv VIGIA_TOKEN "$(openssl rand -hex 24)"
    [[ -n "$(envget VIGIA_PASSWORD)" ]] || { pw="$(openssl rand -base64 12 | tr -d '/+=')"; putv VIGIA_PASSWORD "$pw"; NEWPW="$pw"; }
    if [[ $cmd == --pose || " $* " == *" --pose "* ]]; then putv VIGIA_POSE 1; echo "  Postura activada (la imagen tarda más en construirse)."; fi
    if [[ $cmd == --ia || " $* " == *" --ia "* ]]; then
      model="${1:-}"; [[ $model == --* || -z $model ]] && model="qwen2.5vl:3b"
      addprof ia; putv OLLAMA_URL http://ollama:11434; putv OLLAMA_MODEL "$model"
      "${S[@]}" up -d ollama
      echo "  Bajando el modelo $model (varios GB, una vez)…"
      "${S[@]}" exec -T ollama ollama pull "$model"
    fi
    addprof vigia
    "${S[@]}" up -d --build vigia
    ip="$(hostname -I | awk '{print $1}')"
    echo "${G}✔ Vigía encendido:${N} ${B}http://$ip:5080${N}  (usuario $(envget VIGIA_USER || echo admin))"
    [[ -n ${NEWPW:-} ]] && echo "  Contraseña: ${B}$NEWPW${N}  (guárdala en Vaultwarden; está en VIGIA_PASSWORD de .env)"
    echo
    echo "  En la ${B}Pi${N} (para los avisos por Telegram y saber si hay alguien en casa):"
    echo "    homelab.yml → cameras: {vigia_url: http://$ip:5080}   y   presence: {devices: [\"Celular de …\"]}"
    echo "    .env → VIGIA_TOKEN=$(envget VIGIA_TOKEN)"
    echo "    ./hl restart bot" ;;

  test|prueba)
    tok="$(envget VIGIA_TOKEN)"
    curl -fsS -X POST -H "Authorization: Bearer $tok" http://127.0.0.1:5080/api/test && echo "  ✔ Aviso de prueba creado (llega por Telegram si la Pi ya está configurada)." ;;

  status|estado)
    "${S[@]}" ps vigia ollama 2>/dev/null || true
    curl -fsS -H "Authorization: Bearer $(envget VIGIA_TOKEN)" http://127.0.0.1:5080/api/status | python3 -m json.tool | head -40 ;;

  remove|off)
    p="$(profiles)"; putv COMPOSE_PROFILES "$(tr ',' '\n' <<<"$p" | grep -vxE 'vigia|ia' | paste -sd, -)"
    "${S[@]}" --profile vigia --profile ia rm -sf vigia ollama >/dev/null 2>&1 || true
    echo "Vigía apagado (sus datos quedan en el volumen vigia_data)." ;;

  -h|--help|help) sed -n 2,12p "$0" ;;
  *) echo "Comando desconocido: $cmd"; sed -n 2,12p "$0"; exit 1 ;;
esac
