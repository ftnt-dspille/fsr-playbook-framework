"""Reply-language repair -- the model judges and rewrites off-language narration.

A turn declares its reply language once (`ask_scope.declare_scope` returns it
with the scope). When that language is not English, each text round of the turn
is held until the round ends and one cheap no-tools call judges it: a note
already in the declared language comes back as KEEP, anything else comes back
rewritten in that language. No word lists or language detection live here: the
model both declares the language and judges each note. When the call fails, the
note goes out unchanged.
"""
from __future__ import annotations

import asyncio
from typing import Any

KEEP = "KEEP"

REWRITE_SYSTEM = (
    "You check the language of one note written by a security operations "
    "assistant for an analyst. The note must be in {language}, the language "
    "the analyst wrote in. Quoted values, ids, field names, URLs and code may "
    "stay as they are. If every sentence of the note is already in {language}, "
    "reply with exactly KEEP. If any sentence is in another language, reply "
    "with the whole note rewritten in {language}: same meaning, same facts, "
    "same markdown, same order, nothing added or dropped, no preface.")


def rewrite_messages(text: str, language: str, ask: str = "") -> tuple[str, str]:
    said = f'The analyst wrote: "{ask[:160]}"\n\n' if ask else ""
    return (REWRITE_SYSTEM.format(language=language),
            f"{said}Note to check:\n\n{text}")


def parse_rewrite(reply: str, original: str) -> str:
    """The text to deliver: the original on KEEP, an empty reply or a reply
    that is only the verdict word; otherwise the rewrite."""
    out = (reply or "").strip()
    if not out or out.strip(".\"' *").upper() == KEEP:
        return original
    return out


async def rewrite_via(client: Any, model: str, text: str, language: str,
                      ask: str = "") -> str:
    """Experiment helper: the same judge over a raw OpenAI client."""
    system, user = rewrite_messages(text, language, ask)
    try:
        r = await client.chat.completions.create(
            model=model, max_tokens=1200,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}])
        return parse_rewrite(r.choices[0].message.content or "", text)
    except Exception:  # noqa: BLE001
        return text


def needs_repair(language: str | None) -> bool:
    """Whether a turn that declared `language` gets its notes judged. The model
    named the language; English needs no repair because the instructions and
    tool output are English already."""
    return bool(language) and language.strip().lower() not in ("english", "en")


async def rewrite_text(provider: Any, text: str, language: str, ask: str = "",
                       *, timeout: float = 25.0) -> str:
    """`text` in `language`: unchanged when the model judges it already is, or
    when the call fails (a note is never lost to the repair)."""
    from . import session_state
    from .provider import Message, TextEvent
    system, user = rewrite_messages(text, language, ask)

    async def _go() -> str:
        # The check is itself a provider turn: it must not be repaired in turn,
        # and it must not touch the outer turn's state (its evidence ledger
        # above all), so it runs as its own task on a copy of the context.
        session_state.update(reply_language=None)
        said = ""
        async for ev in provider.stream(
                system=system, messages=[Message(role="user", content=user)],
                tools=[], tags={"intent": "language_rewrite"}, max_tool_turns=1):
            if isinstance(ev, TextEvent):
                said += ev.text
        return said

    try:
        return parse_rewrite(
            await asyncio.wait_for(asyncio.create_task(_go()), timeout), text)
    except Exception:  # noqa: BLE001
        return text
