#!/usr/bin/env bash
# ======================================================================
#  Aplica lo que pidió la web (Ajustes → «Guardar y aplicar»).
#  Lo corre systemd (homelab-apply.path) cuando aparece run/apply-request.
#  También se puede correr a mano:  sudo ./scripts/homelab-apply.sh
# ======================================================================
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
# «Actualizar» hace git pull y puede cambiar este mismo archivo mientras corre:
# bash lo lee poco a poco, así que trabajamos con una copia.
if [[ -z "${HL_APPLY_COPY:-}" ]]; then
  cp "$0" /tmp/homelab-apply.$$.sh
  HL_APPLY_COPY=1 HL_REPO="$REPO" exec bash /tmp/homelab-apply.$$.sh "$@"
fi
trap 'rm -f "$0"' EXIT
cd "${HL_REPO:-$REPO}"
REQ=run/apply-request
OUT=run/apply-result.json
LOG=run/apply.log
C=(docker compose -f hosts/pi/docker-compose.yml --env-file .env)

services="all"; force=""; action="apply"
if [[ -f "$REQ" ]]; then
  read -r services force action < <(python3 - "$REQ" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
s = r.get("services", "all")
print("all" if s == "all" else ",".join(s) or "all", ",".join(r.get("force", [])) or "-",
      r.get("action", "apply"))
PY
)
  [[ "$force" == "-" ]] && force=""
fi
owner="$(stat -c %U .)"
start=$(date +%s)
(
  echo "== $(date '+%F %T') ${action}: servicios=${services} recrear=${force:-ninguno}"
  case "$action" in
    console:*)                         # panel → Consola (lista fija en scripts/lib/console_root.py)
      python3 scripts/lib/console_root.py "${action#console:}"; exit $? ;;
    revisar)
      ./scripts/check.sh; exit 0 ;;
    probar-respaldo)                   # Sistema → simulacro de restauración
      ./scripts/test-backup.sh; exit $? ;;
    discos)
      ./scripts/disks.sh; exit $? ;;
    actualizar-todo)                   # Sistema → Actualizar todo (./hl update --all)
      ./scripts/update-all.sh; exit $? ;;
    escanear-imagenes)
      ./scripts/update-all.sh --scan-only; exit $? ;;
    respaldo)
      ./scripts/backup.sh; exit $? ;;
    home-enable:*|home-disable:*)      # panel → Inicio → En casa → Encender/Apagar
      n="${action#*:}"; what="${action%%:*}"; what="${what#home-}"
      [[ $n =~ ^(homeassistant|paperless|navidrome|mealie|jellyseerr|syncthing|umami|cloudflared|dns-backup)$ ]] || { echo "   herramienta desconocida: $n"; exit 1; }
      ./scripts/home.sh "$what" "$n" --yes; exit $? ;;
    password-reset:*)                  # panel → Contraseñas
      IFS=: read -r _ svc usr <<<"$action"
      [[ $svc =~ ^[a-z-]{2,30}$ && ( -z $usr || $usr =~ ^[A-Za-z0-9@._-]{1,64}$ ) ]] || { echo "   petición inválida"; exit 1; }
      HL_QUIET=1 ./scripts/passwords.sh reset "$svc" ${usr:+"$usr"}; exit $? ;;
    bots-status)                       # panel → Bots (estado de sus servicios)
      ./scripts/bots.sh status-json; exit $? ;;
    bot-start:*|bot-stop:*|bot-restart:*|bot-logs:*)
      n="${action#*:}"; verb="${action%%:*}"; verb="${verb#bot-}"
      [[ $n =~ ^[a-z0-9][a-z0-9_-]{0,30}$ ]] || { echo "   bot inválido: $n"; exit 1; }
      if [[ $verb == logs ]]; then ./scripts/bots.sh logs-file "$n"; exit $?; fi
      ./scripts/bots.sh "$verb" "$n"; rc=$?; ./scripts/bots.sh status-json >/dev/null; exit $rc ;;
    actualizar)
      echo "   git pull (como $owner)"
      sudo -u "$owner" git pull --ff-only || exit 1
      git log -1 --format='   versión: %h %s' ;;
  esac
  profiles="$(grep -E '^COMPOSE_PROFILES=' .env | tail -1 | cut -d= -f2- | tr -d '"'"'"' ')"
  echo "   perfiles activos: ${profiles:-ninguno}"
  # Apaga los servicios de los perfiles que desmarcaste
  base="$("${C[@]}" config --services 2>/dev/null | sort)"
  for p in dns servicios ids; do
    if [[ ",$profiles," != *",$p,"* ]]; then
      extra="$(comm -13 <(echo "$base") <("${C[@]}" --profile "$p" config --services 2>/dev/null | sort))"
      for s in $extra; do
        if docker ps -a --format '{{.Names}}' | grep -q "^homelab-pi-$s-"; then
          echo "   apagando $s (perfil $p desactivado)"
          "${C[@]}" --profile "$p" rm -sf "$s"
        fi
      done
    fi
  done
  args=(up -d --build --remove-orphans)
  if [[ "$services" == "all" ]]; then
    "${C[@]}" "${args[@]}"; rc=$?
  else
    IFS=, read -ra list <<< "$services"
    # solo los que existen con los perfiles actuales (vaultwarden puede estar apagado)
    mapfile -t ok < <(printf '%s\n' "${list[@]}" | grep -Fxf <("${C[@]}" config --services))
    rc=0
    if ((${#ok[@]})); then "${C[@]}" "${args[@]}" "${ok[@]}"; rc=$?; fi
  fi
  if [[ -n "$force" && $rc -eq 0 ]]; then
    IFS=, read -ra fl <<< "$force"
    mapfile -t okf < <(printf '%s\n' "${fl[@]}" | grep -Fxf <("${C[@]}" config --services))
    if ((${#okf[@]})); then "${C[@]}" up -d --force-recreate "${okf[@]}"; rc=$?; fi
  fi
  echo "== terminó con código $rc en $(( $(date +%s) - start )) s"
  exit $rc
) > "$LOG" 2>&1
rc=$?
python3 - "$rc" "$LOG" "$OUT" "$action" <<'PY'
import json, re, sys, time
rc, log, out, action = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", open(log, encoding="utf-8", errors="replace").read())
lines = text.splitlines()
keep = 600 if action.startswith("console:") else 80
json.dump({"ts": time.time(), "ok": rc == 0, "code": rc, "action": action, "log": lines[-keep:]}, open(out, "w"))
PY
rm -f "$REQ"
exit $rc
