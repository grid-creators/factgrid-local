"""
live.py – Mit dem FactGrid-Chat sprechen: GPT-Live von OpenAI im Browser (WebRTC) und am
Telefon (SIP). Protokoll nach https://developers.openai.com/api/docs/guides/live.

Aufbau
  * Ein Sprachmodell (FACTGRID_LIVE_MODEL, Vorgabe gpt-live-1.1) hört zu, spricht und
    entscheidet, wann es "delegiert". Die eigentliche Arbeit macht ein Backend-Modell über die
    Responses-API (delegation.type = "responses", FACTGRID_LIVE_BACKEND, Vorgabe gpt-6-luna) –
    mit den Werkzeugen des MCP-Servers und CLAUDE.md als Anweisung, wie im Text-Chat.
  * Die Werkzeuge laufen auf DIESEM Server: er hängt sich per WebSocket an die Sitzung
    (/v1/live/sessions/{id}/attach, "Sideband"), liest die Funktionsaufrufe des Backends aus den
    response.event-Umschlägen, ruft den MCP auf und schickt die Ergebnisse zurück. Der Browser
    bekommt nur Ton und Ereignisse, nie einen Schlüssel und nie einen Tool-Zugang.
  * Browser: das SDP-Angebot geht an /api/live/session, der Server legt die Sitzung mit
    POST /v1/live/sessions an und gibt die SDP-Antwort zurück; der Ton fließt danach direkt
    zwischen Browser und OpenAI.
  * Telefon: ein SIP-Trunk (Twilio, Telnyx, …) leitet Anrufe an
    sip:<projekt-id>@sip.api.openai.com;transport=tls. OpenAI meldet jeden Anruf per Webhook
    (live.transport.incoming) an /api/live/sip; der Server prüft die Signatur
    (OPENAI_WEBHOOK_SECRET), nimmt mit POST …/accept an und hängt sich wie oben an.

Was gesagt wird (session.input_transcript.delta / session.output_transcript.delta) und die
Tool-Aufrufe landen über Transcript im neutralen Gesprächsformat des Chats und damit in der
Seitenleiste.

Dieses Modul kennt nur das Protokoll. Gesprächsablage, Schlüssel, MCP und Buchhaltung bringt
chat/server.py mit (call_tool, on_change).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import uuid
from typing import Awaitable, Callable

import httpx

# ---------------------------------------------------------------------------
# Einstellungen (.env). Funktionen lesen die Modul-Variablen erst beim Aufruf, damit Tests
# sie umsetzen können.
# ---------------------------------------------------------------------------
API_BASE = os.environ.get("OPENAI_LIVE_BASE_URL", "https://api.openai.com/v1").rstrip("/")
WS_BASE = re.sub(r"^http", "ws", API_BASE)
ENABLED = os.environ.get("FACTGRID_LIVE", "1").strip().lower() not in ("0", "no", "off", "false", "nein")
LIVE_MODEL = os.environ.get("FACTGRID_LIVE_MODEL", "gpt-live-1.1").strip()
SIP_MODEL = os.environ.get("FACTGRID_SIP_MODEL", "").strip() or LIVE_MODEL
BACKEND_MODEL = os.environ.get("FACTGRID_LIVE_BACKEND", "gpt-6-luna").strip()
VOICE = os.environ.get("FACTGRID_LIVE_VOICE", "marin").strip()
# Obergrenze je Sitzung. OpenAI selbst beendet Anrufe erst nach 2 h; abgerechnet wird je Sekunde.
MAX_SECONDS = int(float(os.environ.get("FACTGRID_LIVE_MAX_MINUTES", "20")) * 60)
# Telefon: an, sobald das Webhook-Geheimnis gesetzt ist (Settings → Project → Webhooks).
WEBHOOK_SECRET = os.environ.get("OPENAI_WEBHOOK_SECRET", "").strip()
SIP_ALLOW = os.environ.get("FACTGRID_SIP_ALLOW", "*").strip()      # "*" oder Nummern, "+49*" als Präfix
SIP_MAX_CALLS = int(os.environ.get("FACTGRID_SIP_MAX_CALLS", "2"))

_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")   # live_… – kommt in Pfade, also nichts anderes


class LiveError(RuntimeError):
    """Fehler der Live-API mit der Meldung von OpenAI."""


# ---------------------------------------------------------------------------
# Anweisungen. Das Sprachmodell bekommt eine kurze Rolle mit den Abschnitten, die
# live-prompting empfiehlt (Backchannel, Interruption, Delegation); das Backend den vollen
# Arbeitsablauf aus CLAUDE.md plus Regeln fürs Vorlesen.
# ---------------------------------------------------------------------------
def voice_instructions(model: str, phone: bool = False) -> str:
    # gpt-live-1 delegiert über ein eigenes Token statt über die Delegations-Sätze (live-prompting).
    if model == "gpt-live-1":
        do, dont = "Generate <|SpawnThinking|> when:", "Do not generate <|SpawnThinking|> when:"
        before = ("Generate <|SpawnThinking|> before giving an answer that depends on backend work. "
                  "Do not guess the result while waiting.")
    else:
        do, dont = "Delegate to the backend when:", "Do not delegate when:"
        before = ("Delegate to the backend before giving an answer that depends on backend work. "
                  "Do not guess the result while waiting.")
    who = "a caller on the telephone" if phone else "a user in the web browser"
    return f"""You are the voice of FactGrid, a Wikibase database for historians: people, places,
organisations, events and documents, mostly from German-speaking history, plus the edit history
of the wiki itself. You are talking with {who}. Speak German unless the person speaks another
language; then answer in theirs.

# Backchannel
Keep acknowledgements short and natural, for example "Moment, ich schaue nach." Say names,
dates and numbers; never read out IDs, URLs, tables or SPARQL unless the person asks for them.

# Interruption
When the person interrupts, stop and listen. Do not repeat what you already said unless asked.

# Delegation
The backend searches FactGrid. It can look up people, places, organisations, events, documents
and properties, run database queries, count and list things, and report who edited which page
and when.
{do}
- the person asks anything about FactGrid content, its data model or its edit history
- a follow-up needs new facts, numbers, dates, names or lists
{dont}
- the person greets you, thanks you, says goodbye, or asks you to repeat or slow down
- the person asks what you can do; answer that briefly yourself
{before}
Never state facts, numbers, dates or IDs about FactGrid from your own knowledge; report only
what the backend found, and say so plainly when it found nothing. For long results give the
total and the first three to five entries, then offer more."""


VOICE_ADDENDUM = """

## Sprachausgabe (GPT-Live)

Diese Antwort wird nicht angezeigt, sondern von einem Sprachmodell vorgelesen. Deshalb:
- Das Ergebnis in wenigen kurzen Sätzen, ohne Markdown, Tabellen, Codeblöcke, Links oder Listenzeichen.
- Namen statt IDs; eine Q-ID nur, wenn ausdrücklich danach gefragt wird.
- Lange Listen: die Gesamtzahl und die ersten drei bis fünf Einträge.
- Die Abschnitte über Downloads und TSV-Blöcke gelten hier nicht.
- Daten so schreiben, dass man sie vorlesen kann („12. März 1781“).
- Nichts ergänzen, was die Werkzeuge nicht geliefert haben; ein leeres Ergebnis offen sagen.
"""


def session_config(*, system: str, tools: list[dict], model: str = "", phone: bool = False,
                   sip: bool = False) -> dict:
    """Die Sitzung für POST /v1/live/sessions (Browser) bzw. …/accept (Telefon). tools im
    Format der Responses-API ({"type": "function", "name", "description", "parameters"}) –
    dieselben wie im Text-Chat. Ein Audioformat steht nicht darin: WebRTC handelt es über SDP
    aus, SIP über den Trunk."""
    model = model or LIVE_MODEL
    session = {
        "model": model,
        "instructions": voice_instructions(model, phone),
        "audio": {"output": {"voice": VOICE}},
        "delegation": {"type": "responses", "responses": {
            "model": BACKEND_MODEL,
            "instructions": system + VOICE_ADDENDUM,
            "tools": tools,
            "tool_choice": "auto",
        }},
    }
    return {"type": "live", **session} if sip else session   # accept will den Typ, create nicht


# ---------------------------------------------------------------------------
# REST: Sitzung anlegen, Anruf annehmen, ablehnen, auflegen.
# ---------------------------------------------------------------------------
def _headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}"}


def _session_path(session_id: str, action: str = "") -> str:
    if not _SESSION_ID.match(session_id or ""):
        raise LiveError(f"Ungültige Sitzungs-ID {session_id!r}.")
    return f"/live/sessions/{session_id}" + (f"/{action}" if action else "")


def _api_error(r: httpx.Response) -> str:
    try:
        err = r.json().get("error") or {}
    except ValueError:
        err = {}
    msg = err.get("message") if isinstance(err, dict) else str(err)
    return f"OpenAI {r.status_code}: {msg or r.text[:300]}"


async def _post(api_key: str, path: str, body: dict | None = None, timeout: float = 20.0) -> httpx.Response:
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(API_BASE + path, headers=_headers(api_key),
                              **({"json": body} if body is not None else {}))
    if r.status_code >= 400:
        raise LiveError(_api_error(r))
    return r


async def create_webrtc(api_key: str, session: dict, sdp: str) -> tuple[str, str]:
    """Browser-Sitzung anlegen: (Sitzungs-ID, SDP-Antwort für setRemoteDescription)."""
    r = await _post(api_key, "/live/sessions",
                    {"session": session, "transport": {"type": "webrtc", "sdp": sdp}})
    data = r.json()
    try:
        return data["session"]["id"], data["transport"]["sdp"]
    except (KeyError, TypeError):
        raise LiveError(f"Unerwartete Antwort von OpenAI: {json.dumps(data)[:300]}") from None


async def accept_sip(api_key: str, session_id: str, session: dict) -> None:
    await _post(api_key, _session_path(session_id, "accept"), {"session": session})


async def reject_sip(api_key: str, session_id: str, status_code: int = 486) -> None:
    await _post(api_key, _session_path(session_id, "reject"), {"status_code": int(status_code)})


async def hangup(api_key: str, session_id: str) -> None:
    await _post(api_key, _session_path(session_id, "hangup"))


# ---------------------------------------------------------------------------
# Telefon: Webhook prüfen, Anrufer erkennen, Freigabe.
# ---------------------------------------------------------------------------
_WEBHOOKS = None


def verify_webhook(payload: bytes, headers) -> dict:
    """Signatur prüfen (webhook-id/-timestamp/-signature, höchstens 5 Minuten alt) und das
    Ereignis zurückgeben. Wirft bei falscher Signatur. Geprüft wird mit dem SDK – nur die
    Prüfung, nicht unwrap(): dessen Typen kennen die Live-Ereignisse nicht unbedingt."""
    global _WEBHOOKS
    if not WEBHOOK_SECRET:
        raise LiveError("OPENAI_WEBHOOK_SECRET ist nicht gesetzt.")
    if _WEBHOOKS is None:
        import openai
        _WEBHOOKS = openai.OpenAI(api_key="nicht-benutzt", webhook_secret=WEBHOOK_SECRET).webhooks
    _WEBHOOKS.verify_signature(payload, headers, secret=WEBHOOK_SECRET)
    return json.loads(payload)


def sip_header(headers, name: str) -> str:
    """Wert eines SIP-Headers aus data.sip_headers ([{name, value}, …])."""
    for h in headers or []:
        if isinstance(h, dict) and str(h.get("name", "")).lower() == name.lower():
            return str(h.get("value") or "")
    return ""


def caller_number(from_header: str) -> str:
    """'"Max" <sip:+49301234@trunk.example>;tag=1' → '+49301234'. Leer bei unterdrückter Nummer.
    Die Nummer kommt vom Trunk und ist nicht fälschungssicher – zum Bremsen der Kosten taugt
    sie, als Ausweis nicht."""
    m = re.search(r"(?:sips?|tel):([^@;>\s]+)", from_header or "")
    user = m.group(1) if m else ""
    number = re.sub(r"[^\d+]", "", user)
    return number if re.search(r"\d", number) else ""


def caller_allowed(number: str, allow: str | None = None) -> bool:
    """FACTGRID_SIP_ALLOW: "*" = alle; sonst Komma-Liste von Nummern, "+49*" als Präfix."""
    rules = [r.strip().replace(" ", "") for r in (SIP_ALLOW if allow is None else allow).split(",") if r.strip()]
    for rule in rules:
        if rule == "*":
            return True
        if number and (number == rule or (rule.endswith("*") and number.startswith(rule[:-1]))):
            return True
    return False


# ---------------------------------------------------------------------------
# Mitschrift im neutralen Gesprächsformat des Chats. Transkript-Häppchen haben weder eine
# Item-ID noch ein Ende-Ereignis (live-conversations): ein Wechsel des Sprechers schließt den
# vorigen Beitrag ab, ein Werkzeugaufruf beide.
# ---------------------------------------------------------------------------
class Transcript:
    def __init__(self, messages: list[dict]):
        self.messages = messages          # die Liste des Gesprächs, wird direkt ergänzt
        self.user = ""
        self.assistant = ""

    def _has_user(self) -> bool:
        return any(m.get("role") == "user" for m in self.messages)

    def _flush_user(self) -> None:
        text = " ".join(self.user.split())
        if text:
            self.messages.append({"role": "user", "content": text, "voice": True})
        self.user = ""

    def _flush_assistant(self) -> None:
        text = " ".join(self.assistant.split())
        # Eine Begrüßung vor der ersten Frage wird nicht gespeichert: ein Verlauf, der mit dem
        # Assistenten beginnt, wäre für manche Anbieter beim Weiterführen im Text ungültig.
        if text and self._has_user():
            self.messages.append({"role": "assistant", "content": text, "tool_calls": [], "voice": True})
        self.assistant = ""

    def heard(self, delta: str) -> None:
        if self.assistant.strip():
            self._flush_assistant()
        self.user += delta

    def said(self, delta: str) -> None:
        if self.user.strip():
            self._flush_user()
        self.assistant += delta

    def flush(self) -> None:
        self._flush_user()
        self._flush_assistant()

    def tools(self, calls: list[dict], results: list[str]) -> None:
        """Eine Runde Funktionsaufrufe des Backends samt Ergebnissen."""
        self.flush()
        if not self._has_user():          # Frage noch nicht transkribiert - Platzhalter
            self.messages.append({"role": "user", "content": "…", "voice": True})
        self.messages.append({"role": "assistant", "content": "", "voice": True,
                              "tool_calls": [{"id": c["id"], "name": c["name"], "args": c["args"]}
                                             for c in calls]})
        for c, text in zip(calls, results):
            self.messages.append({"role": "tool", "id": c["id"], "name": c["name"], "content": text})


def _usage(u) -> dict:
    """Tokens einer Backend-Antwort (Responses-Form, input enthält die gecachten schon)."""
    u = u if isinstance(u, dict) else {}
    details = u.get("input_tokens_details") or {}
    return {"input": int(u.get("input_tokens") or 0), "cached": int(details.get("cached_tokens") or 0),
            "cache_write": 0, "output": int(u.get("output_tokens") or 0)}


def _parse_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {"query": str(raw)}
    return value if isinstance(value, dict) else {"value": value}


# Ton kommt auch über das Sideband (gespiegelt); der wird nicht gebraucht.
_AUDIO_EVENTS = {"session.output_audio.delta", "session.input_audio.append"}


# ---------------------------------------------------------------------------
# Sideband: an eine laufende Sitzung anhängen, Werkzeuge ausführen, mitschreiben.
# ---------------------------------------------------------------------------
class Sideband:
    def __init__(self, api_key: str, session_id: str, *,
                 call_tool: Callable[[str, dict], Awaitable[str]],
                 transcript: Transcript,
                 on_change: Callable[[], None] = lambda: None,
                 notify: Callable[[dict], None] = lambda event: None,
                 sip: bool = False, max_seconds: int | None = None):
        _session_path(session_id)          # prüft die ID
        self.api_key, self.session_id, self.sip = api_key, session_id, sip
        self.call_tool, self.transcript, self.on_change = call_tool, transcript, on_change
        self.notify = notify               # Ereignisse für die Oberfläche (attached, tool_*, error)
        self.max_seconds = MAX_SECONDS if max_seconds is None else max_seconds
        self.seen: set[str] = set()                    # event_ids (die letzten 3 s kommen doppelt)
        self.calls: dict[str, dict] = {}               # call_id → {name, args, task}; jeder genau einmal
        self.pending: dict[str, list[str]] = {}        # delegation_id → offene call_ids dieser Runde
        self.responses: set[str] = set()               # gezählte Backend-Antworten (Usage je ID einmal)
        self.usage = dict.fromkeys(("input", "cached", "cache_write", "output"), 0)
        self.steps = 0                                 # Backend-Antworten
        self.tool_calls = 0
        self.voice_seconds = 0.0                       # Sprechdauer laut OpenAI (Abrechnung)
        self.reason = ""
        self.errors: list[str] = []
        self.done = asyncio.Event()
        self._ws = None
        self._send_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    # -- Verbindung ---------------------------------------------------------
    async def run(self) -> None:
        import websockets
        url = f"{WS_BASE}{_session_path(self.session_id, 'attach')}"
        deadline = asyncio.create_task(self._deadline())
        try:
            # Direkt nach dem Anlegen kann das Anhängen scheitern, solange der Browser seine
            # WebRTC-Verbindung noch aufbaut - einige Sekunden lang wieder versuchen.
            for attempt in range(6):
                try:
                    ws = await websockets.connect(url, additional_headers=_headers(self.api_key),
                                                  open_timeout=15, max_size=16 * 2**20)
                    break
                except Exception as e:
                    if attempt == 5:
                        raise LiveError(f"Anhängen an {self.session_id} fehlgeschlagen: {e}") from None
                    await asyncio.sleep(0.5 * (attempt + 1))
            self._ws = ws
            self._notify({"type": "attached"})
            async with ws:
                async for raw in ws:
                    if isinstance(raw, (bytes, bytearray)):
                        continue
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    await self.handle(event)
                    if event.get("type") == "session.closed":
                        break
        finally:
            self._ws = None
            deadline.cancel()
            for task in list(self._tasks):
                task.cancel()
            self.transcript.flush()
            self.done.set()

    async def send(self, event: dict) -> bool:
        async with self._send_lock:
            if self._ws is None:
                return False
            try:
                await self._ws.send(json.dumps(event, ensure_ascii=False))
                return True
            except Exception as e:
                self.errors.append(f"senden: {e}")
                return False

    async def close(self) -> None:
        """Sitzung beenden; das Ende (session.closed) kommt dann über die Verbindung."""
        if self.sip:
            try:
                await hangup(self.api_key, self.session_id)
            except Exception as e:
                self.errors.append(f"auflegen: {e}")
        await self.send({"type": "session.close"})

    async def _deadline(self) -> None:
        await asyncio.sleep(self.max_seconds)
        self.reason = "max_seconds"
        await self.close()

    def _notify(self, event: dict) -> None:
        try:
            self.notify(event)
        except Exception:
            pass

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # -- Ereignisse ---------------------------------------------------------
    async def handle(self, event: dict) -> None:
        kind = event.get("type", "")
        if kind in _AUDIO_EVENTS:
            return
        eid = event.get("event_id")
        if eid:
            if eid in self.seen:
                return
            self.seen.add(eid)
        if kind == "session.input_transcript.delta":
            self.transcript.heard(event.get("delta") or "")
        elif kind == "session.output_transcript.delta":
            self.transcript.said(event.get("delta") or "")
        elif kind == "response.event":
            self._backend(event.get("delegation_id") or "", event.get("event") or {})
        elif kind == "session.usage.updated":     # Stand, nicht Zuwachs: ersetzen statt addieren
            self.voice_seconds = float((event.get("usage") or {}).get("seconds") or self.voice_seconds)
        elif kind == "session.closed":
            self.voice_seconds = float((event.get("usage") or {}).get("seconds") or self.voice_seconds)
            self.reason = self.reason or str(event.get("reason") or "")
        elif kind == "transport.failed":
            err = event.get("error") or {}
            self.reason = f"transport.failed: {err.get('code', '')} {err.get('message', '')}".strip()
        elif kind == "error":
            err = event.get("error") or {}
            msg = f"{err.get('code') or err.get('type') or 'error'}: {err.get('message', '')}"
            self.errors.append(msg)
            self._notify({"type": "error", "message": msg})
            print(f"GPT-Live {self.session_id}: {msg}", file=sys.stderr)
            # Das Backend wartet auf Ergebnisse, deren Runde hier nicht als abgeschlossen ankam:
            # alles Offene jetzt zurückgeben, statt die Sitzung hängen zu lassen.
            if err.get("code") in ("tool_outputs_required", "function_call_outputs_required"):
                for delegation_id in list(self.pending):
                    self._spawn(self._submit(self.pending.pop(delegation_id)))

    def _backend(self, delegation_id: str, inner: dict) -> None:
        """Ein Ereignis des Backends (Responses-Ereignis im response.event-Umschlag)."""
        kind = inner.get("type", "")
        if kind == "response.output_item.done":
            item = inner.get("item") or {}
            call_id = item.get("call_id")
            # Erst das fertige Item zählt, nicht arguments.done; jeder Aufruf genau einmal.
            if item.get("type") == "function_call" and call_id and call_id not in self.calls:
                call = {"id": call_id, "name": str(item.get("name") or ""),
                        "args": _parse_args(item.get("arguments"))}
                self._notify({"type": "tool_call", "id": call_id, "name": call["name"], "args": call["args"]})
                call["task"] = self._spawn(self._tool(call))
                self.calls[call_id] = call
                self.pending.setdefault(delegation_id, []).append(call_id)
                self.tool_calls += 1
        elif kind in ("response.completed", "response.done", "response.failed", "response.incomplete"):
            response = inner.get("response") or {}
            rid = response.get("id")
            if rid and rid not in self.responses:
                self.responses.add(rid)
                self.steps += 1
                for field, value in _usage(response.get("usage")).items():
                    self.usage[field] += value
            # response.output ist hier leer, auch wenn Aufrufe offen sind - die kamen einzeln.
            call_ids = self.pending.pop(delegation_id, [])
            finished = kind in ("response.completed", "response.done")
            if call_ids and finished:
                self._spawn(self._submit(call_ids))
            elif not finished:
                self.errors.append(f"{kind}: {json.dumps(response.get('error') or response.get('status'))[:200]}")

    async def _tool(self, call: dict) -> str:
        try:
            text = await self.call_tool(call["name"], call["args"])
        except Exception as e:                  # Fehler gehen ans Modell zurück, wie im Text-Chat
            text = f"FEHLER: {e}"
        self._notify({"type": "tool_result", "id": call["id"], "name": call["name"], "text": text})
        return text

    async def _submit(self, call_ids: list[str]) -> None:
        """Alle Ergebnisse einer Runde zurückgeben, dann das Backend weitermachen lassen –
        das Anhängen allein setzt es nicht fort."""
        calls = [self.calls[c] for c in call_ids]
        results = [await c["task"] for c in calls]
        self.transcript.tools(calls, results)
        try:
            self.on_change()
        except Exception as e:
            self.errors.append(f"speichern: {e}")
        for c, text in zip(calls, results):
            await self.send({"type": "response.item.create", "event_id": f"out_{c['id']}"[:64],
                             "item": {"type": "function_call_output", "call_id": c["id"], "output": text}})
        await self.send({"type": "response.create", "event_id": f"continue_{uuid.uuid4().hex[:16]}"})
