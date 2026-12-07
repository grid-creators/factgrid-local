"""
Tests für das Sprechen über GPT-Live (chat/live.py und die Routen in chat/server.py): Aufbau
der Sitzung, Telefon-Helfer (Anrufernummer, Freigabe, Webhook-Signatur), die Mitschrift im
neutralen Format, das Sideband gegen einen nachgebauten Live-Server (Werkzeuge genau einmal,
Wiederholungen beim Anhängen, Usage je Antwort einmal) und die Endpunkte – ohne echte
API-Aufrufe.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "mcp"))
sys.path.insert(0, str(ROOT / "chat"))

SECRET = "whsec_" + base64.b64encode(b"factgrid-test-geheimnis-123").decode()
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
    "OPENAI_API_KEY": "", "DEEPSEEK_API_KEY": "sk-server-test", "ANTHROPIC_API_KEY": "",
    "OPENROUTER_API_KEY": "", "MW_DB_PASSWORD": "",
    "OPENAI_WEBHOOK_SECRET": SECRET, "FACTGRID_SIP_ALLOW": "*",
})

import live  # noqa: E402
import server  # noqa: E402

server.RUNS = Path(_TMP) / "runs"   # das Protokoll der Tests nicht nach eval/runs/ schreiben

TOOLS = [{"type": "function", "name": "search_entities", "description": "Sucht.",
          "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}]


class patched:
    """Attribute für die Dauer eines with-Blocks ersetzen (ohne pytest-Fixtures)."""
    def __init__(self, obj, **values):
        self.obj, self.values, self.old = obj, values, {}

    def __enter__(self):
        for k, v in self.values.items():
            self.old[k] = getattr(self.obj, k)
            setattr(self.obj, k, v)

    def __exit__(self, *exc):
        for k, v in self.old.items():
            setattr(self.obj, k, v)


def wait_for(cond, seconds=3.0):
    t0 = time.time()
    while time.time() - t0 < seconds:
        if cond():
            return True
        time.sleep(0.02)
    return False


# ---------------------------------------------------------------------------
# Sitzung
# ---------------------------------------------------------------------------
def test_session_config_for_browser_and_phone():
    s = live.session_config(system="SYSTEM", tools=TOOLS)
    assert "type" not in s and s["model"] == live.LIVE_MODEL == "gpt-live-1.1"
    assert s["audio"] == {"output": {"voice": "marin"}}            # kein Format: SDP/Trunk handeln es aus
    d = s["delegation"]
    assert d["type"] == "responses" and d["responses"]["model"] == "gpt-6-luna"
    assert d["responses"]["tools"] == TOOLS and d["responses"]["tool_choice"] == "auto"
    assert d["responses"]["instructions"].startswith("SYSTEM") and "vorgelesen" in d["responses"]["instructions"]
    assert "Delegate to the backend when:" in s["instructions"] and "web browser" in s["instructions"]
    tel = live.session_config(system="SYSTEM", tools=TOOLS, phone=True, sip=True)
    assert tel["type"] == "live" and "telephone" in tel["instructions"]
    # gpt-live-1 delegiert über sein Token statt über die Sätze (live-prompting)
    alt = live.session_config(system="S", tools=[], model="gpt-live-1")
    assert "<|SpawnThinking|>" in alt["instructions"] and "Delegate to the backend" not in alt["instructions"]


def test_server_builds_the_session_from_the_mcp_tools():
    with patched(server, MCP_TOOLS=[type("T", (), {"name": "sparql", "description": "x" * 900,
                                                   "inputSchema": {"type": "object"}})()]):
        tools = server._live_config()["delegation"]["responses"]["tools"]
    assert tools == [{"type": "function", "name": "sparql", "description": "x" * 600,
                      "parameters": {"type": "object"}}]


def test_session_ids_never_reach_a_path_unchecked():
    for bad in ["../x", "live_1/../../v1/files", "", "a" * 200, "live 1"]:
        try:
            live._session_path(bad, "accept")
        except live.LiveError:
            continue
        raise AssertionError(bad)
    assert live._session_path("live_Ab-1", "accept") == "/live/sessions/live_Ab-1/accept"


# ---------------------------------------------------------------------------
# Telefon-Helfer
# ---------------------------------------------------------------------------
def test_caller_number_and_allow_list():
    assert live.caller_number('"Max" <sip:+49301234567@trunk.example;user=phone>;tag=1') == "+49301234567"
    assert live.caller_number("sip:+14155550123@sip.example.com") == "+14155550123"
    assert live.caller_number("<tel:+49-30-1234>;tag=9") == "+49301234"   # Trennzeichen im tel-URI
    assert live.caller_number('"Anonymous" <sip:anonymous@anonymous.invalid>') == ""
    assert live.caller_number("") == ""
    assert live.caller_allowed("", "*") and live.caller_allowed("+4930", "*")
    assert live.caller_allowed("+4930123", "+4930123, +4940999")
    assert live.caller_allowed("+4930123", "+49*") and not live.caller_allowed("+4330123", "+49*")
    assert not live.caller_allowed("", "+49*")                 # unterdrückt + Liste = abgelehnt
    assert not live.caller_allowed("+4930123", "")
    hdrs = [{"name": "To", "value": "x"}, {"name": "from", "value": "sip:+491@t"}]
    assert live.sip_header(hdrs, "From") == "sip:+491@t" and live.sip_header(hdrs, "Call-ID") == ""


def sign(body: bytes, wid: str = "wh_1", ts: int | None = None) -> dict:
    ts = str(int(time.time()) if ts is None else ts)
    key = base64.b64decode(SECRET[len("whsec_"):])
    sig = base64.b64encode(hmac.new(key, f"{wid}.{ts}.{body.decode()}".encode(), hashlib.sha256).digest()).decode()
    return {"webhook-id": wid, "webhook-timestamp": ts, "webhook-signature": f"v1,{sig}",
            "content-type": "application/json"}


def test_webhook_signature():
    body = json.dumps({"type": "live.transport.incoming", "data": {}}).encode()
    assert live.verify_webhook(body, sign(body))["type"] == "live.transport.incoming"
    for headers in [sign(body + b" "), sign(body, ts=int(time.time()) - 3600),
                    {**sign(body), "webhook-signature": "v1,AAAA"}]:
        try:
            live.verify_webhook(body, headers)
        except Exception:
            continue
        raise AssertionError(headers)


# ---------------------------------------------------------------------------
# Mitschrift
# ---------------------------------------------------------------------------
def test_transcript_in_the_neutral_format():
    msgs: list = []
    t = live.Transcript(msgs)
    t.said("Hallo, hier ist FactGrid.")            # Begrüßung vor der ersten Frage: nicht speichern
    t.heard("Wer war ")
    t.heard(" Goethe?")
    t.said("Moment.")
    t.tools([{"id": "c1", "name": "search_entities", "args": {"query": "Goethe"}}], ["Q1\tGoethe"])
    t.said("Ein Dichter.")
    t.flush()
    assert [m["role"] for m in msgs] == ["user", "assistant", "assistant", "tool", "assistant"]
    assert msgs[0]["content"] == "Wer war Goethe?" and msgs[0]["voice"] is True
    assert msgs[1]["content"] == "Moment." and msgs[2]["tool_calls"][0]["name"] == "search_entities"
    assert msgs[3] == {"role": "tool", "id": "c1", "name": "search_entities", "content": "Q1\tGoethe"}
    assert msgs[4]["content"] == "Ein Dichter."
    # Gültig für jeden Anbieter: die Backends können den Verlauf übersetzen
    assert server.DeepSeekBackend.history(object.__new__(server.DeepSeekBackend), msgs)[1]["role"] == "user"
    # Werkzeuge, bevor die Frage transkribiert ist: Platzhalter statt eines Verlaufs ohne Frage
    leer: list = []
    live.Transcript(leer).tools([{"id": "c", "name": "n", "args": {}}], ["r"])
    assert leer[0]["role"] == "user"


# ---------------------------------------------------------------------------
# Sideband gegen einen nachgebauten Live-Server
# ---------------------------------------------------------------------------
def _ev(eid, kind, **kw):
    return {"type": kind, "event_id": eid, **kw}


def _backend(eid, inner):
    return {"type": "response.event", "event_id": eid, "delegation_id": "del_1", "event": inner}


def test_sideband_runs_each_tool_once_and_continues_the_backend():
    from websockets.asyncio.server import serve
    seen, got, tool_calls, notes, msgs = {}, [], [], [], []
    call = {"type": "response.output_item.done",
            "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1",
                     "name": "search_entities", "arguments": '{"query": "Goethe"}'}}
    done1 = {"type": "response.completed", "response": {"id": "resp_1", "output": [], "usage": {
        "input_tokens": 1000, "output_tokens": 50, "input_tokens_details": {"cached_tokens": 400}}}}
    first = [
        _ev("e1", "session.input_transcript.delta", delta="Wie viele Aussagen hat ", start_ms=0, end_ms=900),
        _ev("e2", "session.input_transcript.delta", delta="Goethe?"),
        _ev("e1", "session.input_transcript.delta", delta="Wie viele Aussagen hat "),   # Wiederholung
        _ev("e3", "session.output_transcript.delta", delta="Moment, ich schaue nach."),
        {"type": "session.output_audio.delta", "delta": "AAAA"},                         # Ton: übergehen
        _backend("e4", {"type": "response.created", "response": {"id": "resp_1"}}),
        _backend("e5", call), _backend("e5", call),                                       # doppelt
        _ev("e6", "session.usage.updated", usage={"seconds": 5}),
        _backend("e7", done1), _backend("e7", done1),
    ]

    async def fake_openai(ws):
        seen["path"], seen["auth"] = ws.request.path, ws.request.headers.get("Authorization")
        for ev in first:
            await ws.send(json.dumps(ev))
        async for raw in ws:
            msg = json.loads(raw)
            got.append(msg)
            if msg["type"] == "response.create":
                await ws.send(json.dumps(_backend("e8", {"type": "response.completed", "response": {
                    "id": "resp_2", "output": [], "usage": {"input_tokens": 800, "output_tokens": 30}}})))
                await ws.send(json.dumps(_ev("e9", "session.output_transcript.delta",
                                             delta="Goethe hat 42 Aussagen.")))
                await ws.send(json.dumps(_ev("e10", "session.usage.updated", usage={"seconds": 11})))
                await ws.send(json.dumps(_ev("e11", "session.closed", reason="close_requested",
                                             usage={"seconds": 12.5})))

    async def call_tool(name, args):
        tool_calls.append((name, args))
        await asyncio.sleep(0.05)
        return "Q1\tGoethe"

    async def main():
        async with serve(fake_openai, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            with patched(live, WS_BASE=f"ws://127.0.0.1:{port}/v1"):
                sb = live.Sideband("sk-test", "live_abc", call_tool=call_tool,
                                   transcript=live.Transcript(msgs), notify=notes.append)
                await asyncio.wait_for(sb.run(), timeout=10)
                return sb

    sb = asyncio.run(main())
    assert seen == {"path": "/v1/live/sessions/live_abc/attach", "auth": "Bearer sk-test"}
    assert tool_calls == [("search_entities", {"query": "Goethe"})]            # genau einmal
    assert got == [
        {"type": "response.item.create", "event_id": "out_call_1",
         "item": {"type": "function_call_output", "call_id": "call_1", "output": "Q1\tGoethe"}},
        {"type": "response.create", "event_id": got[1]["event_id"]},
    ]
    assert sb.usage == {"input": 1800, "cached": 400, "cache_write": 0, "output": 80} and sb.steps == 2
    assert sb.voice_seconds == 12.5 and sb.reason == "close_requested" and sb.tool_calls == 1
    assert [n["type"] for n in notes] == ["attached", "tool_call", "tool_result"]
    assert [(m["role"], m.get("content", "")[:20]) for m in msgs] == [
        ("user", "Wie viele Aussagen h"), ("assistant", "Moment, ich schaue n"),
        ("assistant", ""), ("tool", "Q1\tGoethe"), ("assistant", "Goethe hat 42 Aussag")]



def test_sideband_submits_open_calls_when_the_backend_asks_for_them():
    """Kommt das Ende einer Runde nicht an, meldet das Backend tool_outputs_required - dann
    das Offene zurückgeben, statt die Sitzung hängen zu lassen. response.done zählt wie completed."""
    sent = []

    async def main():
        async def call_tool(name, args):
            return "ok"
        sb = live.Sideband("sk", "live_y", call_tool=call_tool, transcript=live.Transcript([]))

        async def send(ev):
            sent.append(ev)
            return True
        sb.send = send
        await sb.handle(_backend("x1", {"type": "response.output_item.done", "item": {
            "type": "function_call", "call_id": "c1", "name": "sparql", "arguments": "{}"}}))
        await sb.handle(_ev("x2", "error", error={"code": "tool_outputs_required", "message": "…"}))
        await asyncio.sleep(0.05)
        await sb.handle(_backend("x3", {"type": "response.output_item.done", "item": {
            "type": "function_call", "call_id": "c2", "name": "sparql", "arguments": "{}"}}))
        await sb.handle(_backend("x4", {"type": "response.done", "response": {"id": "r2"}}))
        await asyncio.sleep(0.05)
        return sb

    sb = asyncio.run(main())
    assert [e["type"] for e in sent] == ["response.item.create", "response.create"] * 2
    assert [e["item"]["call_id"] for e in sent if "item" in e] == ["c1", "c2"]
    assert sb.errors and sb.errors[0].startswith("tool_outputs_required")

def test_sideband_closes_at_the_time_limit():
    sent = []

    async def main():
        sb = live.Sideband("sk", "live_x", call_tool=None, transcript=live.Transcript([]), max_seconds=0)

        async def send(ev):
            sent.append(ev)
            return True
        sb.send = send
        await sb._deadline()
        return sb

    sb = asyncio.run(main())
    assert sent == [{"type": "session.close"}] and sb.reason == "max_seconds"


# ---------------------------------------------------------------------------
# Endpunkte
# ---------------------------------------------------------------------------
def _fake_run(events):
    async def run(self):
        self._notify({"type": "attached"})
        for ev in events:
            await self.handle(ev)
        self.transcript.flush()
        self.done.set()
    return run


def test_browser_session_endpoint_saves_the_conversation_and_the_usage():
    from fastapi.testclient import TestClient
    created = []

    async def create_webrtc(key, session, sdp):
        created.append((key, session, sdp))
        return "live_web1", "v=0\r\nantwort"

    events = [_ev("a", "session.input_transcript.delta", delta="Wer war Goethe?"),
              _ev("b", "session.output_transcript.delta", delta="Ein Dichter."),
              _ev("c", "session.closed", reason="close_requested", usage={"seconds": 7})]
    with TestClient(server.app) as c:
        # ohne OpenAI-Schlüssel: kein Knopf, klare Meldung
        info = c.get("/api/models").json()["live"]
        assert info["available"] is False and "OpenAI-Schlüssel" in info["why"]
        r = c.post("/api/live/session", json={"sdp": "v=0\r\n", "session": "x"})
        assert r.status_code == 400 and "OpenAI-Schlüssel" in r.json()["error"]

        server.set_user_key("_offen", "sk-profil", "openai")
        try:
            info = c.get("/api/models").json()["live"]
            assert info == {"available": True, "model": "gpt-live-1.1", "backend": "gpt-6-luna",
                            "max_seconds": live.MAX_SECONDS}
            assert c.post("/api/live/session", json={"sdp": "kein sdp"}).status_code == 400
            # ein Gespräch mit Inhalt wird nicht fortgesetzt: Sprechen beginnt ein eigenes
            alt = "aaaaaaaa-0000-4000-8000-000000000001"
            server.get_chat("_offen", alt, create=True)["messages"].append({"role": "user", "content": "alt"})
            with patched(live, create_webrtc=create_webrtc), patched(live.Sideband, run=_fake_run(events)):
                r = c.post("/api/live/session", json={"sdp": "v=0\r\nangebot", "session": alt})
                assert r.status_code == 200, r.text
                d = r.json()
                assert d["sdp"] == "v=0\r\nantwort" and d["id"] == "live_web1" and d["chat"] != alt
                assert wait_for(lambda: "live_web1" not in server.LIVE)
            key, session, sdp = created[0]
            assert key == "sk-profil" and sdp == "v=0\r\nangebot" and session["model"] == "gpt-live-1.1"
            hist = c.get("/api/history", params={"session": d["chat"]}).json()
            assert [(m["role"], m["content"]) for m in hist["history"]] == [
                ("user", "Wer war Goethe?"), ("assistant", "Ein Dichter.")]
            meta = next(x for x in c.get("/api/chats").json()["chats"] if x["id"] == d["chat"])
            assert meta["voice"] == "browser" and meta["title"] == "Wer war Goethe?"
            line = json.loads(Path(os.environ["FACTGRID_CHAT_USAGE"]).read_text().splitlines()[-1])
            assert line["model"] == "openai/gpt-live-1.1" and line["voice_seconds"] == 7
            assert line["transport"] == "browser" and line["key"] == "profil"
            assert line["backend"] == "openai/gpt-6-luna" and line["chat"] == d["chat"]
            # vorbei: Ende und Ereignisse melden das ruhig
            assert c.post("/api/live/end", json={"id": "live_web1"}).json()["running"] is False
            assert c.get("/api/live/events", params={"id": "live_web1"}).status_code == 404
        finally:
            server.clear_user_key("_offen", "openai")


def test_sip_webhook_accepts_rejects_and_ignores():
    from fastapi.testclient import TestClient
    accepted, rejected = [], []

    async def accept_sip(key, sid, session):
        accepted.append((key, sid, session))

    async def reject_sip(key, sid, status=486):
        rejected.append((sid, status))

    def incoming(sid, caller, wid):
        body = json.dumps({"object": "event", "id": "evt_" + wid, "type": "live.transport.incoming",
                           "created_at": int(time.time()), "data": {
                               "type": "sip", "session_id": sid,
                               "sip_headers": [{"name": "From", "value": f"sip:{caller}@trunk.example"},
                                               {"name": "To", "value": "sip:+4930999@trunk.example"}]}}).encode()
        return body, sign(body, wid)

    calls = [_ev("s1", "session.input_transcript.delta", delta="Wer war Schiller?"),
             _ev("s2", "session.closed", reason="remote_hangup", usage={"seconds": 30})]
    with TestClient(server.app) as c:
        body, headers = incoming("live_tel1", "+4930123", "wh_a")
        # ohne Server-Schlüssel ist das Telefon aus
        assert c.post("/api/live/sip", content=body, headers=headers).status_code == 404
        os.environ["OPENAI_API_KEY"] = "sk-server"
        try:
            with patched(live, accept_sip=accept_sip, reject_sip=reject_sip, SIP_ALLOW="+4930*"), \
                    patched(live.Sideband, run=_fake_run(calls)):
                bad = dict(headers, **{"webhook-signature": "v1,AAAA"})
                assert c.post("/api/live/sip", content=body, headers=bad).status_code == 400
                r = c.post("/api/live/sip", content=body, headers=headers).json()
                assert r["action"] == "accept"
                assert c.post("/api/live/sip", content=body, headers=headers).json()["duplicate"] is True
                assert wait_for(lambda: accepted and "live_tel1" not in server.LIVE)
                key, sid, session = accepted[0]
                assert key == "sk-server" and sid == "live_tel1" and session["type"] == "live"
                assert "telephone" in session["instructions"]
                assert session["delegation"]["responses"]["tools"]       # Werkzeuge auch am Telefon
                # Nummer nicht freigegeben → 403
                body2, headers2 = incoming("live_tel2", "+4140555", "wh_b")
                assert c.post("/api/live/sip", content=body2, headers=headers2).json()["action"] == "reject"
                assert wait_for(lambda: ("live_tel2", 403) in rejected)
                # alle Leitungen belegt → 486
                with patched(live, SIP_MAX_CALLS=0):
                    body3, headers3 = incoming("live_tel3", "+4930777", "wh_c")
                    assert c.post("/api/live/sip", content=body3, headers=headers3).json()["action"] == "busy"
                    assert wait_for(lambda: ("live_tel3", 486) in rejected)
                # andere Ereignisse: quittieren, nichts tun
                other = json.dumps({"type": "response.completed", "data": {}}).encode()
                assert c.post("/api/live/sip", content=other, headers=sign(other, "wh_d")).json()["ignored"]
            # das Gespräch gehört dem Telefon-Konto, mit Nummer, ohne Nummer in der Buchhaltung
            tel = server.list_chats(server.PHONE_USER)
            assert len(tel) == 1 and tel[0]["voice"] == "sip"
            chat = server.get_chat(server.PHONE_USER, tel[0]["id"])
            assert chat["caller"] == "+4930123" and chat["messages"][0]["content"] == "Wer war Schiller?"
            line = json.loads(Path(os.environ["FACTGRID_CHAT_USAGE"]).read_text().splitlines()[-1])
            assert line["user"] == "_telefon" and line["key"] == "server" and line["transport"] == "sip"
            assert line["voice_seconds"] == 30 and "+4930123" not in json.dumps(line)
        finally:
            os.environ["OPENAI_API_KEY"] = ""


def test_sip_webhook_is_open_but_the_rest_is_not():
    assert "/api/live/sip" in server.OPEN_PATHS
    assert not {"/api/live/session", "/api/live/end", "/api/live/events"} & server.OPEN_PATHS


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
