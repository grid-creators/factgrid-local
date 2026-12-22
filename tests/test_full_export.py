"""
Tests für den vollständigen Download-Dump (scripts/mw_full_export.py): der Tupel-Parser an
schwierigen Strings und – mit MariaDB-Adminzugang – der ganze Weg an einem synthetischen Roh-Dump:
laden wie `make mwdb` (Datenbank factgrid_mw_exptest), exportieren, das Ergebnis in eine leere
Datenbank importieren und dort nachsehen, dass Texte gelöschter Seiten, versteckte Texte, IPs,
E-Mails und private Tabellen fehlen, alles Öffentliche aber unverändert da ist.
"""
from __future__ import annotations

import gzip
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(HERE))

os.environ.setdefault("QLEVER_ENDPOINT", "http://127.0.0.1:1")
os.environ["FACTGRID_CACHE_DIR"] = str(HERE / ".cache-test")
os.environ["MW_DB_PASSWORD"] = ""

import mw_full_export as fx  # noqa: E402
import mw_load  # noqa: E402
from test_mwdb import _admin_available, _table  # noqa: E402

DB = "factgrid_mw_exptest"
IMPORT_DB = "factgrid_mw_exptest_import"

# Texte mit allem, woran ein naiver Parser scheitert: \' im String, '),( im String, \\ vor dem Ende
T1 = r"""'{\"type\":\"item\",\"labels\":{\"de\":\"it\'s\"}}'"""
T1_PLAIN = """{"type":"item","labels":{"de":"it's"}}"""
T2 = r"""'trick\'),(9,\'x\\'"""
T2_PLAIN = "trick'),(9,'x\\"

DUMP = """-- MySQL dump 10.19  Distrib 10.3.39-MariaDB, for Linux (x86_64)
--
-- Host: localhost    Database: mediawiki
-- ------------------------------------------------------

/*!40101 SET @OLD_CHARACTER_SET_CLIENT=@@CHARACTER_SET_CLIENT */;
/*!40101 SET NAMES utf8mb4 */;
/*!40014 SET @OLD_UNIQUE_CHECKS=@@UNIQUE_CHECKS, UNIQUE_CHECKS=0 */;
/*!40101 SET @OLD_SQL_MODE=@@SQL_MODE, SQL_MODE='NO_AUTO_VALUE_ON_ZERO' */;
""" + _table("account_credentials",
             "  `acd_id` int(10) unsigned NOT NULL AUTO_INCREMENT,\n  `acd_email` tinyblob NOT NULL,\n  PRIMARY KEY (`acd_id`)",
             "INSERT INTO `account_credentials` VALUES (1,'geheim@example.org');", extra=" AUTO_INCREMENT=77") \
    + _table("actor",
             "  `actor_id` bigint(20) unsigned NOT NULL AUTO_INCREMENT,\n  `actor_user` int(10) unsigned DEFAULT NULL,\n"
             "  `actor_name` varbinary(255) NOT NULL,\n  PRIMARY KEY (`actor_id`)",
             "INSERT INTO `actor` VALUES (1,10,'Olaf Simons'),(2,11,'Bot Alpha');") \
    + _table("archive",
             "  `ar_id` int(10) unsigned NOT NULL,\n  `ar_comment_id` bigint(20) unsigned NOT NULL,\n"
             "  `ar_rev_id` int(10) unsigned NOT NULL,\n  PRIMARY KEY (`ar_id`)",
             "INSERT INTO `archive` VALUES (1,900,3);") \
    + _table("comment",
             "  `comment_id` bigint(20) unsigned NOT NULL AUTO_INCREMENT,\n  `comment_hash` int(11) NOT NULL,\n"
             "  `comment_text` blob NOT NULL,\n  `comment_data` blob DEFAULT NULL,\n  PRIMARY KEY (`comment_id`)",
             "INSERT INTO `comment` VALUES (1,0,'Seite angelegt',NULL),(900,0,'Max Mustermann, geb. 1990',NULL);") \
    + _table("content",
             "  `content_id` bigint(20) unsigned NOT NULL AUTO_INCREMENT,\n  `content_size` int(10) unsigned NOT NULL,\n"
             "  `content_sha1` varbinary(32) NOT NULL,\n  `content_model` smallint(5) unsigned NOT NULL,\n"
             "  `content_address` varbinary(255) NOT NULL,\n  PRIMARY KEY (`content_id`)",
             "INSERT INTO `content` VALUES (1,10,'a1',1,'tt:1'),(2,10,'b2',1,'tt:2');\n"
             "INSERT INTO `content` VALUES (3,10,'c3',1,'tt:3'),(4,10,'d4',1,'tt:4');") \
    + _table("content_models",
             "  `model_id` int(11) NOT NULL AUTO_INCREMENT,\n  `model_name` varbinary(64) NOT NULL,\n  PRIMARY KEY (`model_id`)",
             "INSERT INTO `content_models` VALUES (1,'wikibase-item');") \
    + _table("logging",
             "  `log_id` int(10) unsigned NOT NULL AUTO_INCREMENT,\n  `log_type` varbinary(32) NOT NULL DEFAULT '',\n"
             "  `log_action` varbinary(32) NOT NULL DEFAULT '',\n  `log_timestamp` binary(14) NOT NULL,\n"
             "  `log_actor` bigint(20) unsigned NOT NULL,\n  `log_namespace` int(11) NOT NULL DEFAULT 0,\n"
             "  `log_title` varbinary(255) NOT NULL DEFAULT '',\n  `log_page` int(10) unsigned DEFAULT NULL,\n"
             "  `log_comment_id` bigint(20) unsigned NOT NULL,\n  `log_params` blob NOT NULL,\n"
             "  `log_deleted` tinyint(3) unsigned NOT NULL DEFAULT 0,\n  PRIMARY KEY (`log_id`)",
             "INSERT INTO `logging` VALUES (1,'create','create','20190101120000',1,120,'Q42',42,1,'',0),"
             "(2,'suppress','delete','20190102120000',1,120,'Q43',43,1,'',0);") \
    + _table("oldimage",
             "  `oi_name` varbinary(255) NOT NULL DEFAULT '',\n  `oi_archive_name` varbinary(255) NOT NULL DEFAULT '',\n"
             "  `oi_deleted` tinyint(3) unsigned NOT NULL DEFAULT 0",
             "INSERT INTO `oldimage` VALUES ('A.jpg','1!A.jpg',0),('B.jpg','1!B.jpg',1);") \
    + _table("page",
             "  `page_id` int(10) unsigned NOT NULL AUTO_INCREMENT,\n  `page_namespace` int(11) NOT NULL,\n"
             "  `page_title` varbinary(255) NOT NULL,\n  `page_is_redirect` tinyint(3) unsigned NOT NULL DEFAULT 0,\n"
             "  `page_latest` int(10) unsigned NOT NULL,\n  `page_len` int(10) unsigned NOT NULL,\n  PRIMARY KEY (`page_id`)",
             "INSERT INTO `page` VALUES (42,120,'Q42',0,2,300);") \
    + _table("pagelinks",
             "  `pl_from` int(10) unsigned NOT NULL DEFAULT 0,\n  `pl_target_id` bigint(20) unsigned NOT NULL,\n"
             "  PRIMARY KEY (`pl_from`,`pl_target_id`)",
             "INSERT INTO `pagelinks` VALUES (42,1);") \
    + _table("querycache",
             "  `qc_type` varbinary(32) NOT NULL,\n  `qc_value` int(10) unsigned NOT NULL DEFAULT 0,\n"
             "  `qc_namespace` int(11) NOT NULL DEFAULT 0,\n  `qc_title` varbinary(255) NOT NULL DEFAULT ''",
             "INSERT INTO `querycache` VALUES ('Unwatchedpages',0,120,'Q42'),('Deadendpages',0,120,'Q42');") \
    + _table("recentchanges",
             "  `rc_id` int(10) unsigned NOT NULL AUTO_INCREMENT,\n  `rc_ip` varbinary(40) NOT NULL DEFAULT '',\n"
             "  PRIMARY KEY (`rc_id`)",
             "INSERT INTO `recentchanges` VALUES (1,'192.0.2.55');") \
    + _table("revision",
             "  `rev_id` int(10) unsigned NOT NULL AUTO_INCREMENT,\n  `rev_page` int(10) unsigned NOT NULL,\n"
             "  `rev_comment_id` bigint(20) unsigned NOT NULL DEFAULT 0,\n  `rev_actor` bigint(20) unsigned NOT NULL DEFAULT 0,\n"
             "  `rev_timestamp` binary(14) NOT NULL,\n  `rev_minor_edit` tinyint(3) unsigned NOT NULL DEFAULT 0,\n"
             "  `rev_deleted` tinyint(3) unsigned NOT NULL DEFAULT 0,\n  `rev_len` int(10) unsigned DEFAULT NULL,\n"
             "  `rev_parent_id` int(10) unsigned DEFAULT NULL,\n  `rev_sha1` varbinary(32) NOT NULL DEFAULT '',\n"
             "  PRIMARY KEY (`rev_id`)",
             "INSERT INTO `revision` VALUES (1,42,1,1,'20190101120000',0,0,10,0,''),(2,42,1,2,'20190105080000',0,0,10,1,''),"
             "(5,42,1,1,'20190106080000',0,1,10,2,'');") \
    + _table("slots",
             "  `slot_revision_id` bigint(20) unsigned NOT NULL,\n  `slot_role_id` smallint(5) unsigned NOT NULL,\n"
             "  `slot_content_id` bigint(20) unsigned NOT NULL,\n  `slot_origin` bigint(20) unsigned NOT NULL,\n"
             "  PRIMARY KEY (`slot_revision_id`,`slot_role_id`)",
             "INSERT INTO `slots` VALUES (1,1,1,1),(2,1,2,2),(3,1,3,3),(5,1,4,5);") \
    + _table("text",
             "  `old_id` int(10) unsigned NOT NULL AUTO_INCREMENT,\n  `old_text` mediumblob NOT NULL,\n"
             "  `old_flags` tinyblob NOT NULL,\n  PRIMARY KEY (`old_id`)",
             f"INSERT INTO `text` VALUES (1,{T1},'utf-8'),(2,{T2},'utf-8'),(3,'DELETED PAGE TEXT','utf-8');\n"
             "INSERT INTO `text` VALUES (4,'HIDDEN TEXT','utf-8'),(5,'ORPHAN TEXT','utf-8');") \
    + _table("user",
             "  `user_id` int(10) unsigned NOT NULL AUTO_INCREMENT,\n  `user_name` varbinary(255) NOT NULL DEFAULT '',\n"
             "  `user_real_name` varbinary(255) NOT NULL DEFAULT '',\n  `user_password` tinyblob NOT NULL,\n"
             "  `user_email` tinyblob NOT NULL,\n  `user_token` binary(32) NOT NULL DEFAULT '',\n"
             "  `user_registration` binary(14) DEFAULT NULL,\n  `user_editcount` int(11) DEFAULT NULL,\n  PRIMARY KEY (`user_id`)",
             "INSERT INTO `user` VALUES (10,'Olaf Simons','Olaf S.',':pbkdf2:geheim','olaf@example.org','tok',"
             "'20180101000000',3),(11,'Bot Alpha','',':x','bot@example.org','tok','20190101000000',1);") \
    + _table("wb_changes",
             "  `change_id` int(10) unsigned NOT NULL AUTO_INCREMENT,\n  `change_type` varbinary(25) NOT NULL,\n"
             "  `change_time` varbinary(14) NOT NULL,\n  `change_object_id` varbinary(14) NOT NULL,\n"
             "  `change_revision_id` int(10) unsigned NOT NULL,\n  `change_user_id` int(10) unsigned NOT NULL,\n"
             "  `change_info` mediumblob NOT NULL,\n  PRIMARY KEY (`change_id`)",
             "INSERT INTO `wb_changes` VALUES (1,'wikibase-item~update','20190105080000','Q42',2,11,'{}'),"
             "(2,'wikibase-item~update','20190106080000','Q42',5,10,'{\\\"comment\\\":\\\"versteckt\\\"}'),"
             "(3,'wikibase-item~remove','20190107080000','Q43',0,10,'{}');") \
    + """
/*!40101 SET SQL_MODE=@OLD_SQL_MODE */;
/*!40014 SET UNIQUE_CHECKS=@OLD_UNIQUE_CHECKS */;

-- Dump completed on 2026-09-01  1:00:00
"""


def test_tuple_parser_handles_quotes_and_backslashes():
    line = f"INSERT INTO `text` VALUES (1,{T1},'utf-8'),(2,{T2},'utf-8'),(3,'',NULL),(-4,0x1F,'a');\n".encode()
    got = list(fx.tuples(line, line.index(b" VALUES (") + 8))
    assert [fx.num(line, f[0]) for _, _, f in got] == [1, 2, 3, -4]
    assert [line[f[2][0]:f[2][1]] for _, _, f in got] == [b"'utf-8'", b"'utf-8'", b"NULL", b"'a'"]
    assert fx.string(line, got[1][2][1]) == T2[1:-1].encode()
    new, kept, total = fx.filter_insert(line, lambda l, f: fx.num(l, f[0]) in (2, -4))
    assert (kept, total) == (2, 4) and new == f"INSERT INTO `text` VALUES (2,{T2},'utf-8'),(-4,0x1F,'a');\n".encode()
    assert fx.filter_insert(line, lambda l, f: True)[0] is line
    assert fx.filter_insert(line, lambda l, f: False)[0] is None
    for bad in (b"INSERT INTO `t` VALUES (1,'offen);\n", b"INSERT INTO `t` VALUES (1,_binary 'x');\n",
                b"INSERT INTO `t` VALUES (1,2) (3,4);\n"):
        try:
            list(fx.tuples(bad, bad.index(b" VALUES (") + 8))
            assert False, bad
        except ValueError:
            pass


def test_bits():
    b = fx.Bits()
    for i in (0, 7, 8, 22_419_848, 99_000_001):
        b.add(i)
    assert all(i in b for i in (0, 7, 8, 22_419_848, 99_000_001))
    assert not any(i in b for i in (1, 9, 22_419_847, 10**10, -1))


def _q(sql: str, db: str) -> list[list[str]]:
    return mw_load.Admin("mariadb").rows(sql, db)


def test_full_export_end_to_end():
    if not _admin_available():
        print("übersprungen: kein MariaDB-Adminzugang")
        return
    admin = mw_load.Admin("mariadb")
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        dump = tmp / "daily_mediawiki_2026-09-01_01h00m_test.sql.gz"
        with gzip.open(dump, "wb") as fh:
            fh.write(DUMP.encode("utf-8"))
        try:
            # laden wie `make mwdb`
            include = set(mw_load.PUBLIC_TABLES) | set(mw_load.TEMP_TABLES)
            staging = DB + "_new"
            admin.run(f"DROP DATABASE IF EXISTS `{staging}`; CREATE DATABASE `{staging}` CHARACTER SET binary")
            sizes = mw_load.load(admin, dump, staging, include, "Aria TRANSACTIONAL=0 PAGE_CHECKSUM=0")
            mw_load.curate(admin, staging)
            mw_load.write_meta(admin, staging, dump, sizes, include, False)
            mw_load.swap(admin, staging, DB)

            out = tmp / "out"
            (out).mkdir()
            (out / "factgrid_mediawiki_2026-08-01.sql.gz").write_bytes(b"alt")
            (out / "factgrid_mediawiki_2026-08-02.sql.gz.part").write_bytes(b"abgebrochen")
            cmd = [sys.executable, "-I", str(ROOT / "scripts" / "mw_full_export.py"), "--db", DB,
                   "--dump", str(dump), "--out", str(out), "--threads", "1"]
            r = subprocess.run(cmd, capture_output=True, text=True)
            assert r.returncode == 0, r.stdout + r.stderr
            target = out / "factgrid_mediawiki_2026-09-01.sql.gz"
            # nur die neueste Fassung bleibt, Reste abgebrochener Läufe sind weg
            assert sorted(p.name for p in out.iterdir() if not p.name.startswith(".")) == [
                target.name, target.name + ".sha256"]
            # zweiter Lauf zum selben Dump: nichts zu tun; --force baut neu
            stamp = target.stat().st_mtime_ns
            r = subprocess.run(cmd, capture_output=True, text=True)
            assert r.returncode == 0 and "nichts zu tun" in r.stdout and target.stat().st_mtime_ns == stamp, r.stdout
            r = subprocess.run(cmd + ["--force"], capture_output=True, text=True)
            assert r.returncode == 0 and target.stat().st_mtime_ns != stamp, r.stdout + r.stderr
            sql = gzip.decompress(target.read_bytes()).decode("utf-8")

            for secret in ("DELETED PAGE TEXT", "HIDDEN TEXT", "ORPHAN TEXT", "192.0.2.55", "geheim",
                           "olaf@example.org", "Olaf S.", "Max Mustermann", "versteckt", "AUTO_INCREMENT=77",
                           "'suppress'", "B.jpg", "mw_meta", "Unwatchedpages"):
                assert secret not in sql, secret
            for table in ("account_credentials", "archive", "recentchanges", "text", "user", "wb_changes"):
                assert f"CREATE TABLE `{table}`" in sql, table
            assert "-- Export: Tabelle" in sql and "Dump completed" in sql

            # importieren und nachsehen
            admin.run(f"DROP DATABASE IF EXISTS `{IMPORT_DB}`; CREATE DATABASE `{IMPORT_DB}`")
            p = subprocess.run(["mariadb", IMPORT_DB], input=sql.encode("utf-8"), capture_output=True)
            assert p.returncode == 0, p.stderr.decode()
            assert _q("SELECT old_id FROM text ORDER BY 1", IMPORT_DB) == [["1"], ["2"]]
            assert _q("SELECT old_text FROM text WHERE old_id = 1", IMPORT_DB) == [[T1_PLAIN]]
            got = subprocess.run(["mariadb", "-N", "--raw", "-e", "SELECT old_text FROM text WHERE old_id = 2",
                                  IMPORT_DB], capture_output=True).stdout.decode().rstrip("\n")
            assert got == T2_PLAIN, got
            assert _q("SELECT content_id FROM content ORDER BY 1", IMPORT_DB) == [["1"], ["2"]]
            assert _q("SELECT slot_revision_id FROM slots ORDER BY 1", IMPORT_DB) == [["1"], ["2"]]
            assert _q("SELECT rev_id FROM revision ORDER BY 1", IMPORT_DB) == [["1"], ["2"], ["5"]]
            assert _q("SELECT user_name, user_email, user_password, user_real_name FROM user ORDER BY user_id",
                      IMPORT_DB) == [["Olaf Simons", "", "", ""], ["Bot Alpha", "", "", ""]]
            assert _q("SELECT change_id FROM wb_changes", IMPORT_DB) == [["1"]]
            assert _q("SELECT oi_name FROM oldimage", IMPORT_DB) == [["A.jpg"]]
            assert _q("SELECT COUNT(*) FROM pagelinks", IMPORT_DB) == [["1"]]
            assert _q("SELECT qc_type FROM querycache", IMPORT_DB) == [["Deadendpages"]]
            assert _q("SELECT model_name FROM content_models", IMPORT_DB) == [["wikibase-item"]]
            assert _q("SELECT log_id FROM logging", IMPORT_DB) == [["1"]]
            assert _q("SELECT comment_id FROM comment", IMPORT_DB) == [["1"]]
            for empty in ("account_credentials", "archive", "recentchanges"):
                assert _q(f"SELECT COUNT(*) FROM `{empty}`", IMPORT_DB) == [["0"]], empty
            engines = dict(_q(f"SELECT table_name, engine FROM information_schema.tables "
                              f"WHERE table_schema = '{IMPORT_DB}'", IMPORT_DB))
            assert set(engines.values()) == {"InnoDB"}, engines     # Schema wie im Original
        finally:
            admin.run(f"DROP DATABASE IF EXISTS `{IMPORT_DB}`; DROP DATABASE IF EXISTS `{DB}`; "
                      f"DROP DATABASE IF EXISTS `{DB}_new`")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
