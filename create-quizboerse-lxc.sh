#!/usr/bin/env bash
#
# Quiz-Börse: LXC auf einem Proxmox-VE-Host anlegen und das Quiz darin installieren
#
# Auf dem Proxmox-Host als root ausführen, install-quizboerse.sh muss im selben Ordner liegen:
#
#   bash create-quizboerse-lxc.sh                                  (fragt Domain, ID, Interface und IP ab)
#   bash create-quizboerse-lxc.sh --domain quiz.example.de
#   bash create-quizboerse-lxc.sh --domain quiz.example.de --ip 192.168.1.50/24 --gw 192.168.1.1
#   bash create-quizboerse-lxc.sh --domain quiz.example.de --restore quizboerse-backup-....tar.gz   (Umzug)
#
# Was passiert:
#   1. Neueste Debian-13-Vorlage holen (sonst Debian 12)
#   2. Unprivilegierten Container anlegen (1 Kern, 512 MB RAM, 4 GB Disk, startet mit dem Host)
#   3. Container starten, auf Netzwerk warten, System aktualisieren
#   4. install-quizboerse.sh hineinkopieren und ausführen (optional mit Sicherung)
#
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
INSTALLER="$HERE/install-quizboerse.sh"

CTID=""
HOSTNAME_CT="quizboerse"
DOMAIN=""
STORAGE=""
TPL_STORAGE=""
BRIDGE=""
VLAN=""
IP=""
GW=""
DNS=""
CORES=1
MEMORY=512
SWAP=512
DISK=4
RESTORE=""
SSH_KEY=""
YES=0

info() { printf '\n==> %s\n' "$*"; }
warn() { printf 'Hinweis: %s\n' "$*" >&2; }
die()  { printf 'Fehler: %s\n' "$*" >&2; exit 1; }
usage() {
  cat <<'EOF'
Aufruf: bash create-quizboerse-lxc.sh [Optionen]
Ohne Optionen fragt das Skript Domain, Container-ID, Netzwerk-Interface und IP-Adresse ab.

  --domain NAME        öffentliche Domain, die dein Proxy per HTTPS ausliefert
  --ctid N             Container-ID (Standard: nächste freie)
  --hostname NAME      Hostname des Containers (Standard: quizboerse)
  --storage NAME       Speicher für die Container-Disk (Standard: erster passender, z. B. local-lvm)
  --template-storage N Speicher für die Vorlage (Standard: erster mit Vorlagen, z. B. local)
  --bridge NAME        Netzwerk-Interface bzw. Brücke, z. B. vmbr0
  --vlan N             VLAN-Tag (optional)
  --ip dhcp|CIDR       IPv4, z. B. 192.168.1.50/24 oder dhcp
  --gw ADRESSE         Gateway, nötig bei fester IP
  --dns ADRESSE        DNS-Server (Standard: wie der Host)
  --cores N            CPU-Kerne (Standard: 1)
  --memory MB          Arbeitsspeicher (Standard: 512)
  --disk GB            Disk-Größe (Standard: 4)
  --ssh-key DATEI      öffentlichen SSH-Schlüssel für root im Container hinterlegen
  --restore DATEI      Sicherung (von install-quizboerse.sh --backup) einspielen
  -y, --yes            nicht nachfragen
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --domain) DOMAIN="${2:-}"; shift 2 ;;
    --ctid) CTID="${2:-}"; shift 2 ;;
    --hostname) HOSTNAME_CT="${2:-}"; shift 2 ;;
    --storage) STORAGE="${2:-}"; shift 2 ;;
    --template-storage) TPL_STORAGE="${2:-}"; shift 2 ;;
    --bridge) BRIDGE="${2:-}"; shift 2 ;;
    --vlan) VLAN="${2:-}"; shift 2 ;;
    --ip) IP="${2:-}"; shift 2 ;;
    --gw) GW="${2:-}"; shift 2 ;;
    --dns) DNS="${2:-}"; shift 2 ;;
    --cores) CORES="${2:-}"; shift 2 ;;
    --memory) MEMORY="${2:-}"; shift 2 ;;
    --disk) DISK="${2:-}"; shift 2 ;;
    --ssh-key) SSH_KEY="${2:-}"; shift 2 ;;
    --restore) RESTORE="${2:-}"; shift 2 ;;
    -y|--yes) YES=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unbekannte Option '$1'. Hilfe: bash create-quizboerse-lxc.sh --help" ;;
  esac
done

# ------------------------------------------------------------------ Prüfungen
[ "$(id -u)" -eq 0 ] || die "Bitte als root auf dem Proxmox-Host ausführen."
command -v pct >/dev/null 2>&1 && command -v pveam >/dev/null 2>&1 || die "pct/pveam fehlen. Das Skript läuft nur auf einem Proxmox-VE-Host."
[ -f "$INSTALLER" ] || die "install-quizboerse.sh nicht gefunden. Es muss neben diesem Skript liegen ($HERE)."
bash -n "$INSTALLER" || die "install-quizboerse.sh ist beschädigt."

# ------------------------------------------------------------------ Abfragen
INTERACTIVE=0
[ -t 0 ] && [ "$YES" != 1 ] && INTERACTIVE=1
ask() {  # ask "Frage" "Vorschlag" -> Antwort auf stdout
  local a
  if [ -n "$2" ]; then read -r -p "$1 [$2]: " a; else read -r -p "$1: " a; fi
  printf '%s' "${a:-$2}"
}
NEXTID="$(pvesh get /cluster/nextid 2>/dev/null || echo 100)"
BRIDGES="$(for d in /sys/class/net/*/bridge; do if [ -d "$d" ]; then basename "$(dirname "$d")"; fi; done | sort -V | tr '\n' ' ' || true)"
BRIDGES="${BRIDGES% }"
HOST_GW="$(ip -4 route show default 2>/dev/null | awk '{print $3; exit}' || true)"

if [ "$INTERACTIVE" = 1 ]; then
  echo
  echo "Quiz-Börse: neuen LXC anlegen. Enter übernimmt den Vorschlag in [Klammern]."
  echo
  [ -n "$DOMAIN" ] || DOMAIN="$(ask "Domain, unter der dein Proxy das Quiz per HTTPS ausliefert (z. B. quiz.example.de)" "")"
  if [ -z "$CTID" ]; then
    echo "Nächste freie Container-ID: $NEXTID"
    CTID="$(ask "Container-ID" "$NEXTID")"
  fi
  if [ -z "$BRIDGE" ]; then
    echo "Verfügbare Netzwerk-Interfaces (Brücken): ${BRIDGES:-keine gefunden}"
    DEF_BR="$(printf '%s' "$BRIDGES" | awk '{print $1}')"
    BRIDGE="$(ask "Netzwerk-Interface" "${DEF_BR:-vmbr0}")"
    [ -n "$VLAN" ] || VLAN="$(ask "VLAN-Tag (leer = keins)" "")"
  fi
  if [ -z "$IP" ]; then
    IP="$(ask "IPv4-Adresse mit Präfix, z. B. 192.168.1.50/24, oder dhcp" "dhcp")"
    if [ "$IP" != "dhcp" ] && [ -z "$GW" ]; then
      NETBASE="${IP%/*}"; NETBASE="${NETBASE%.*}"
      case "$HOST_GW" in "$NETBASE".*) DEF_GW="$HOST_GW" ;; *) DEF_GW="$NETBASE.1" ;; esac
      GW="$(ask "Gateway" "$DEF_GW")"
    fi
  fi
fi
[ -n "$BRIDGE" ] || BRIDGE="vmbr0"
[ -n "$IP" ] || IP="dhcp"
[ -n "$DOMAIN" ] || { usage; die "Bitte eine Domain angeben, z. B. --domain quiz.example.de"; }
DOMAIN="${DOMAIN#https://}"; DOMAIN="${DOMAIN#http://}"; DOMAIN="${DOMAIN%%/*}"
printf '%s' "$DOMAIN" | grep -Eq '^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$' || die "Ungültige Domain '$DOMAIN'."
printf '%s' "$HOSTNAME_CT" | grep -Eq '^[A-Za-z0-9-]{1,63}$' || die "Ungültiger Hostname '$HOSTNAME_CT'."
for v in CORES MEMORY SWAP DISK; do
  case "${!v}" in ''|*[!0-9]*) die "--${v,,} muss eine Zahl sein." ;; esac
done
[ -z "$VLAN" ] || case "$VLAN" in *[!0-9]*) die "--vlan muss eine Zahl sein." ;; esac
if [ "$IP" != "dhcp" ]; then
  printf '%s' "$IP" | grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$' || die "--ip muss dhcp oder z. B. 192.168.1.50/24 sein."
  [ -n "$GW" ] || die "Bei fester IP bitte --gw angeben."
fi
[ -z "$RESTORE" ] || [ -f "$RESTORE" ] || die "Sicherungsdatei '$RESTORE' nicht gefunden."
[ -z "$SSH_KEY" ] || [ -f "$SSH_KEY" ] || die "SSH-Schlüssel '$SSH_KEY' nicht gefunden."

[ -n "$CTID" ] || CTID="$NEXTID"
case "$CTID" in ''|*[!0-9]*) die "Die Container-ID muss eine Zahl sein." ;; esac
[ "$CTID" -ge 100 ] || die "Container-IDs beginnen bei 100."
if pct status "$CTID" >/dev/null 2>&1 || qm status "$CTID" >/dev/null 2>&1; then
  die "Die ID $CTID ist schon vergeben. Nächste freie: $NEXTID"
fi

# Speicher automatisch wählen
if [ -z "$STORAGE" ]; then
  STORAGE="$(pvesm status -content rootdir 2>/dev/null | awk 'NR>1 && $3=="active" {print $1; exit}')"
  [ -n "$STORAGE" ] || die "Kein Speicher für Container gefunden. Bitte --storage angeben."
fi
if [ -z "$TPL_STORAGE" ]; then
  TPL_STORAGE="$(pvesm status -content vztmpl 2>/dev/null | awk 'NR>1 && $3=="active" {print $1; exit}')"
  [ -n "$TPL_STORAGE" ] || die "Kein Speicher für Vorlagen gefunden. Bitte --template-storage angeben."
fi
ip link show "$BRIDGE" >/dev/null 2>&1 || die "Das Interface '$BRIDGE' gibt es nicht. Verfügbar: ${BRIDGES:-keine Brücken gefunden}"

# ------------------------------------------------------------------ Vorlage
info "Suche die Debian-Vorlage"
pveam update >/dev/null 2>&1 || warn "Vorlagenliste konnte nicht aktualisiert werden, nutze die vorhandene."
TEMPLATE="$(pveam available --section system 2>/dev/null | awk '{print $2}' | grep -E '^debian-13-standard_.*_amd64\.tar\.(zst|xz|gz)$' | sort -V | tail -1 || true)"
[ -n "$TEMPLATE" ] || TEMPLATE="$(pveam available --section system 2>/dev/null | awk '{print $2}' | grep -E '^debian-12-standard_.*_amd64\.tar\.(zst|xz|gz)$' | sort -V | tail -1 || true)"
[ -n "$TEMPLATE" ] || die "Keine Debian-Vorlage gefunden (pveam available)."

NET="name=eth0,bridge=$BRIDGE,firewall=1"
[ -n "$VLAN" ] && NET="$NET,tag=$VLAN"
if [ "$IP" = "dhcp" ]; then NET="$NET,ip=dhcp,ip6=auto"; else NET="$NET,ip=$IP,gw=$GW,ip6=auto"; fi

cat <<EOF

Es wird angelegt:
  Container-ID   $CTID
  Hostname       $HOSTNAME_CT
  Domain         https://$DOMAIN/
  Vorlage        $TEMPLATE
  Speicher       $STORAGE (${DISK} GB), Vorlage in $TPL_STORAGE
  Ressourcen     $CORES Kern(e), $MEMORY MB RAM, $SWAP MB Swap
  Netzwerk       $BRIDGE${VLAN:+, VLAN $VLAN}, IPv4 $IP${GW:+, Gateway $GW}
  Sicherung      ${RESTORE:-keine (frische Installation)}
EOF
if [ "$YES" != 1 ]; then
  read -r -p "Fortfahren? [j/N] " ans
  case "$ans" in j|J|ja|Ja|y|Y) ;; *) die "Abgebrochen." ;; esac
fi

if ! pveam list "$TPL_STORAGE" 2>/dev/null | grep -q "$TEMPLATE"; then
  info "Lade $TEMPLATE herunter"
  pveam download "$TPL_STORAGE" "$TEMPLATE" >/dev/null
fi

# ------------------------------------------------------------------ Container
info "Lege Container $CTID an"
ROOTPW="$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24 || true)"
CREATE_ARGS=(
  "$CTID" "$TPL_STORAGE:vztmpl/$TEMPLATE"
  --hostname "$HOSTNAME_CT"
  --cores "$CORES" --memory "$MEMORY" --swap "$SWAP"
  --rootfs "$STORAGE:$DISK"
  --net0 "$NET"
  --unprivileged 1 --features nesting=1
  --onboot 1 --start 0
  --ostype debian
  --timezone host
  --description "Quiz-Börse · https://$DOMAIN/"
  --password "$ROOTPW"
)
[ -n "$DNS" ] && CREATE_ARGS+=(--nameserver "$DNS")
[ -n "$SSH_KEY" ] && CREATE_ARGS+=(--ssh-public-keys "$SSH_KEY")
pct create "${CREATE_ARGS[@]}" >/dev/null
CLEANUP=1
cleanup() {
  if [ "${CLEANUP:-0}" = 1 ]; then
    warn "Es ist ein Fehler aufgetreten. Der Container $CTID bleibt zur Fehlersuche bestehen."
    warn "Entfernen mit: pct stop $CTID; pct destroy $CTID"
  fi
}
trap cleanup EXIT

info "Starte Container $CTID"
pct start "$CTID"

info "Warte auf Netzwerk"
NET_OK=0
for _ in $(seq 1 60); do
  if pct exec "$CTID" -- getent hosts deb.debian.org >/dev/null 2>&1; then NET_OK=1; break; fi
  sleep 2
done
[ "$NET_OK" = 1 ] || die "Der Container hat nach 2 Minuten kein Internet (DNS/Gateway prüfen)."

info "Aktualisiere das System im Container"
pct exec "$CTID" -- bash -c 'export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && apt-get -y -qq -o Dpkg::Options::=--force-confold dist-upgrade >/dev/null && apt-get install -y -qq --no-install-recommends locales >/dev/null' \
  || warn "Systemaktualisierung nicht vollständig, mache trotzdem weiter."
# Debian-Vorlagen setzen den FQDN nicht: Domain als Hostname-Alias eintragen, damit hostname -f passt.
pct exec "$CTID" -- bash -c "grep -q ' $DOMAIN' /etc/hosts || echo '127.0.1.1 $DOMAIN $HOSTNAME_CT' >> /etc/hosts"

info "Installiere das Quiz"
pct push "$CTID" "$INSTALLER" /root/install-quizboerse.sh --perms 700
ARGS=(--domain "$DOMAIN")
if [ -n "$RESTORE" ]; then
  pct push "$CTID" "$RESTORE" /root/quizboerse-restore.tar.gz --perms 600
  ARGS+=(--restore /root/quizboerse-restore.tar.gz)
fi
pct exec "$CTID" -- bash /root/install-quizboerse.sh "${ARGS[@]}"
[ -z "$RESTORE" ] || pct exec "$CTID" -- rm -f /root/quizboerse-restore.tar.gz

CLEANUP=0
CT_IP="$(pct exec "$CTID" -- hostname -I 2>/dev/null | awk '{print $1}')"
cat <<EOF

────────────────────────────────────────────────────────────
Container $CTID ($HOSTNAME_CT) läuft.
  IP-Adresse:       ${CT_IP:-unbekannt}
  Proxy-Ziel:       http://${CT_IP:-IP-DES-CONTAINERS}/   (für https://$DOMAIN/)
  root-Passwort:    $ROOTPW
                    (nur für die Proxmox-Konsole, bitte notieren oder ändern: pct exec $CTID -- passwd)
  Konsole:          pct enter $CTID
  Sicherung:        pct exec $CTID -- bash /root/install-quizboerse.sh --backup
────────────────────────────────────────────────────────────
EOF
if [ "$IP" = "dhcp" ]; then
  echo "Tipp: Die IP kommt per DHCP. Reserviere sie im Router, damit das Proxy-Ziel gleich bleibt."
fi
