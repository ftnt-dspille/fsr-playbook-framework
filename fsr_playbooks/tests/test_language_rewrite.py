"""A turn that declared a non-English reply language has its narration judged:
English notes between tool calls are rewritten into the analyst's language, a
note already in it passes untouched, and English turns pay nothing."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

from test_openai_build_progress_forced import (
    _delta_chunk,
    _FakeStream,
    _tc,
    _usage_chunk,
)
from test_verdict_forced_on_full_surface import _TOOLS as _SURFACE
from test_verdict_forced_on_full_surface import _drain, _prose

from fsr_playbooks.llm import ask_scope, language_rewrite, tools
from fsr_playbooks.llm.openai_provider import OpenAIProvider
from fsr_playbooks.llm.provider import Message, TextEvent

_ENGLISH_NOTE = "I found one prior case for this host and will check its source."
_FRENCH_NOTE = "J'ai trouve un cas precedent pour cet hote, je verifie sa source."


def _narrated_call(note):
    return [_delta_chunk(content=note),
            _delta_chunk(tool_calls=[_tc(index=0, id="c1", name="get_record",
                                         args=json.dumps({"record": "1"}))]),
            _delta_chunk(finish="tool_calls"), _usage_chunk()]


def _text(txt):
    return [_delta_chunk(content=txt), _delta_chunk(finish="stop"), _usage_chunk()]


def _drive(language, rounds):
    streams = [_FakeStream(r) for r in rounds]
    sent: list[list] = []

    async def _create(*_a, **kw):
        sent.append(kw["messages"])
        return streams.pop(0)

    client = MagicMock()
    client.chat = MagicMock()
    client.chat.completions = MagicMock(create=AsyncMock(side_effect=_create))
    p = OpenAIProvider(model="gpt-5.4-mini", base_url="http://x/v1", api_key="x",
                       client=client)
    token = ask_scope.bind_scope("lookup", language)
    try:
        with patch("fsr_playbooks.llm.agent_loop.dispatch",
                   MagicMock(side_effect=lambda n, a, **k: tools.turn_refusal(n, a)
                             or {"ok": True})), \
             patch("fsr_playbooks.llm.agent_loop._tier_for", return_value=0):
            events = asyncio.run(_drain(p.stream(
                system="s", messages=[Message(role="user", content="Analyse cette alerte")],
                tools=_SURFACE, tags={})))
    finally:
        ask_scope.reset_scope(token)
    said = "".join(e.text for e in events if isinstance(e, TextEvent))
    return said, sent


def test_an_english_note_in_a_french_turn_is_rewritten():
    said, sent = _drive("French", [_narrated_call(_ENGLISH_NOTE),
                                   _text(_FRENCH_NOTE),     # the judge's rewrite
                                   _prose(), _text("KEEP")])
    assert _ENGLISH_NOTE not in said and _FRENCH_NOTE in said
    assert len(sent) == 4   # round, repair, final round, repair
    assert "French" in json.dumps(sent[1])


def test_a_note_the_model_keeps_passes_untouched():
    said, _ = _drive("French", [_narrated_call(_FRENCH_NOTE), _text("KEEP"), _prose(), _text("KEEP")])
    assert _FRENCH_NOTE in said


def test_an_english_turn_makes_no_extra_call():
    said, sent = _drive("English", [_narrated_call(_ENGLISH_NOTE), _prose()])
    assert _ENGLISH_NOTE in said and len(sent) == 2


def test_an_undeclared_language_makes_no_extra_call():
    said, sent = _drive(None, [_narrated_call(_ENGLISH_NOTE), _prose()])
    assert _ENGLISH_NOTE in said and len(sent) == 2


def test_a_failed_repair_call_delivers_the_note_unchanged():
    streams = [_FakeStream(_narrated_call(_ENGLISH_NOTE)), RuntimeError("down"),
               _FakeStream(_prose()), RuntimeError("down")]

    async def _create(*_a, **_k):
        s = streams.pop(0)
        if isinstance(s, Exception):
            raise s
        return s
    client = MagicMock()
    client.chat = MagicMock()
    client.chat.completions = MagicMock(create=AsyncMock(side_effect=_create))
    p = OpenAIProvider(model="m", base_url="http://x/v1", api_key="x", client=client)
    token = ask_scope.bind_scope("lookup", "French")
    try:
        with patch("fsr_playbooks.llm.agent_loop.dispatch",
                   MagicMock(return_value={"ok": True})), \
             patch("fsr_playbooks.llm.agent_loop._tier_for", return_value=0):
            events = asyncio.run(_drain(p.stream(
                system="s", messages=[Message(role="user", content="x")],
                tools=_SURFACE, tags={})))
    finally:
        ask_scope.reset_scope(token)
    assert _ENGLISH_NOTE in "".join(e.text for e in events if isinstance(e, TextEvent))


def test_the_declaration_carries_the_language_and_the_parse_reads_it():
    assert ask_scope._parse_language('{"scope": "investigate", "reason": "x", '
                                     '"language": "French"}') == "French"
    assert ask_scope._parse_language("investigate") is None
    assert language_rewrite.needs_repair("French")
    assert not language_rewrite.needs_repair("English")
    assert not language_rewrite.needs_repair(None)


def test_keep_and_empty_replies_return_the_original():
    assert language_rewrite.parse_rewrite("KEEP", "note") == "note"
    assert language_rewrite.parse_rewrite(" keep. ", "note") == "note"
    assert language_rewrite.parse_rewrite("", "note") == "note"
    assert language_rewrite.parse_rewrite("Une note", "note") == "Une note"


def test_the_repair_call_leaves_the_outer_turn_state_alone():
    """The check is a provider turn of its own; whatever it binds (its own
    evidence ledger, scope) must not replace the outer turn's."""
    from fsr_playbooks.llm import session_state

    class _Nested:
        async def stream(self, **_kw):
            session_state.update(ask_scope="answer")
            yield TextEvent(text="Une note")

    async def _go():
        token = ask_scope.bind_scope("lookup", "French")
        try:
            out = await language_rewrite.rewrite_text(_Nested(), "A note", "French")
            st = session_state.current()
            return out, st.ask_scope, st.reply_language, None
        finally:
            ask_scope.reset_scope(token)

    out, scope, lang, ask = asyncio.run(_go())
    assert out == "Une note"
    assert (scope, lang) == ("lookup", "French")
