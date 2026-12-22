#!/usr/bin/env python3
"""
mw_full_export.py – der vollständige MediaWiki-Dump von FactGrid zum Herunterladen, ohne
schützenswerte Inhalte.

    python3 scripts/mw_full_export.py              # Roh-Dump, aus dem factgrid_mw geladen ist
    python3 scripts/mw_full_export.py --out DIR    # Default: FACTGRID_DOWNLOAD_DIR
    python3 scripts/mw_full_export.py --force      # auch wenn der Export zu diesem Dump schon da ist

Läuft täglich nach `make mwdb` (ops/factgrid-mwdb.service, `make downloads`); gibt es den Export
zum geladenen Dump schon, passiert nichts.

Liest den Roh-Dump, aus dem factgrid_mw geladen wurde (mw_meta.dump_file), in einem Durchgang und
schreibt DIR/factgrid_mediawiki_<datum>.sql.gz (+ .sha256); ältere Exporte werden danach gelöscht.
Jede Tabelle des Originals steht darin mit ihrem CREATE TABLE; die Zeilen kommen

  * aus factgrid_mw (CLEANED = mw_load.PUBLIC_TABLES), also nach der Bereinigung des Loaders:
    user nur mit den öffentlichen Spalten (die übrigen bleiben leer), unterdrückte und private
    Logbucheinträge entfernt, versteckte Benutzer und Kommentare anonymisiert, Kommentare
    gelöschter Seiten entfernt;
  * gefiltert aus dem Dump (FILTERED): slots/content/text nur für Versionen, die in `revision`
    stehen (also nicht zu gelöschten Seiten gehören) und deren Text nicht versteckt ist
    (rev_deleted & 1) – der Roh-Dump enthält auch die Texte gelöschter Seiten; oldimage ohne
    versteckte Dateiversionen; wb_changes nur für vollständig sichtbare Versionen; querycache
    ohne Spezialseiten mit eigenem Leserecht (Unwatchedpages);
  * unverändert aus dem Dump (PASS): Link-Tabellen, Suchindex, Caches, Verwaltungstabellen ohne
    Personenbezug;
  * gar nicht (alle übrigen Tabellen, auch künftige): nur das leere CREATE TABLE. Darunter
    Passwörter, E-Mail- und IP-Adressen (recentchanges, ip_changes, log_search, block*),
    Beobachtungslisten, Einstellungen, OAuth, Benachrichtigungen, Sitzungen, Kontoanträge,
    gelöschte Seiten und Dateien (archive, filearchive), die Job-Queue.

Der Roh-Dump selbst wird nie weitergegeben. Laufzeit ≈ 1 h (185 GB SQL), Ergebnis ≈ 20 GB.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mw_load  # noqa: E402
from mw_load import Admin, decompressor, log  # noqa: E402

CLEANED = set(mw_load.PUBLIC_TABLES)
FILTERED = {"content", "slots", "text", "oldimage", "wb_changes", "querycache"}
PASS = {
    # Links und Kategorien der bestehenden Seiten
    "externallinks", "imagelinks", "iwlinks", "langlinks", "linktarget", "pagelinks", "templatelinks",
    # Inhaltsmodelle, Suchindex (aktuelle Texte), Caches, Schema-Verwaltung
    "content_models", "slot_roles", "searchindex", "l10n_cache", "module_deps",
    "querycache_info", "querycachetwo", "updatelog", "user_autocreate_serial",
    # Wikibase-Client-Verwaltung
    "wb_changes_subscription", "wbc_entity_usage",
}
assert not (CLEANED & FILTERED) and not (CLEANED & PASS) and not (FILTERED & PASS)

OUT_PREFIX = "factgrid_mediawiki_"
_TABLE_RE = mw_load._TABLE_RE
_SECTION_SKIP = mw_load._SECTION_SKIP
_COL_RE = re.compile(rb"^  `([^`]+)` ")
_AUTO_INC_RE = re.compile(rb" AUTO_INCREMENT=\d+")
_VALUE_RE = re.compile(rb"[^,)']*")


# --------------------------------------------------------------------------- #
# Bausteine
# --------------------------------------------------------------------------- #
class Bits:
    """Menge nicht-negativer Ganzzahlen als Bitfeld (22 Mio. IDs = 3 MB statt 1 GB als set)."""

    def __init__(self) -> None:
        self.b = bytearray(1 << 20)

    def add(self, i: int) -> None:
        j = i >> 3
        if j >= len(self.b):
            self.b.extend(bytes(max(j + 1 - len(self.b), len(self.b))))
        self.b[j] |= 1 << (i & 7)

    def __contains__(self, i: int) -> bool:
        j = i >> 3
        return 0 <= i and j < len(self.b) and (self.b[j] >> (i & 7)) & 1 == 1


def tuples(buf: bytes, pos: int):
    """Die Tupel eines mysqldump-INSERT ab `pos` (zeigt auf die erste '('): je Tupel
    (start, end, fields), fields = Spannen (a, b) der Rohwerte, Strings mit Anführungszeichen.
    Ein Anführungszeichen beendet einen String, wenn davor eine gerade Zahl Backslashes steht."""
    while True:
        if buf[pos] != 0x28:
            raise ValueError(f"'(' erwartet an Position {pos}: {buf[pos:pos + 40]!r}")
        start, pos, fields = pos, pos + 1, []
        while True:
            if buf[pos] == 0x27:
                j = pos + 1
                while True:
                    j = buf.index(b"'", j)
                    k = j - 1
                    while buf[k] == 0x5C:
                        k -= 1
                    if (j - 1 - k) % 2 == 0:
                        break
                    j += 1
                fields.append((pos, j + 1))
                pos = j + 1
            else:
                end = _VALUE_RE.match(buf, pos).end()
                if end == pos:
                    raise ValueError(f"Wert erwartet an Position {pos}: {buf[pos:pos + 40]!r}")
                fields.append((pos, end))
                pos = end
            c = buf[pos]
            pos += 1
            if c == 0x2C:      # ,
                continue
            if c == 0x29:      # )
                break
            raise ValueError(f"',' oder ')' erwartet an Position {pos - 1}: {buf[pos - 1:pos + 40]!r}")
        yield start, pos, fields
        c = buf[pos:pos + 1]
        if c == b",":
            pos += 1
            continue
        if c == b";":
            return
        raise ValueError(f"',' oder ';' erwartet an Position {pos}: {buf[pos:pos + 40]!r}")


def filter_insert(line: bytes, keep) -> tuple[bytes | None, int, int]:
    """INSERT-Zeile auf die Tupel reduzieren, für die keep(line, fields) wahr ist.
    Liefert (neue Zeile oder None, behalten, gesamt)."""
    p = line.index(b" VALUES (") + 8
    kept, total = [], 0
    for s, e, f in tuples(line, p):
        total += 1
        if keep(line, f):
            kept.append((s, e))
    if len(kept) == total:
        return line, total, total
    if not kept:
        return None, 0, total
    return line[:p] + b",".join(line[s:e] for s, e in kept) + b";\n", len(kept), total


def num(line: bytes, span: tuple[int, int]) -> int:
    return int(line[span[0]:span[1]])


def string(line: bytes, span: tuple[int, int]) -> bytes:
    a, b = span
    if line[a] != 0x27:
        raise ValueError(f"String erwartet: {line[a:b][:40]!r}")
    return line[a + 1:b - 1]


def meta(admin: Admin, db: str) -> dict[str, str]:
    return dict(admin.rows("SELECT k, v FROM mw_meta", db))


def revision_sets(admin: Admin, db: str) -> tuple[Bits, set[int], int]:
    """visible: Versionen in `revision` mit sichtbarem Text; hidden: rev_deleted <> 0 (klein)."""
    visible, hidden, n = Bits(), set(), 0
    args = admin.cmd + ["--batch", "--skip-column-names", "--quick", "--database", db,
                        "-e", "SELECT rev_id, rev_deleted FROM revision"]
    p = subprocess.Popen(args, stdout=subprocess.PIPE, bufsize=1 << 22)
    assert p.stdout is not None
    for row in p.stdout:
        rid, dele = row.split(b"\t")
        rid, dele = int(rid), int(dele)
        n += 1
        if not dele & 1:
            visible.add(rid)
        if dele:
            hidden.add(rid)
    if p.wait() != 0:
        raise SystemExit("Versionen konnten nicht gelesen werden")
    return visible, hidden, n


# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #
class Export:
    def __init__(self, admin: Admin, db: str, dump: Path, out, tmpdir: Path):
        self.admin, self.db, self.dump, self.out, self.tmpdir = admin, db, dump, out, tmpdir
        self.cols: dict[str, list[str]] = {}
        self.stats: dict[str, list] = {}          # Tabelle → [Art, behalten, gesamt]
        self.visible, self.hidden, self.n_rev = revision_sets(admin, db)
        self.allowed_content, self.allowed_text = Bits(), Bits()
        self.slots_done = False
        self.content_buf = None                   # Abschnitt `content`, bis slots gelesen ist
        self.cleaned_have = {r[0] for r in admin.rows(
            "SELECT table_name FROM information_schema.tables "
            f"WHERE table_schema = '{db}' AND table_type = 'BASE TABLE'")}

    # -- Zeilenfilter ---------------------------------------------------------
    def col(self, table: str, name: str) -> int:
        """Position einer Spalte laut CREATE TABLE im Dump."""
        try:
            return self.cols[table].index(name)
        except ValueError:
            raise SystemExit(f"Spalte {table}.{name} fehlt im Dump – Schema unerwartet, Export abgebrochen")

    def keep_slot(self, line, f):
        if num(line, f[self.col("slots", "slot_revision_id")]) in self.visible:
            self.allowed_content.add(num(line, f[self.col("slots", "slot_content_id")]))
            return True
        return False

    def keep_content(self, line, f):
        if num(line, f[self.col("content", "content_id")]) in self.allowed_content:
            addr = string(line, f[self.col("content", "content_address")])
            if addr.startswith(b"tt:"):
                self.allowed_text.add(int(addr[3:]))
            return True
        return False

    def keep_text(self, line, f):
        return num(line, f[self.col("text", "old_id")]) in self.allowed_text

    def keep_oldimage(self, line, f):
        return num(line, f[self.col("oldimage", "oi_deleted")]) == 0

    def keep_wb_change(self, line, f):
        rev = num(line, f[self.col("wb_changes", "change_revision_id")])
        return rev > 0 and rev in self.visible and rev not in self.hidden

    # Spezialseiten, die nur mit eigenem Recht sichtbar sind (Unwatchedpages beruht auf den Beobachtungslisten)
    RESTRICTED_QUERY_PAGES = {b"Unwatchedpages"}

    def keep_querycache(self, line, f):
        return string(line, f[self.col("querycache", "qc_type")]) not in self.RESTRICTED_QUERY_PAGES

    def filtered(self, table: str, line: bytes) -> bytes | None:
        keep = {"slots": self.keep_slot, "content": self.keep_content, "text": self.keep_text,
                "oldimage": self.keep_oldimage, "wb_changes": self.keep_wb_change,
                "querycache": self.keep_querycache}[table]
        if table == "text" and not self.slots_done:
            raise SystemExit("`text` vor `slots` im Dump – Reihenfolge unerwartet, Export abgebrochen")
        new, k, t = filter_insert(line, keep)
        st = self.stats[table]
        st[1] += k
        st[2] += t
        return new

    # -- Abschnitte -------------------------------------------------------------
    def inject(self, table: str) -> None:
        """Zeilen einer bereinigten Tabelle aus factgrid_mw (nur die Datenzeilen von mariadb-dump)."""
        if table not in self.cleaned_have:
            self.out.write(f"-- `{table}`: nicht in {self.db}, keine Zeilen\n".encode())
            return
        args = ["mariadb-dump"] + self.admin.cmd[1:] + [
            "--no-create-info", "--skip-comments", "--complete-insert", "--skip-triggers", "--quick",
            self.db, table]
        p = subprocess.Popen(args, stdout=subprocess.PIPE, bufsize=1 << 22)
        assert p.stdout is not None
        # Nur der Datenblock LOCK TABLES … UNLOCK TABLES; Kopf und Fuß (SET-Anweisungen, Sandbox-Zeile)
        # hat der Roh-Dump schon. mariadb-dump schreibt mehrzeilige INSERTs (eine Zeile je Tupel).
        inside, seen = False, False
        for line in p.stdout:
            if line.startswith(b"LOCK TABLES"):
                inside = seen = True
            if inside:
                self.out.write(line)
                if line.startswith(b"UNLOCK TABLES"):
                    inside = False
        if not seen or inside:
            raise SystemExit(f"mariadb-dump {self.db}.{table}: kein vollständiger Datenblock")
        if p.wait() != 0:
            raise SystemExit(f"mariadb-dump {self.db}.{table} fehlgeschlagen")
        self.stats[table][1] = self.admin.scalar(f"SELECT COUNT(*) FROM `{table}`", self.db)

    def replay_content(self) -> None:
        if self.content_buf is None:
            return
        self.content_buf.flush()
        self.content_buf.seek(0)
        for line in self.content_buf:
            if line.startswith(b"INSERT INTO"):
                line = self.filtered("content", line)
                if line is None:
                    continue
            self.out.write(line)
        self.content_buf.close()
        self.content_buf = None

    def run(self) -> None:
        src = subprocess.Popen(decompressor(self.dump), stdout=subprocess.PIPE, bufsize=1 << 22)
        assert src.stdout is not None
        table, kind, phase = None, None, "head"   # phase: head, ddl, data, drop, after, skip
        total, t0, last = 0, time.time(), time.time()
        try:
            for line in src.stdout:
                total += len(line)
                if time.time() - last > 60:
                    last = time.time()
                    log(f"  … {total / 1e9:.1f} GB gelesen ({table or phase})")
                if line.startswith(b"-- "):
                    m = _TABLE_RE.match(line)
                    if m:
                        table = m.group(1).decode()
                        kind = ("cleaned" if table in CLEANED else "filtered" if table in FILTERED
                                else "pass" if table in PASS else "private")
                        self.stats[table] = [kind, 0, 0]
                        self.cols[table] = []
                        phase = "ddl"
                        if table == "content":    # gepuffert, bis slots gelesen ist
                            self.content_buf = tempfile.TemporaryFile(dir=self.tmpdir)
                        log(f"  {table} ({kind})")
                    elif line.startswith(_SECTION_SKIP):
                        table, kind, phase = None, None, "skip"
                    elif line.startswith(b"-- Dumping data for table") and phase == "ddl":
                        phase = {"cleaned": "drop", "private": "drop"}.get(kind, "data")
                        sink = self.content_buf if table == "content" else self.out
                        sink.write(line)
                        if kind == "cleaned":
                            self.inject(table)
                        elif kind == "private":
                            sink.write(f"-- Zeilen von `{table}` nicht exportiert (schützenswert)\n".encode())
                        continue
                    elif line.startswith(b"-- Dump completed"):
                        table, kind, phase = None, None, "after"
                if phase == "skip":
                    continue
                sink = self.content_buf if (table == "content" and phase in ("ddl", "data")) else self.out
                if phase == "ddl":
                    c = _COL_RE.match(line)
                    if c:
                        self.cols[table].append(c.group(1).decode())
                    if kind == "private" and line.startswith(b") ENGINE="):
                        line = _AUTO_INC_RE.sub(b"", line)
                    sink.write(line)
                elif phase == "drop":
                    if line.startswith(b"UNLOCK TABLES"):
                        phase = "after"
                elif phase == "data":
                    if line.startswith(b"INSERT INTO"):
                        if kind == "filtered" and table != "content":
                            line = self.filtered(table, line)
                        elif kind == "pass":
                            self.stats[table][1] += 1     # bei PASS: Zahl der INSERT-Zeilen
                            self.stats[table][2] += 1
                        if line is not None:
                            sink.write(line)
                    else:
                        sink.write(line)
                        if line.startswith(b"UNLOCK TABLES"):
                            phase = "after"
                            if table == "slots":
                                self.slots_done = True
                                self.replay_content()
                else:                                      # head, after
                    sink.write(line)
        finally:
            src.stdout.close()
            src.wait()
        if src.returncode != 0:
            raise SystemExit(f"Entpacken von {self.dump} fehlgeschlagen ({src.returncode})")
        missing = [t for t in ("content", "slots", "text") if t not in self.stats]
        if missing:
            raise SystemExit(f"Tabellen fehlen im Dump: {', '.join(missing)}")
        if self.content_buf is not None:
            raise SystemExit("`slots` nicht nach `content` gefunden – Export abgebrochen")
        log(f"  Dump gelesen: {total / 1e9:.1f} GB in {(time.time() - t0) / 60:.1f} min")

    def summary(self) -> str:
        lines = ["", "-- Export: Tabelle, Herkunft, Zeilen (cleaned: aus factgrid_mw; filtered: behalten/gesamt;",
                 "--   pass: INSERT-Anweisungen; private: nur Schema)"]
        for t in sorted(self.stats):
            kind, k, n = self.stats[t]
            what = {"cleaned": f"{k} Zeilen", "filtered": f"{k}/{n} Zeilen", "pass": f"{k} INSERT",
                    "private": "nur Schema"}[kind]
            lines.append(f"--   {t:28} {kind:9} {what}")
        return "\n".join(lines) + "\n"


def header(dump: Path, m: dict[str, str]) -> bytes:
    return f"""-- FactGrid MediaWiki database, complete dump without sensitive content
-- Source: {dump.name} (dump date {m.get('dump_date', '?')}), exported {time.strftime('%Y-%m-%d %H:%M')}
-- Every table of the original is defined. Rows are
--   * cleaned (users only with id/name/registration/edit count, suppressed log entries and hidden
--     users/comments removed, comments of deleted pages removed),
--   * filtered: page texts (text/content/slots) only for revisions of existing pages whose text is
--     not hidden; no deleted pages or files,
--   * omitted entirely for private tables: passwords, e-mail and IP addresses, watchlists,
--     preferences, OAuth, notifications, sessions, account requests, blocks, recentchanges, job queue.
-- Import into an empty database (MariaDB/MySQL):
--   mariadb -e 'CREATE DATABASE factgrid' && zcat <file> | mariadb factgrid
-- A summary of rows per table is at the end of this file.

""".encode()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=os.environ.get("MW_DB_NAME", "factgrid_mw"))
    ap.add_argument("--dump-dir", default=os.environ.get("MW_DUMP_DIR", "/srv/data/factgrid/mediawiki"))
    ap.add_argument("--dump", help="Roh-Dump; Default: mw_meta.dump_file in --dump-dir")
    ap.add_argument("--out", default=os.environ.get("FACTGRID_DOWNLOAD_DIR", "/srv/data/factgrid/downloads"))
    ap.add_argument("--admin", default=os.environ.get("MW_DB_ADMIN", "mariadb"))
    ap.add_argument("--threads", type=int, default=3, help="pigz-Threads fürs Komprimieren")
    ap.add_argument("--keep-old", action="store_true", help="ältere Exporte nicht löschen")
    ap.add_argument("--force", action="store_true", help="neu erzeugen, auch wenn der Export schon da ist")
    a = ap.parse_args()

    admin = Admin(a.admin)
    m = meta(admin, a.db)
    dump = Path(a.dump) if a.dump else Path(a.dump_dir) / m.get("dump_file", "")
    if not dump.is_file():
        raise SystemExit(f"Roh-Dump nicht gefunden: {dump}")
    if dump.name != m.get("dump_file") or str(dump.stat().st_size) != m.get("dump_size_gz"):
        raise SystemExit(f"{a.db} ist nicht aus {dump.name} geladen (mw_meta: {m.get('dump_file')}, "
                         f"{m.get('dump_size_gz')} Bytes) – erst `make mwdb`")
    date = m.get("dump_date", "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise SystemExit(f"kein dump_date in {a.db}.mw_meta")

    out_dir = Path(a.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{OUT_PREFIX}{date}.sql.gz"
    part = target.with_name(target.name + ".part")
    if target.is_file() and target.with_name(target.name + ".sha256").is_file() and not a.force:
        log(f"{target.name} ist schon da – nichts zu tun (--force erzwingt)")
        return
    lock = open(out_dir / f".{OUT_PREFIX}lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("Ein anderer Export läuft schon.")
    for stale in out_dir.glob(f"{OUT_PREFIX}*.part"):   # Reste abgebrochener Läufe
        stale.unlink()
        log(f"  Rest entfernt: {stale.name}")
    log(f"Export {dump.name} + {a.db} → {target}")
    with open(part, "wb") as fh:
        comp = subprocess.Popen(["pigz", "-p", str(a.threads), "-6"], stdin=subprocess.PIPE, stdout=fh,
                                bufsize=1 << 22)
        assert comp.stdin is not None
        try:
            comp.stdin.write(header(dump, m))
            log("  Versionen aus factgrid_mw lesen")
            ex = Export(admin, a.db, dump, comp.stdin, out_dir)
            log(f"  {ex.n_rev} Versionen, {len(ex.hidden)} mit versteckten Teilen")
            ex.run()
            comp.stdin.write(ex.summary().encode())
            comp.stdin.close()
        except BaseException:
            comp.kill()
            comp.wait()
            part.unlink(missing_ok=True)
            raise
        if comp.wait() != 0:
            part.unlink(missing_ok=True)
            raise SystemExit("pigz fehlgeschlagen")
    if meta(admin, a.db).get("loaded_at") != m.get("loaded_at"):
        part.unlink(missing_ok=True)
        raise SystemExit(f"{a.db} wurde während des Exports neu geladen – bitte erneut starten")

    log("  Prüfsumme und gzip-Test")
    if subprocess.run(["pigz", "-t", str(part)]).returncode != 0:
        part.unlink(missing_ok=True)
        raise SystemExit("gzip-Test fehlgeschlagen")
    h = hashlib.sha256()
    with open(part, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 24), b""):
            h.update(chunk)
    part.rename(target)
    (out_dir / f"{target.name}.sha256").write_text(f"{h.hexdigest()}  {target.name}\n")
    if not a.keep_old:
        for old in out_dir.glob(f"{OUT_PREFIX}*.sql.gz*"):
            if old.name not in (target.name, f"{target.name}.sha256") and not old.name.endswith(".part"):
                old.unlink()
                log(f"  alt entfernt: {old.name}")
    log(ex.summary())
    log(f"Fertig: {target} ({target.stat().st_size / 1e9:.2f} GB)")


if __name__ == "__main__":
    main()
