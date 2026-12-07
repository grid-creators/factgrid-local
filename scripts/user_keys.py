#!/usr/bin/env python3
"""
user_keys.py – Jedem Benutzer des Web-Chats eigene API-Schlüssel geben (OpenAI, DeepSeek, …).

Der Chat nimmt den Schlüssel eines Anbieters aus dem Benutzerprofil (.chat-profiles.json,
FACTGRID_CHAT_PROFILES). Den geteilten aus .env nimmt er nur mit FACTGRID_CHAT_SHARED_KEYS=1 –
sonst kann ohne eigenen Schlüssel niemand fragen. Hier trägt der Admin die Profilschlüssel ein. Eingegeben wird verdeckt, damit kein Schlüssel auf
dem Bildschirm, in der Shell-History oder in `ps` steht. Vor dem Speichern wird jeder Schlüssel
einmal gegen die API probiert (GET /models, kostet nichts), wie im Dialog „Schlüssel“ der
Oberfläche. Ein Schlüssel, der schon bei jemand anderem oder in .env liegt, wird abgelehnt:
sonst ließe sich nicht getrennt abrechnen. Wirkt ab der nächsten Frage, ohne Neustart.

    make keys                                      # Übersicht: wer hat welchen Schlüssel
    make keys ARGS="set 'Olaf Simons'"             # alle Anbieter des Chats nacheinander abfragen
    make keys ARGS="set 'Olaf Simons' deepseek"    # nur einen Anbieter
    make keys ARGS="all"                           # alle bekannten Benutzer der Reihe nach
    make keys ARGS="all --missing"                 # nur dort fragen, wo noch kein eigener liegt
    make keys ARGS="remove 'Olaf Simons' openai"   # Profilschlüssel löschen (dann gilt .env)

Benutzer sind FactGrid-Benutzernamen, so wie die Anmeldung sie liefert („Olaf Simons“; „Olaf_Simons“
wird umgeschrieben). Wer noch nie im Chat war, wird gegen die MediaWiki-Datenbank geprüft – so
liegt der Schlüssel schon bereit, wenn sich die Person zum ersten Mal anmeldet.

Ohne Terminal (Pipe) liest `set` je Anbieter eine Zeile von stdin, in der Reihenfolge der
Anbieter; eine leere Zeile lässt den Anbieter aus.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp"))
sys.path.insert(0, str(ROOT / "chat"))

import server  # noqa: E402  (chat/server.py: lädt .env; Profile, Anbieter und Backends wie im Chat)

TTY = sys.stdin.isatty()


def canonical(name: str) -> str:
    """Benutzername wie MediaWiki ihn führt: Unterstrich = Leerzeichen, erster Buchstabe groß."""
    name = " ".join(name.replace("_", " ").split())
    return name[:1].upper() + name[1:]


def mask(key: str) -> str:
    """Nur die letzten vier Zeichen – so zeigen OpenAI und DeepSeek ihre Schlüssel auch an."""
    return "…" + key[-4:] if key else ""


def shared(provider: str) -> bool:
    """Gilt für diesen Anbieter ein geteilter Schlüssel aus .env (FACTGRID_CHAT_SHARED_KEYS)?"""
    return bool(server.server_key(provider)) and server.shared_keys_allowed()


def chat_users() -> dict[str, str]:
    """Alle, die ein Profil haben oder schon gefragt haben: Name -> Datum der letzten Antwort."""
    users = {u: "" for u in server._load_profiles()}
    try:
        with open(server.USAGE_PATH, encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("user"):
                    users[d["user"]] = max(users.get(d["user"], ""), str(d.get("ts") or "")[:10])
    except OSError:
        pass
    return users


def factgrid_account(name: str) -> tuple[bool | None, list[str]]:
    """(Konto vorhanden?, ähnliche Namen). None, wenn die MediaWiki-Datenbank nicht da ist."""
    try:
        from factgrid_mcp import mwdb
        if not mwdb.configured():
            return None, []
        if mwdb.query("SELECT user_name FROM user WHERE user_name = %s", (name,), limit=1).rows:
            return True, []
        for word in sorted((w for w in name.split() if len(w) >= 3), key=len, reverse=True):
            word = word.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            rows = mwdb.query("SELECT user_name FROM user WHERE LOWER(CONVERT(user_name USING utf8mb4)) "
                              "LIKE %s ORDER BY user_editcount DESC", (f"%{word}%",), limit=5).rows
            if rows:
                return False, [r[0] for r in rows]
        return False, []
    except Exception as e:
        print(f"  (MediaWiki-Datenbank nicht abfragbar: {str(e)[:120]})")
        return None, []


def resolve_user(raw: str, force: bool) -> str | None:
    """Eingegebenen Namen auf den Anmeldenamen bringen – oder None (mit Begründung)."""
    name = canonical(raw)
    known = chat_users()
    if name in known:
        return name
    exists, similar = factgrid_account(name)
    if exists:
        print(f"{name!r} war noch nie im Chat; der Schlüssel liegt bereit, sobald sich das Konto anmeldet.")
        return name
    if exists is None:
        similar = [u for u in known if u.casefold() == name.casefold()]
    if force:
        print(f"Achtung: {name!r} ist nicht als FactGrid-Konto bekannt – trotzdem eingetragen (--force).")
        return name
    hint = f" Gemeint: {', '.join(repr(s) for s in similar)}?" if similar else ""
    why = "Kein FactGrid-Konto" if exists is False else "Unbekannt im Chat (MediaWiki-Datenbank nicht da)"
    print(f"{why}: {name!r}.{hint} Mit --force trotzdem eintragen.")
    return None


def providers_arg(names: list[str]) -> list[str]:
    out = [p.strip().lower() for p in names] or list(server.CHAT_PROVIDERS)
    bad = [p for p in out if p not in server.BACKEND_CLASSES]
    if bad:
        sys.exit(f"Unbekannter Anbieter: {', '.join(bad)} ({'|'.join(server.BACKEND_CLASSES)})")
    return out


def malformed(key: str) -> str:
    if len(key) < 20 or any(c.isspace() for c in key):
        return f"sieht nicht wie ein Schlüssel aus ({len(key)} Zeichen)"
    return ""


def shared_with(user: str, key: str) -> str:
    """Bei wem der Schlüssel sonst noch liegt – leer, wenn er nur diesem Benutzer gehört."""
    for other, keys in server._load_profiles().items():
        if other != user and key in (keys or {}).values():
            return f"liegt schon im Profil von {other!r}"
    for p, var in server.SERVER_KEY_VARS.items():
        if key == server.server_key(p):
            return f"ist der gemeinsame Schlüssel {var} aus .env"
    return ""


def probe(provider: str, key: str) -> tuple[bool, str]:
    """Einmal /models mit genau diesem Schlüssel. (ok, Meldung) – die Meldung nennt bei Erfolg,
    ob die freigeschalteten Chat-Modelle des Anbieters damit erreichbar sind."""
    async def models() -> list[dict]:
        backend = server.BACKEND_CLASSES[provider](api_key=key)
        try:
            return await backend.models()
        finally:
            # In derselben Schleife schließen: sonst räumt der Garbage Collector den Client erst
            # während des nächsten asyncio.run() ab, und httpx meldet "Event loop is closed".
            close = getattr(getattr(backend, "client", None), "close", None)
            if close:
                await close()

    try:
        listed = {m["id"] for m in asyncio.run(models())}
    except Exception as e:
        return False, str(e)[:300]
    wanted = [m for m in server.CHAT_MODELS if server.split_model(m)[0] == provider]
    missing = [server.split_model(m)[1] for m in wanted if m not in listed]
    if missing:
        return True, f"gültig, aber {', '.join(missing)} ist damit NICHT freigeschaltet"
    return True, "gültig" + (f", {', '.join(server.split_model(m)[1] for m in wanted)} erreichbar" if wanted else "")


def save_key(user: str, provider: str, key: str, check: bool, force: bool) -> bool:
    why = malformed(key)
    if why:
        print(f"  ✗ nicht gespeichert: Eingabe {why}.")
        return False
    why = shared_with(user, key)
    if why and not force:
        print(f"  ✗ nicht gespeichert: Schlüssel {why} – dann ließe sich nicht getrennt abrechnen "
              f"(--force erlaubt es trotzdem).")
        return False
    if check:
        ok, note = probe(provider, key)
        if not ok:
            print(f"  ✗ nicht gespeichert, {server.provider_label(provider)} lehnt ab: {note}")
            return False
    else:
        note = "ungeprüft (--no-check)"
    server.set_user_key(user, key, provider)
    print(f"  ✓ gespeichert ({mask(key)}), {note}")
    return True


def read_key(prompt: str) -> str:
    if TTY:
        return getpass.getpass(prompt).strip()
    return sys.stdin.readline().strip()


def ask_user(user: str, providers: list[str], args, missing_only: bool = False) -> bool:
    """Für einen Benutzer je Anbieter einen Schlüssel abfragen. False, wenn etwas nicht ging."""
    ok = True
    for p in providers:
        current = server.user_key(user, p)
        if missing_only and current:
            continue
        state = f"eigener {mask(current)}" if current else ("bisher .env" if shared(p) else "keiner")
        while True:
            key = read_key(f"  {server.provider_label(p)} für {user} [{state}] (Enter = so lassen): ")
            if not key:
                break
            if save_key(user, p, key, args.check, args.force):
                break
            if not TTY:
                ok = False
                break
    return ok


def cmd_list(_args) -> int:
    users = chat_users()
    providers = list(server.CHAT_PROVIDERS)
    profiles = server._load_profiles()
    width = max([len(u) for u in users] + [8])
    print(f"{'Benutzer':<{width}}  " + "".join(f"{p:<16}" for p in providers) + "zuletzt im Chat")
    without = {p: 0 for p in providers}
    for u in sorted(users, key=str.casefold):
        cells = []
        for p in providers:
            key = (profiles.get(u) or {}).get(p, "")
            if key:
                cells.append(f"eigener {mask(key)}")
                continue
            without[p] += 1
            cells.append(".env (geteilt)" if shared(p) else "FEHLT")
        print(f"{u:<{width}}  " + "".join(f"{c:<16}" for c in cells) + (users[u] or "–"))
    if not users:
        print("(noch niemand – Profile und Verbrauch sind leer)")
    print()
    print(f"Profile: {server.PROFILES_PATH}")
    for p in providers:
        if not without[p]:
            continue
        if shared(p):
            print(f"{without[p]} Benutzer ohne eigenen {server.provider_label(p)}-Schlüssel laufen auf "
                  f"{server.SERVER_KEY_VARS.get(p)} aus .env.")
        else:
            print(f"{without[p]} Benutzer ohne eigenen {server.provider_label(p)}-Schlüssel können "
                  f"{server.provider_label(p)} nicht nutzen (kein Rückfall auf .env).")
    return 0


def cmd_set(args) -> int:
    user = resolve_user(args.user, args.force)
    if not user:
        return 1
    return 0 if ask_user(user, providers_arg(args.providers), args) else 1


def cmd_all(args) -> int:
    providers = providers_arg(args.providers)
    users = chat_users()
    if not TTY:
        sys.exit("`all` fragt nacheinander und braucht ein Terminal.")
    print("Enter lässt einen Schlüssel so, wie er ist; Strg-C bricht ab (Gespeichertes bleibt).")
    ok = True
    try:
        for u in sorted(users, key=str.casefold):
            if args.missing and all(server.user_key(u, p) for p in providers):
                continue
            print(f"\n{u}" + (f"  (zuletzt im Chat {users[u]})" if users[u] else ""))
            ok = ask_user(u, providers, args, missing_only=args.missing) and ok
    except (KeyboardInterrupt, EOFError):
        print("\nAbgebrochen.")
        return 1
    print()
    cmd_list(args)
    return 0 if ok else 1


def cmd_remove(args) -> int:
    user = canonical(args.user)
    if user not in server._load_profiles():
        print(f"{user!r} hat kein Profil.")
        return 1
    for p in providers_arg(args.providers):
        had = server.user_key(user, p)
        server.clear_user_key(user, p)
        after = ".env (geteilt)" if shared(p) else "keinen Schlüssel mehr"
        print(f"  {server.provider_label(p)}: " + (f"{mask(had)} gelöscht, {user} nutzt jetzt {after}."
                                                  if had else "hatte keinen eigenen."))
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-check", dest="check", action="store_false",
                    help="Schlüssel nicht vorher gegen die API probieren")
    ap.add_argument("--force", action="store_true",
                    help="auch für unbekannte Namen und für Schlüssel, die schon jemand anderes hat")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("list", help="Übersicht (Standard)")
    s = sub.add_parser("set", help="Schlüssel für einen Benutzer eingeben")
    s.add_argument("user")
    s.add_argument("providers", nargs="*", help=f"Standard: {' '.join(server.CHAT_PROVIDERS)}")
    a = sub.add_parser("all", help="alle bekannten Benutzer nacheinander abfragen")
    a.add_argument("providers", nargs="*")
    a.add_argument("--missing", action="store_true", help="nur wo noch kein eigener Schlüssel liegt")
    r = sub.add_parser("remove", help="Profilschlüssel löschen")
    r.add_argument("user")
    r.add_argument("providers", nargs="*")
    for p in (s, a, r):        # Schalter auch hinter dem Unterbefehl erlauben
        p.add_argument("--no-check", dest="check", action="store_false", default=argparse.SUPPRESS)
        p.add_argument("--force", action="store_true", default=argparse.SUPPRESS)
    args = ap.parse_args()
    sys.exit({"set": cmd_set, "all": cmd_all, "remove": cmd_remove}.get(args.cmd, cmd_list)(args))


if __name__ == "__main__":
    main()
