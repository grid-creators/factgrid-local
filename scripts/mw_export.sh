#!/usr/bin/env bash
# mw_export.sh – den bereinigten MediaWiki-Spiegel (factgrid_mw) als SQL-Dump zum Herunterladen.
#
# Exportiert wird die lokale Datenbank, NICHT der Roh-Dump aus MW_DUMP_DIR: der ist die komplette
# Produktionsdatenbank mit Passwort-Hashes, E-Mails, IPs und OAuth-Geheimnissen und darf nie
# weitergegeben werden. factgrid_mw enthält nur die Allowlist-Tabellen, bereinigt (README 3.7).
#
# Ergebnis: <dir>/factgrid_edit_history_<dump-datum>.sql.gz (+ .sha256), ältere Exporte werden
# danach gelöscht. Der Chat bietet die Datei unter /downloads an (hinter der FactGrid-Anmeldung).
#
#   scripts/mw_export.sh [zielverzeichnis]     (Default: FACTGRID_DOWNLOAD_DIR bzw. /srv/data/factgrid/downloads)
#   FORCE=1 scripts/mw_export.sh               neu erzeugen, auch wenn der Export zum Dump schon da ist
#
# Läuft täglich nach `make mwdb` (ops/factgrid-mwdb.service, `make downloads`).
set -euo pipefail

DIR=${1:-${FACTGRID_DOWNLOAD_DIR:-/srv/data/factgrid/downloads}}
DB=${MW_DB_NAME:-factgrid_mw}
mkdir -p "$DIR"

q() { mariadb -N -B -e "$1"; }

date=$(q "SELECT v FROM \`$DB\`.mw_meta WHERE k = 'dump_date'")
src=$(q "SELECT v FROM \`$DB\`.mw_meta WHERE k = 'dump_file'")
loaded=$(q "SELECT v FROM \`$DB\`.mw_meta WHERE k = 'loaded_at'")
[[ $date =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "kein dump_date in $DB.mw_meta" >&2; exit 1; }

mapfile -t tables < <(q "SELECT table_name FROM information_schema.tables
                         WHERE table_schema = '$DB' AND table_type = 'BASE TABLE' ORDER BY 1")
mapfile -t views < <(q "SELECT table_name FROM information_schema.tables
                        WHERE table_schema = '$DB' AND table_type = 'VIEW' ORDER BY 1")
# Nur, was der Loader selbst angelegt hat - eine neue Tabelle hier muss erst bewusst freigegeben werden.
for t in "${tables[@]}"; do
  case $t in
    actor|category|categorylinks|change_tag|change_tag_def|comment|image|interwiki|logging|mw_meta|\
    page|page_props|page_restrictions|protected_titles|redirect|revision|sites|site_identifiers|\
    site_stats|user|user_former_groups|user_groups|wbqc_constraints|wbt_*|wb_id_counters|\
    wb_items_per_site|wb_property_info) ;;
    *) echo "unerwartete Tabelle $DB.$t - Export abgebrochen (Allowlist in $0 prüfen)" >&2; exit 1 ;;
  esac
done
cols=$(q "SELECT GROUP_CONCAT(column_name ORDER BY column_name) FROM information_schema.columns
          WHERE table_schema = '$DB' AND table_name = 'user'")
[[ $cols == "user_editcount,user_id,user_is_temp,user_name,user_registration" ]] ||
  { echo "user-Tabelle hat unerwartete Spalten ($cols) - Export abgebrochen" >&2; exit 1; }

out="$DIR/factgrid_edit_history_$date.sql.gz"
part="$out.part"
if [[ -s $out && -s $out.sha256 && -z ${FORCE:-} ]]; then
  echo "[export] $(basename "$out") ist schon da – nichts zu tun (FORCE=1 erzwingt)" >&2
  exit 0
fi
exec 9>"$DIR/.factgrid_edit_history_lock"
flock -n 9 || { echo "[export] ein anderer Export läuft schon" >&2; exit 1; }
rm -f "$DIR"/factgrid_edit_history_*.part          # Reste abgebrochener Läufe
trap 'rm -f "$part"' ERR INT TERM
echo "[export] $DB (${#tables[@]} Tabellen, ${#views[@]} Views) → $out" >&2

{
  cat <<EOF
-- FactGrid edit history (MediaWiki database), cleaned public subset
-- Source: FactGrid MediaWiki SQL dump $src (dump date $date), loaded $loaded
-- Contents: revisions, pages, actors, edit summaries, log, tags, redirects, Wikibase term tables.
-- Removed: page texts (text/content/slots), all private tables (passwords, e-mail, IP addresses,
--   watchlists, OAuth, account requests, recentchanges), user columns except id/name/registration/
--   editcount; suppressed log entries and comments of hidden revisions deleted, hidden users anonymized.
-- Format: MariaDB (tables use ENGINE=Aria). Timestamps are strings YYYYMMDDHHMMSS (UTC).
--   mariadb -e 'CREATE DATABASE factgrid_mw' && zcat $(basename "$out") | mariadb factgrid_mw
EOF
  mariadb-dump --skip-comments --quick --lock-tables "$DB" "${tables[@]}"
  if ((${#views[@]})); then
    # DEFINER weg, sonst braucht der Import SUPER bzw. den Benutzer root@localhost.
    mariadb-dump --skip-comments --no-data "$DB" "${views[@]}" |
      sed -E 's#/\*!50013 DEFINER=[^*]*\*/##; s#DEFINER=`[^`]*`@`[^`]*` ##'
  fi
} | pigz -p 4 -6 > "$part"

pigz -t "$part"
mv "$part" "$out"
(cd "$DIR" && sha256sum "$(basename "$out")" > "$(basename "$out").sha256")
find "$DIR" -maxdepth 1 -name 'factgrid_edit_history_*.sql.gz*' \
  ! -name "$(basename "$out")" ! -name "$(basename "$out").sha256" -print -delete >&2
ls -l "$out" >&2
