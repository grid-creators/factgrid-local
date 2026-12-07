"""
Tests für scripts/user_keys.py (eigene API-Schlüssel je Chat-Benutzer): Namen wie MediaWiki,
Ablehnen geteilter und kaputter Schlüssel, Speichern nur nach erfolgreichem Probelauf, Löschen
mit Rückfall auf .env und die Übersicht – ohne echte API und ohne MediaWiki-Datenbank.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "scripts"))

_TMP = tempfile.mkdtemp()
os.environ.update({
    "QLEVER_ENDPOINT": "http://127.0.0.1:1",
    "FACTGRID_CACHE_DIR": os.path.join(_TMP, "cache"),
    "FACTGRID_CHAT_PROFILES": os.path.join(_TMP, "profiles.json"),
    "FACTGRID_CHAT_HISTORY": os.path.join(_TMP, "history"),
    "FACTGRID_CHAT_USAGE": os.path.join(_TMP, "usage.jsonl"),
    "FACTGRID_OAUTH_KEY": "", "FACTGRID_OAUTH_SECRET": "",
    "FACTGRID_CHAT_MODEL": "openai/gpt-6-luna",
    "FACTGRID_CHAT_MODELS": "openai/gpt-6-luna, deepseek/deepseek-flash",
    "OPENAI_API_KEY": "", "DEEPSEEK_API_KEY": "sk-server-deepseek-0000000000", "ANTHROPIC_API_KEY": "",
    "OPENROUTER_API_KEY": "", "MW_DB_PASSWORD": "",
})

import user_keys  # noqa: E402  (importiert chat/server.py mit der Testumgebung oben)

server = user_keys.server
OPENAI_A = "sk-proj-aaaaaaaaaaaaaaaaaaaaaaaa1111"
OPENAI_B = "sk-proj-bbbbbbbbbbbbbbbbbbbbbbbb2222"
DEEPSEEK_A = "sk-deepseekaaaaaaaaaaaaaaaaaa3333"
PROBES: list = []


def _probe(provider, key):
    PROBES.append((provider, key))
    return (False, "401 Incorrect API key") if "kaputt" in key else (True, "gültig")


REAL_PROBE = user_keys.probe
user_keys.probe = _probe


def _out(fn, *a, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = fn(*a, **kw)
    return result, buf.getvalue()


def _reset():
    server._save_profiles({})
    Path(os.environ["FACTGRID_CHAT_USAGE"]).write_text(
        json.dumps({"ts": "2026-12-01T09:00:00", "user": "David Löblich", "model": "deepseek/deepseek-flash",
                    "key": "server"}, ensure_ascii=False) + "\n", encoding="utf-8")
    PROBES.clear()


def test_canonical_name():
    assert user_keys.canonical("olaf_simons") == "Olaf simons"        # nur der erste Buchstabe
    assert user_keys.canonical("  David_Löblich ") == "David Löblich"
    assert user_keys.mask(OPENAI_A) == "…1111" and user_keys.mask("") == ""


def test_resolve_user():
    _reset()
    assert _out(user_keys.resolve_user, "David_Löblich", False)[0] == "David Löblich"   # aus dem Verbrauch
    name, text = _out(user_keys.resolve_user, "david löblich", False)       # ohne DB: Vorschlag, kein Raten
    assert name is None and "'David Löblich'" in text and "--force" in text
    assert _out(user_keys.resolve_user, "Neu Ling", True)[0] == "Neu Ling"


def test_save_checks_before_writing():
    _reset()
    assert _out(user_keys.save_key, "David Löblich", "openai", OPENAI_A, True, False)[0]
    assert server.user_key("David Löblich", "openai") == OPENAI_A
    # kaputt laut API: nicht gespeichert, der alte bleibt
    ok, text = _out(user_keys.save_key, "David Löblich", "openai", "sk-proj-kaputt-kaputt-kaputt", True, False)
    assert not ok and "lehnt ab" in text and server.user_key("David Löblich", "openai") == OPENAI_A
    # Tippfehler/Leerzeichen: gar nicht erst probiert
    PROBES.clear()
    ok, _ = _out(user_keys.save_key, "David Löblich", "openai", "sk-kurz", True, False)
    assert not ok and not PROBES
    # derselbe Schlüssel bei jemand anderem oder aus .env: abgelehnt, mit --force erlaubt
    ok, text = _out(user_keys.save_key, "Olaf Simons", "openai", OPENAI_A, True, False)
    assert not ok and "David Löblich" in text and server.user_key("Olaf Simons", "openai") == ""
    ok, text = _out(user_keys.save_key, "Olaf Simons", "deepseek", os.environ["DEEPSEEK_API_KEY"], True, False)
    assert not ok and "DEEPSEEK_API_KEY" in text
    assert _out(user_keys.save_key, "Olaf Simons", "openai", OPENAI_A, True, True)[0]
    # --no-check: kein Probelauf
    PROBES.clear()
    assert _out(user_keys.save_key, "Olaf Simons", "deepseek", DEEPSEEK_A, False, False)[0] and not PROBES


def test_set_from_stdin():
    _reset()
    stdin, tty = sys.stdin, user_keys.TTY
    sys.stdin, user_keys.TTY = io.StringIO(f"{OPENAI_B}\n\n"), False       # openai ja, deepseek leer
    try:
        rc, text = _out(user_keys.cmd_set, NS(user="David_Löblich", providers=[], check=True, force=False))
    finally:
        sys.stdin, user_keys.TTY = stdin, tty
    assert rc == 0 and server.user_key("David Löblich", "openai") == OPENAI_B
    assert server.user_key("David Löblich", "deepseek") == ""
    assert OPENAI_B not in text and "…2222" in text                    # nie im Klartext ausgeben


def test_list_and_remove():
    _reset()
    server.set_user_key("David Löblich", OPENAI_A, "openai")
    rc, text = _out(user_keys.cmd_list, NS())
    zeile = next(z for z in text.splitlines() if z.startswith("David Löblich"))
    assert "eigener …1111" in zeile and ".env (geteilt)" in zeile and "2026-12-01" in zeile
    assert OPENAI_A not in text and "1 Benutzer ohne eigenen DeepSeek" in text
    rc, text = _out(user_keys.cmd_remove, NS(user="David_Löblich", providers=["openai"]))
    assert rc == 0 and "…1111 gelöscht" in text and server.user_key("David Löblich", "openai") == ""
    assert (os.stat(server.PROFILES_PATH).st_mode & 0o777) == 0o600


def test_probe_closes_client_in_same_loop():
    """Der Probelauf schließt seinen HTTP-Client, solange die Schleife noch läuft – sonst meldet
    httpx beim nächsten Probelauf 'Event loop is closed' (Task exception was never retrieved)."""
    calls = []

    class Client:
        async def close(self):
            import asyncio
            calls.append(asyncio.get_running_loop().is_running())

    class Backend:
        def __init__(self, api_key):
            self.client = Client()

        async def models(self):
            return [{"id": "openai/gpt-6-luna"}]

    class Broken(Backend):
        async def models(self):
            raise RuntimeError("401 Incorrect API key")

    classes = dict(server.BACKEND_CLASSES)
    try:
        server.BACKEND_CLASSES["openai"] = Backend
        assert REAL_PROBE("openai", OPENAI_A) == (True, "gültig, gpt-6-luna erreichbar")
        server.BACKEND_CLASSES["openai"] = Broken
        assert REAL_PROBE("openai", OPENAI_A) == (False, "401 Incorrect API key")
    finally:
        server.BACKEND_CLASSES.clear()
        server.BACKEND_CLASSES.update(classes)
    assert calls == [True, True]                       # auch nach einem Fehler geschlossen


def test_list_without_shared_keys():
    """Mit Anmeldung und ohne FACTGRID_CHAT_SHARED_KEYS gibt es keinen Rückfall auf .env: die
    Übersicht sagt FEHLT statt '.env (geteilt)'."""
    _reset()
    server.set_user_key("David Löblich", OPENAI_A, "openai")
    server.OAUTH.key, server.OAUTH.secret = "consumer", "geheim"
    try:
        rc, text = _out(user_keys.cmd_list, NS())
    finally:
        server.OAUTH.key = server.OAUTH.secret = ""
    zeile = next(z for z in text.splitlines() if z.startswith("David Löblich"))
    assert "eigener …1111" in zeile and "FEHLT" in zeile and ".env" not in zeile
    assert "DeepSeek (Cloud) nicht nutzen" in text


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
