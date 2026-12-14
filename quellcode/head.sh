#!/usr/bin/env bash
#
# Quiz-Börse mit Nutzerverwaltung: Installation in einem Debian- oder Ubuntu-LXC
#
#   bash install-sanquiz.sh                                  -> Port 80, Domain = hostname -f
#   bash install-sanquiz.sh --domain quiz.example.de         -> andere Domain (für Passkeys); die bisherige Domain
#                                                               kann für alte Passkeys als Anmeldeseite erhalten bleiben
#   bash install-sanquiz.sh --legacy alt.example.de=san      -> alte Domain ausdrücklich an ein Quiz binden
#   bash install-sanquiz.sh --port 8080                      -> anderer Port
#   bash install-sanquiz.sh --new-setup-code                 -> neuen Einrichtungscode erzeugen
#   bash install-sanquiz.sh --uninstall [--purge]            -> entfernen (--purge löscht auch alle Konten)
#   bash install-sanquiz.sh --backup [DATEI]                 -> Sicherung aller Konten und Lernstände
#   bash install-sanquiz.sh --restore DATEI                  -> installieren und Sicherung einspielen (Umzug)
#
# Was passiert:
#   - nginx + Python-Pakete aus Debian (flask, waitress, argon2, pyotp, segno, cbor2, cryptography)
#   - App nach /opt/sanquiz, Daten (SQLite) nach /var/lib/sanquiz, Konfiguration nach /etc/sanquiz
#   - systemd-Dienst "sanquiz" (eigener Systembenutzer, abgeschottet), nginx davor auf Port 80
#   - Beim ersten Mal wird ein Einrichtungscode ausgegeben. Damit legst du auf der Website
#     dein Verwaltungskonto an, danach ist die Website aktiv.
#   - Ein erneuter Aufruf aktualisiert die Anwendung, Konten und Lernstände bleiben erhalten.
#
# HTTPS macht ein externer Reverse Proxy: https://DOMAIN -> http://IP-DIESES-CONTAINERS:PORT
# Passkeys funktionieren nur über diese HTTPS-Adresse.
#
set -euo pipefail

PORT="${PORT:-80}"
DOMAIN="${DOMAIN:-}"
ACTION="install"
PURGE=0
NEW_CODE=0
LEGACY=""
RESTORE=""
BACKUP_OUT=""
APP_DIR="/opt/sanquiz"
DATA_DIR="/var/lib/sanquiz"
CONF_DIR="/etc/sanquiz"
CONF="$CONF_DIR/sanquiz.conf"
SITE="sanquiz"
STATE="/etc/nginx/.sanquiz-state"
APP_PORT=8090
SHA256="@@SHA256@@"

info() { printf '\n==> %s\n' "$*"; }
warn() { printf 'Hinweis: %s\n' "$*" >&2; }
die()  { printf 'Fehler: %s\n' "$*" >&2; exit 1; }
usage() {
  printf '%s\n' \
    "Aufruf: bash install-sanquiz.sh [Optionen]" \
    "  --domain NAME        Domain, unter der die Seite per HTTPS erreichbar ist (Standard: hostname -f)" \
    "  --port N             Port für nginx in diesem Container (Standard 80)" \
    "  --legacy HOST=KÜRZEL alte Domain, die zum Quiz KÜRZEL weiterleitet (dort gehen alte Passkeys weiter)" \
    "  --new-setup-code     neuen Einrichtungscode erzeugen (solange die Website noch nicht aktiv ist)" \
    "  --uninstall          Quiz entfernen, Konten und Lernstände bleiben erhalten" \
    "  --uninstall --purge  Quiz samt allen Konten und Daten entfernen" \
    "  --backup [DATEI]     Sicherung von Konten, Lernständen und Einstellungen als .tar.gz" \
    "  --restore DATEI      installieren bzw. aktualisieren und eine Sicherung einspielen"
}

while [ $# -gt 0 ]; do
  case "$1" in
    -p|--port)   [ $# -ge 2 ] || die "--port braucht eine Zahl."; PORT="$2"; shift 2 ;;
    --port=*)    PORT="${1#*=}"; shift ;;
    -d|--domain) [ $# -ge 2 ] || die "--domain braucht einen Namen."; DOMAIN="$2"; shift 2 ;;
    --domain=*)  DOMAIN="${1#*=}"; shift ;;
    --legacy)    [ $# -ge 2 ] || die "--legacy braucht HOST=KÜRZEL."; LEGACY="${LEGACY:+$LEGACY,}$2"; shift 2 ;;
    --legacy=*)  LEGACY="${LEGACY:+$LEGACY,}${1#*=}"; shift ;;
    --new-setup-code) NEW_CODE=1; shift ;;
    -u|--uninstall) ACTION="uninstall"; shift ;;
    --purge)     PURGE=1; shift ;;
    --backup)    ACTION="backup"
                 if [ $# -ge 2 ] && [ "${2#-}" = "$2" ]; then BACKUP_OUT="$2"; shift; fi; shift ;;
    --restore)   [ $# -ge 2 ] || die "--restore braucht eine Sicherungsdatei."; RESTORE="$2"; shift 2 ;;
    -h|--help)   usage; exit 0 ;;
    *) die "Unbekannte Option '$1'. Hilfe: bash install-sanquiz.sh --help" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "Bitte als root ausführen."
command -v apt-get >/dev/null 2>&1 || die "Das Skript ist für Debian/Ubuntu gedacht (apt-get fehlt)."
[ -d /run/systemd/system ] || die "systemd wird benötigt, läuft hier aber nicht."

reload_nginx() {
  systemctl enable nginx >/dev/null 2>&1 || true
  if systemctl is-active --quiet nginx; then systemctl reload nginx || systemctl restart nginx
  else systemctl restart nginx; fi
}

# ---------------------------------------------------------------- Sicherung
if [ "$ACTION" = "backup" ]; then
  [ -f "$DATA_DIR/sanquiz.db" ] || die "Keine Datenbank in $DATA_DIR gefunden. Ist das Quiz hier installiert?"
  [ -n "$BACKUP_OUT" ] || BACKUP_OUT="/root/sanquiz-backup-$(date +%Y%m%d-%H%M).tar.gz"
  TMPB="$(mktemp -d)"
  trap 'rm -rf "$TMPB"' EXIT
  # Konsistente Kopie auch im laufenden Betrieb (SQLite-Backup-API).
  python3 -I -c 'import sqlite3,sys
src=sqlite3.connect(sys.argv[1]); dst=sqlite3.connect(sys.argv[2]); src.backup(dst); dst.close(); src.close()' \
    "$DATA_DIR/sanquiz.db" "$TMPB/sanquiz.db"
  [ -f "$DATA_DIR/secret-key" ] && cp "$DATA_DIR/secret-key" "$TMPB/secret-key"
  [ -f "$CONF" ] && cp "$CONF" "$TMPB/sanquiz.conf"
  printf 'sanquiz-backup 1\n%s\n' "$(date -Is)" > "$TMPB/VERSION"
  ( umask 077; tar -czf "$BACKUP_OUT" -C "$TMPB" . )
  chmod 600 "$BACKUP_OUT"
  N="$(python3 -I -c 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute("SELECT COUNT(*) FROM users").fetchone()[0])' "$TMPB/sanquiz.db")"
  printf '\nSicherung erstellt: %s (%s Konten)\n' "$BACKUP_OUT" "$N"
  printf 'Die Datei enthält Passwort-Hashes und App-Schlüssel: sicher aufbewahren und nicht weitergeben.\n'
  exit 0
fi

# ---------------------------------------------------------------- Deinstallation
if [ "$ACTION" = "uninstall" ]; then
  info "Entferne das Quiz"
  systemctl disable --now sanquiz >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/sanquiz.service
  systemctl daemon-reload
  rm -f "/etc/nginx/sites-enabled/$SITE" "/etc/nginx/sites-available/$SITE"
  if [ -f "$STATE" ] && grep -qx 'default_disabled=1' "$STATE" && [ -e /etc/nginx/sites-available/default ]; then
    ln -sfn /etc/nginx/sites-available/default /etc/nginx/sites-enabled/default
    echo "nginx-Standardseite wieder aktiviert."
  fi
  rm -f "$STATE"
  rm -rf "$APP_DIR" "$APP_DIR.new" "$APP_DIR.old" /var/www/sanquiz
  if [ "$PURGE" = 1 ]; then
    rm -rf "$DATA_DIR" "$CONF_DIR"
    userdel sanquiz >/dev/null 2>&1 || true
    echo "Alle Konten, Lernstände und die Konfiguration wurden gelöscht."
  else
    echo "Konten und Lernstände bleiben in $DATA_DIR erhalten (endgültig löschen: --uninstall --purge)."
  fi
  if command -v nginx >/dev/null 2>&1 && nginx -t -q 2>/dev/null; then reload_nginx || true; fi
  printf '\nFertig. nginx und die Python-Pakete bleiben installiert.\n'
  exit 0
fi

# ------------------------------------------------------------------- Installation
RESTORE_DIR=""
if [ -n "$RESTORE" ]; then
  [ -f "$RESTORE" ] || die "Sicherungsdatei '$RESTORE' nicht gefunden."
  RESTORE_DIR="$(mktemp -d)"
  # shellcheck disable=SC2046  # Liste optionaler Dateinamen, Aufteilen ist gewollt
  tar -xzf "$RESTORE" -C "$RESTORE_DIR" --no-same-owner --no-same-permissions ./sanquiz.db ./VERSION \
      $(tar -tzf "$RESTORE" | grep -Ex '\./(secret-key|sanquiz\.conf)' || true) 2>/dev/null \
    || die "'$RESTORE' ist keine Sicherung der Quiz-Börse."
  grep -q '^sanquiz-backup 1$' "$RESTORE_DIR/VERSION" || die "'$RESTORE' ist keine Sicherung der Quiz-Börse."
  python3 -I -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"; c.execute("SELECT COUNT(*) FROM users")' \
    "$RESTORE_DIR/sanquiz.db" 2>/dev/null || die "Die Datenbank in der Sicherung ist beschädigt."
  # Ohne --domain die Domain aus der Sicherung übernehmen (Passkeys hängen an der Domain).
  if [ -z "$DOMAIN" ] && [ -f "$RESTORE_DIR/sanquiz.conf" ] && [ ! -f "$CONF" ]; then
    DOMAIN="$(sed -n 's#^BASE_URL=https\{0,1\}://\([^/:]*\).*#\1#p' "$RESTORE_DIR/sanquiz.conf" | head -1)"
  fi
fi
case "$PORT" in ''|*[!0-9]*) die "PORT muss eine Zahl sein, angegeben: '$PORT'." ;; esac
{ [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ]; } || die "PORT muss zwischen 1 und 65535 liegen."

# Domain: Option > bestehende Konfiguration > hostname -f
if [ -z "$DOMAIN" ] && [ -f "$CONF" ]; then
  DOMAIN="$(sed -n 's#^BASE_URL=https\{0,1\}://\([^/:]*\).*#\1#p' "$CONF" | head -1)"
fi
[ -n "$DOMAIN" ] || DOMAIN="$(hostname -f 2>/dev/null || hostname)"
DOMAIN="${DOMAIN#https://}"; DOMAIN="${DOMAIN#http://}"; DOMAIN="${DOMAIN%%/*}"
case "$DOMAIN" in
  *.*) ;;
  *) die "Die Domain '$DOMAIN' ist kein vollständiger Name. Bitte angeben: --domain quiz.example.de" ;;
esac
printf '%s' "$DOMAIN" | grep -Eq '^[A-Za-z0-9.-]+$' || die "Ungültige Domain '$DOMAIN'."

if command -v ss >/dev/null 2>&1; then
  OWNER="$(ss -Hltnp "sport = :$PORT" 2>/dev/null | grep -o 'users:(("[^"]*"' | head -1 | cut -d'"' -f2 || true)"
  if [ -n "$OWNER" ] && [ "$OWNER" != "nginx" ]; then
    die "Port $PORT ist schon von '$OWNER' belegt. Anderen Port wählen: --port 8080"
  fi
  OWNER="$(ss -Hltnp "sport = :$APP_PORT" 2>/dev/null | grep -o 'users:(("[^"]*"' | head -1 | cut -d'"' -f2 || true)"
  if [ -n "$OWNER" ] && [ "$OWNER" != "python3" ]; then
    die "Der interne Port $APP_PORT ist schon von '$OWNER' belegt."
  fi
fi

info "Installiere Pakete (nginx, Python)"
PKGS="nginx python3 python3-flask python3-waitress python3-argon2 python3-pyotp python3-segno python3-cbor2 python3-cryptography python3-pil ffmpeg"
MISSING=""
for p in $PKGS; do dpkg -s "$p" >/dev/null 2>&1 || MISSING="$MISSING $p"; done
if [ -n "$MISSING" ]; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  # shellcheck disable=SC2086
  apt-get install -y -qq --no-install-recommends $MISSING >/dev/null
fi
[ -d /etc/nginx/sites-available ] || die "nginx ist nicht im Debian-Layout installiert (sites-available fehlt)."

info "Entpacke die Anwendung"
id sanquiz >/dev/null 2>&1 || useradd --system --home-dir "$DATA_DIR" --no-create-home --shell /usr/sbin/nologin sanquiz
install -d -m 755 /opt
rm -rf "$APP_DIR.new" "$APP_DIR.old"
STAGE="$(mktemp -d /opt/.sanquiz.XXXXXX)"
ARCHIVE="$STAGE.tgz"
trap 'rm -rf "$STAGE" "$ARCHIVE"' EXIT
base64 -d > "$ARCHIVE" 2>/dev/null <<'__SANQUIZ_PAYLOAD__' || die "Die eingebettete Anwendung lässt sich nicht lesen. Wurde das Skript vollständig kopiert?"
@@PAYLOAD@@
__SANQUIZ_PAYLOAD__
echo "$SHA256  $ARCHIVE" | sha256sum -c - >/dev/null 2>&1 || die "Die Prüfsumme stimmt nicht. Wurde das Skript vollständig kopiert?"
tar -xzf "$ARCHIVE" -C "$STAGE" --no-same-owner --no-same-permissions
[ -s "$STAGE/sanquiz/app.py" ] || die "app.py fehlt im Paket."
find "$STAGE" -type d -exec chmod 755 {} + ; find "$STAGE" -type f -exec chmod 644 {} +
chmod 755 "$STAGE"

install -d -m 750 -o root -g sanquiz "$CONF_DIR"
install -d -m 700 -o sanquiz -g sanquiz "$DATA_DIR"
# Alte Domains (Quiz-Börse): bisherige Einträge behalten, beim Domainwechsel die alte Domain dazunehmen.
OLD_LEGACY=""; PREV_DOMAIN=""
if [ -f "$CONF" ]; then
  OLD_LEGACY="$(sed -n 's/^LEGACY_HOSTS=//p' "$CONF" | head -1)"
  PREV_DOMAIN="$(sed -n 's#^BASE_URL=https\{0,1\}://\([^/:]*\).*#\1#p' "$CONF" | head -1)"
fi
NEW_LEGACY="$OLD_LEGACY"
if [ -n "$PREV_DOMAIN" ] && [ "$PREV_DOMAIN" != "$DOMAIN" ]; then
  NEW_LEGACY="${NEW_LEGACY:+$NEW_LEGACY,}$PREV_DOMAIN=san"
fi
[ -n "$LEGACY" ] && NEW_LEGACY="${NEW_LEGACY:+$NEW_LEGACY,}$LEGACY"
# doppelte Hosts entfernen (der letzte Eintrag gewinnt), die neue Domain selbst ist nie „alt“
NEW_LEGACY="$(printf '%s' "$NEW_LEGACY" | tr ',' '\n' | awk -F= -v d="$DOMAIN" 'NF==2 && $1!="" && $2!="" && tolower($1)!=tolower(d) {m[tolower($1)]=tolower($2); if(!(tolower($1) in o)){o[tolower($1)]=++n; k[n]=tolower($1)}} END{for(i=1;i<=n;i++) printf "%s%s=%s", (i>1?",":""), k[i], m[k[i]]}')"
for pair in $(printf '%s' "$NEW_LEGACY" | tr ',' ' '); do
  case "$pair" in *.*=[a-z]*) ;; *) die "--legacy: '$pair' ist nicht HOST=KÜRZEL (z. B. alt.example.de=san)." ;; esac
done
if [ ! -f "$CONF" ] || ! grep -qx "BASE_URL=https://$DOMAIN" "$CONF" || [ "$NEW_LEGACY" != "$OLD_LEGACY" ]; then
  [ -n "$PREV_DOMAIN" ] && [ "$PREV_DOMAIN" != "$DOMAIN" ] && \
    warn "Neue Domain $DOMAIN. Unter $PREV_DOMAIN kann man sich weiter anmelden (auch mit alten Passkeys) und wird weitergeleitet."
  cat > "$CONF" <<EOF
# Quiz-Börse, erzeugt von install-sanquiz.sh
# Öffentliche HTTPS-Adresse (über den externen Proxy). Passkeys sind an diese Domain gebunden.
BASE_URL=https://$DOMAIN
DATA_DIR=$DATA_DIR
LISTEN_HOST=127.0.0.1
LISTEN_PORT=$APP_PORT
# Alte Domains: HOST=QUIZ-KÜRZEL, durch Komma getrennt. Dort bleibt die Anmeldung (alte Passkeys), danach Weiterleitung.
LEGACY_HOSTS=$NEW_LEGACY
EOF
  chown root:sanquiz "$CONF"; chmod 640 "$CONF"
fi

if [ -n "$RESTORE_DIR" ]; then
  info "Spiele die Sicherung ein"
  OLD_DOMAIN=""
  [ -f "$RESTORE_DIR/sanquiz.conf" ] && OLD_DOMAIN="$(sed -n 's#^BASE_URL=https\{0,1\}://\([^/:]*\).*#\1#p' "$RESTORE_DIR/sanquiz.conf" | head -1)"
  systemctl stop sanquiz >/dev/null 2>&1 || true
  if [ -f "$DATA_DIR/sanquiz.db" ]; then
    mv "$DATA_DIR/sanquiz.db" "$DATA_DIR/sanquiz.db.vor-restore-$(date +%Y%m%d-%H%M%S)"
  fi
  rm -f "$DATA_DIR/sanquiz.db-wal" "$DATA_DIR/sanquiz.db-shm"
  install -m 600 -o sanquiz -g sanquiz "$RESTORE_DIR/sanquiz.db" "$DATA_DIR/sanquiz.db"
  [ -f "$RESTORE_DIR/secret-key" ] && install -m 600 -o sanquiz -g sanquiz "$RESTORE_DIR/secret-key" "$DATA_DIR/secret-key"
  # Alte Anmeldungen gelten auf dem neuen Server nicht weiter.
  python3 -I -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute("DELETE FROM sessions"); c.execute("DELETE FROM challenges"); c.commit()' "$DATA_DIR/sanquiz.db"
  chown sanquiz:sanquiz "$DATA_DIR/sanquiz.db"
  rm -rf "$RESTORE_DIR"
  if [ -n "$OLD_DOMAIN" ] && [ "$OLD_DOMAIN" != "$DOMAIN" ]; then
    warn "Die Sicherung stammt von $OLD_DOMAIN, die neue Domain ist $DOMAIN. Passkeys funktionieren"
    warn "nur unter der alten Domain. Passwort und Authenticator-App gehen weiter, Passkeys bitte neu anlegen."
  fi
fi

# Ist die Website schon aktiv (Verwaltungskonto fertig eingerichtet)?
ACTIVE=0
if [ -f "$DATA_DIR/sanquiz.db" ]; then
  ACTIVE="$(python3 -I -c 'import sqlite3,sys
try:
    r=sqlite3.connect(sys.argv[1]).execute("SELECT value FROM settings WHERE key=?",("active",)).fetchone()
    print(1 if r and r[0]=="1" else 0)
except Exception:
    print(0)' "$DATA_DIR/sanquiz.db")"
fi
SETUP_CODE=""
if [ "$ACTIVE" != 1 ]; then
  if [ "$NEW_CODE" = 1 ] || [ ! -s "$DATA_DIR/setup-token" ]; then
    SETUP_CODE="$(python3 -I -c 'import secrets; a="ABCDEFGHJKLMNPQRSTUVWXYZ23456789"; print("-".join("".join(secrets.choice(a) for _ in range(4)) for _ in range(4)))')"
    ( umask 077; printf '%s\n' "$SETUP_CODE" > "$DATA_DIR/setup-token" )
    chown sanquiz:sanquiz "$DATA_DIR/setup-token"
  else
    SETUP_CODE="$(cat "$DATA_DIR/setup-token")"
  fi
else
  rm -f "$DATA_DIR/setup-token"
  if [ "$NEW_CODE" = 1 ]; then warn "Die Website ist schon aktiv, ein Einrichtungscode wird nicht mehr gebraucht."; fi
fi

info "Schreibe die Anwendung nach $APP_DIR"
if [ -d "$APP_DIR" ]; then
  mv "$STAGE" "$APP_DIR.new"; mv "$APP_DIR" "$APP_DIR.old"; mv "$APP_DIR.new" "$APP_DIR"; rm -rf "$APP_DIR.old"
else
  mv "$STAGE" "$APP_DIR"
fi
rm -rf /var/www/sanquiz   # alte, statische Version ohne Konten

info "Richte den Dienst sanquiz ein"
cat > /etc/systemd/system/sanquiz.service <<EOF
[Unit]
Description=Quiz-Börse (Nutzerverwaltung, Lernstand)
After=network.target

[Service]
User=sanquiz
Group=sanquiz
Environment=SANQUIZ_CONFIG=$CONF
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 $APP_DIR/sanquiz/app.py
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=$DATA_DIR
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=yes
LockPersonality=yes
CapabilityBoundingSet=
SystemCallArchitectures=native

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable sanquiz >/dev/null 2>&1
systemctl restart sanquiz

info "Richte nginx auf Port $PORT ein"
V6=""
[ -s /proc/net/if_inet6 ] && V6="    listen [::]:$PORT default_server;"
NCONF="/etc/nginx/sites-available/$SITE"
PREV_CONF=""
[ -f "$NCONF" ] && PREV_CONF="$(cat "$NCONF")"
cat > "$NCONF" <<EOF
# Quiz-Börse, erzeugt von install-sanquiz.sh
# Vom externen Proxy kommt X-Forwarded-Proto: https, sonst gilt das eigene Schema.
map \$http_x_forwarded_proto \$sanquiz_proto {
    default \$http_x_forwarded_proto;
    ""      \$scheme;
}

server {
    listen $PORT default_server;
$V6
    server_name _;
    server_tokens off;
    charset utf-8;
    client_max_body_size 1m;

    # Kein Zugriffsprotokoll: keine IP-Adressen und keine Einladungslinks in Logdateien.
    access_log off;

    gzip on;
    gzip_comp_level 6;
    gzip_types text/plain text/css application/javascript application/json image/svg+xml;

    location /fonts/ {
        alias $APP_DIR/fonts/;
        add_header Cache-Control "public, max-age=2592000" always;
        add_header X-Content-Type-Options "nosniff" always;
    }
    location /static/ {
        alias $APP_DIR/sanquiz/static/;
        add_header Cache-Control "public, max-age=86400" always;
        add_header X-Content-Type-Options "nosniff" always;
    }
    # Profilbild: Fotos und Videos vom Handy dürfen größer sein, die App verkleinert sie
    location = /konto/profilbild {
        client_max_body_size 100m;
        client_body_timeout 120s;
        proxy_pass http://127.0.0.1:$APP_PORT;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-Proto \$sanquiz_proto;
        proxy_set_header X-Forwarded-For "";
        proxy_read_timeout 60s;
    }
    # Quiz-Börse: Bilder für die Fachliteratur und Fragen-Import (die App prüft und verkleinert)
    location ~ ^/[a-z0-9-]+/verwaltung/(literatur/bild|fragen/import)\$ {
        client_max_body_size 12m;
        proxy_pass http://127.0.0.1:$APP_PORT;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-Proto \$sanquiz_proto;
        proxy_set_header X-Forwarded-For "";
        proxy_read_timeout 60s;
    }
    location / {
        proxy_pass http://127.0.0.1:$APP_PORT;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-Proto \$sanquiz_proto;
        proxy_set_header X-Forwarded-For "";
        proxy_read_timeout 30s;
    }
}
EOF
ln -sfn "$NCONF" "/etc/nginx/sites-enabled/$SITE"
DEFAULT_WAS_ON=0
if [ -e /etc/nginx/sites-enabled/default ]; then
  DEFAULT_WAS_ON=1
  rm -f /etc/nginx/sites-enabled/default
  grep -qx 'default_disabled=1' "$STATE" 2>/dev/null || echo 'default_disabled=1' >> "$STATE"
fi
if ! nginx -t -q; then
  warn "Die neue nginx-Konfiguration ist fehlerhaft, stelle den vorherigen Stand wieder her."
  if [ -n "$PREV_CONF" ]; then printf '%s\n' "$PREV_CONF" > "$NCONF"; else rm -f "/etc/nginx/sites-enabled/$SITE" "$NCONF"; fi
  [ "$DEFAULT_WAS_ON" = 1 ] && ln -sfn /etc/nginx/sites-available/default /etc/nginx/sites-enabled/default
  die "nginx-Konfiguration fehlerhaft, siehe Meldung oben."
fi
reload_nginx || die "nginx startet nicht. Siehe: journalctl -u nginx -n 20"

info "Prüfe die Auslieferung"
fetch() {  # $1 = Pfad; liest die ganze Antwort (HTTP/1.0)
  { exec 3<>"/dev/tcp/127.0.0.1/$PORT" \
    && printf 'GET %s HTTP/1.0\r\nHost: %s\r\n\r\n' "$1" "$DOMAIN" >&3 \
    && cat <&3; exec 3<&- ; } 2>/dev/null | tr -d '\r' || true
}
OK=0
for _ in $(seq 1 15); do
  if fetch /healthz | tail -1 | grep -x ok >/dev/null; then OK=1; break; fi
  sleep 1
done
[ "$OK" = 1 ] || die "Die Anwendung antwortet nicht. Siehe: journalctl -u sanquiz -n 30"
fetch /fonts/source-sans-3.woff2 | sed -n 1p | grep ' 200 ' >/dev/null || warn "Die Schrift wird nicht ausgeliefert."

PORTSUFFIX=""; [ "$PORT" = "80" ] || PORTSUFFIX=":$PORT"
PROXY_TARGET=""
printf '\nFertig. Das Quiz läuft.\n'
printf '\n  Öffentlich (über deinen Proxy):  https://%s/\n' "$DOMAIN"
for ip in $(hostname -I 2>/dev/null); do
  case "$ip" in *:*) continue ;; esac
  printf '  Im Netz direkt (ohne Passkeys): http://%s%s/\n' "$ip" "$PORTSUFFIX"
  [ -n "$PROXY_TARGET" ] || PROXY_TARGET="http://$ip$PORTSUFFIX"
done
printf '\n  Ziel für den Proxy: %s  (Host-Header und X-Forwarded-Proto weitergeben)\n' "${PROXY_TARGET:-http://IP-DES-CONTAINERS$PORTSUFFIX}"
if [ -n "$SETUP_CODE" ]; then
  printf '\n  Einrichtungscode:  %s\n' "$SETUP_CODE"
  printf '  Öffne https://%s/setup und lege dein Verwaltungskonto an.\n' "$DOMAIN"
  printf '  Erst danach ist die Website aktiv, der Code verfällt dann.\n'
else
  printf '\n  Die Website ist aktiv. Konten, Einladungen und Lernstände sind erhalten geblieben.\n'
fi
