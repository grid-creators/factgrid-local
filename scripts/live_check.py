#!/usr/bin/env python3
"""
live_check.py – Nimmt GPT-Live die Sitzung an, die der Chat baut? Kurzer Probelauf ohne Ton.

Öffnet über die WebSocket-Schnittstelle (wss://…/v1/live/sessions, session.start) genau die
Sitzung, die chat/server.py für den Browser anlegt – Sprachmodell, Backend, CLAUDE.md und alle
MCP-Werkzeuge –, wartet auf session.started und ein paar Sekunden auf verspätete Fehler
(responses_validation_failed prüft OpenAI erst nach dem Start), schließt wieder und zeigt die
abgerechnete Dauer. Kostet ein paar Sekunden Sprechzeit.

    make live-check                       # Schlüssel aus OPENAI_API_KEY (.env)
    make live-check ARGS="--user 'Olaf Simons'"   # Schlüssel aus diesem Chat-Profil
    make live-check ARGS="--sip"          # die Telefon-Sitzung (FACTGRID_SIP_MODEL, Telefon-Anweisung)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp"))
sys.path.insert(0, str(ROOT / "chat"))

import server  # noqa: E402  (chat/server.py: lädt .env, kennt SYSTEM, Werkzeuge, Sitzungsaufbau)
import live  # noqa: E402
from fastmcp import Client  # noqa: E402


async def check(key: str, sip: bool, wait: float) -> int:
    import websockets
    async with Client(server.SERVER) as client:
        server.MCP_TOOLS = await client.list_tools()
    session = server._live_config(phone=sip)
    session.pop("type", None)                                    # nur beim Annehmen eines Anrufs
    session["audio"]["format"] = {"type": "audio/pcm", "rate": 24000}   # WebSocket braucht ein Format
    tools = session["delegation"]["responses"]["tools"]
    print(f"Sitzung: {session['model']} → Backend {session['delegation']['responses']['model']}, "
          f"{len(tools)} Werkzeuge, Stimme {session['audio']['output']['voice']}")
    ok, started_at, closing = False, None, False
    try:
        async with websockets.connect(f"{live.WS_BASE}/live/sessions",
                                      additional_headers={"Authorization": f"Bearer {key}"},
                                      open_timeout=15, max_size=16 * 2**20) as ws:
            await ws.send(json.dumps({"type": "session.start", "event_id": "check_start", "session": session}))
            t0 = time.time()
            while time.time() - t0 < 30:
                if started_at and not closing and time.time() - started_at > wait:
                    await ws.send(json.dumps({"type": "session.close", "event_id": "check_close"}))
                    closing = True
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1)
                except asyncio.TimeoutError:
                    continue
                if not isinstance(raw, str):
                    continue
                ev = json.loads(raw)
                kind = ev.get("type", "")
                if kind in ("session.output_audio.delta", "session.input_audio.append"):
                    continue
                if kind == "session.started":
                    ok, started_at = True, time.time()
                    print(f"  session.started  id={(ev.get('session') or {}).get('id', '?')}")
                elif kind == "error":
                    ok = False
                    print(f"  FEHLER  {json.dumps(ev.get('error'), ensure_ascii=False)}")
                elif kind == "session.closed":
                    print(f"  session.closed  reason={ev.get('reason')}  usage={json.dumps(ev.get('usage'))}")
                    break
                else:
                    print(f"  {kind}")
    except websockets.InvalidStatus as e:
        body = e.response.body.decode("utf-8", "replace")[:600] if e.response.body else ""
        print(f"  HTTP {e.response.status_code}: {body}")
        return 1
    print("OK – GPT-Live nimmt die Sitzung an." if ok else "NICHT OK – siehe Meldungen oben.")
    return 0 if ok else 1


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--user", default="", help="OpenAI-Schlüssel aus diesem Chat-Profil statt aus .env")
    ap.add_argument("--sip", action="store_true", help="die Sitzung für Telefonanrufe prüfen")
    ap.add_argument("--wait", type=float, default=4.0, help="Sekunden nach dem Start auf Fehler warten")
    args = ap.parse_args()
    key = server.user_key(args.user, "openai") if args.user else server.server_key("openai")
    if not key:
        sys.exit("Kein OpenAI-Schlüssel: " + (f"Profil {args.user!r} hat keinen." if args.user
                                               else "OPENAI_API_KEY in .env ist leer (oder --user NAME)."))
    sys.exit(asyncio.run(check(key, args.sip, args.wait)))


if __name__ == "__main__":
    main()
