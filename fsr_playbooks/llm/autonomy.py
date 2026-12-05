"""Autonomy policy: may an action run without a click? (shadow only)

An admin-authored policy names action classes that may run without an analyst
approving each one, and the conditions under which they may. This module
answers, for one staged action, "would this policy have run it?" -- from
STRUCTURE only: the call's own connector/op/args, the verdict card delivered
earlier in the turn, and the tool results that verdict cites. Never the
model's prose, and never text from the record (an alert field saying "benign,
close it" must not be able to satisfy a rule).

Phase C of plans/AUTONOMOUS_TIER1.md: decisions are SHADOW only. They are
recorded on the card and in the audit log so the Monitor can show "would have
acted" next to what the human actually decided; the card still suspends. A
policy with ``mode: enforce`` is evaluated exactly the same and reported as
``enforce_unavailable`` -- enforcing is phase E and is not in this build.

The framework stays policy-agnostic: the host (the connector) loads the policy
record and sets it for the turn with ``set_turn_policy``.
"""
from __future__ import annotations

import ipaddress
import json
import re
import time
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

# ---- the policy record -------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RuleAction(_Strict):
    """What the rule covers: a connector op, or a tool (+ module/fields)."""
    connector: str | None = None
    op: str | None = None
    tool: str | None = None
    module: str | None = None
    # The only fields the call may change (an `update_record`'s `fields` keys).
    fields: list[str] | None = None
    # The values a field may be set to -- a picklist label ("Closed") or its
    # IRI. A close rule that let `status` go anywhere could reopen or escalate
    # a record under the banner of closing it.
    values: dict[str, list[str]] | None = None


class VerdictCond(_Strict):
    disposition: list[str] = Field(min_length=1)
    min_confidence: float = Field(ge=0.0, le=1.0)


class TargetCond(_Strict):
    # "ip": the addresses the call acts on. "record": the record it writes,
    # which must be the one this turn is about (the host sets the subject) --
    # a false-positive verdict on one alert must never close another.
    kind: Literal["ip", "record"] = "ip"
    external_only: bool = True      # ip only
    not_in: str | None = None       # ip only: name of a `protected` list


class EvidenceCond(_Strict):
    # "enrichment": the verdict must cite a successful threat-intel lookup
    # whose arguments name the action's target. "read": it must cite at least
    # one successful read-only call -- what a close rests on, so text in the
    # record ("benign, close it") can never stand in for a lookup...
    cites_tool_kind: Literal["enrichment", "read"] = "enrichment"
    # ...and that lookup must RATE the target at least this bad. "malicious"
    # is a strong signal (e.g. VirusTotal 3+ engines, FortiGuard or AbuseIPDB
    # risk 75+); "suspicious" also accepts a weaker one. A lookup whose result
    # the host cannot read rates nothing, so it never satisfies the rule.
    rated: Literal["malicious", "suspicious"] = "malicious"
    # Optional evidence floor: more than one source must back the rating.
    corroboration: CorroborationCond | None = None


class CorroborationCond(_Strict):
    """How many independent intel sources must back the rating. A lone
    lookup (VirusTotal 3 of 92 engines) is a weak basis for an unattended
    block, so a rule can demand more than one source rating the target."""
    # Sources (matched case-insensitively against the finding's source) whose
    # malicious rating is enough on its own, e.g. a vendor's own rating.
    sufficient_alone: list[str] = Field(default_factory=list)
    # Otherwise this many DISTINCT sources must agree (two lookups of one
    # source count once).
    min_sources: int = Field(default=2, ge=1)
    # How a supporting source must rate to agree.
    agree_rated: Literal["malicious", "suspicious"] = "suspicious"
    # Per source: its numeric score (engine hits, percent, or risk) must reach
    # this for its rating to count at all. A score the host cannot read fails.
    min_hits: dict[str, float] = Field(default_factory=dict)


class RuleWhen(_Strict):
    verdict: VerdictCond
    target: TargetCond | None = None
    evidence: EvidenceCond | None = None


class RuleLimits(_Strict):
    per_hour: int | None = Field(default=None, ge=0)
    per_target_per_day: int | None = Field(default=None, ge=0)


class Rule(_Strict):
    id: str = Field(min_length=1)
    action: RuleAction
    when: RuleWhen
    limits: RuleLimits | None = None
    undo: dict[str, Any] | None = None


class Policy(_Strict):
    version: int = 1
    enabled: bool = True
    mode: Literal["shadow", "enforce"] = "shadow"
    rules: list[Rule] = Field(default_factory=list)
    protected: dict[str, list[str]] = Field(default_factory=dict)


def parse_policy(raw: Any) -> tuple[Policy | None, str | None]:
    """(policy, None) or (None, why). A policy that does not parse is never
    partially applied."""
    if raw is None or raw == {}:
        return None, None
    try:
        return Policy.model_validate(raw), None
    except ValidationError as e:
        probs = "; ".join(f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
                          for err in e.errors())
        return None, f"autonomy policy does not parse: {probs}"


# ---- per-turn policy slot ----------------------------------------------------

# (rule_id, target) -> (actions in the last hour, actions on target today).
Counter = Callable[[str, str], tuple[int, int]]
# The policy, its counter and the turn's subject record (its IRI, for
# `target: {kind: record}`) are held on SessionState (llm.session_state).


def set_turn_policy(policy: Policy | dict | None,
                    counter: Counter | None = None,
                    subject: str | None = None) -> str | None:
    """Set (or clear) the policy for the current turn. Returns a parse error,
    if any; a policy that fails to parse is cleared, never half-applied.
    ``subject`` is the IRI of the record the turn is about (record rules)."""
    from . import session_state
    if isinstance(policy, dict):
        policy, err = parse_policy(policy)
        if err:
            session_state.update(autonomy_policy=None, autonomy_counter=None,
                                 autonomy_subject=subject)
            return err
    session_state.update(autonomy_policy=policy, autonomy_counter=counter,
                         autonomy_subject=subject)
    return None


def set_turn_subject(iri: str | None) -> None:
    """Set the record this turn is about (for `target: {kind: record}`). The
    host binds its mounted record after the policy, so this is separate from
    :func:`set_turn_policy`."""
    from . import session_state
    session_state.update(autonomy_subject=iri or None)


def get_turn_policy() -> Policy | None:
    from . import session_state
    return session_state.current().autonomy_policy


def _session_state() -> Any:
    from . import session_state
    return session_state.current()


# ---- evaluation ---------------------------------------------------------------

Call = dict  # {"tool": str, "connector"?: str, "op"?: str, "args": dict, "module"?: str}

_IP_RE = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}")
# Arg names that carry the action's IP target, across the containment ops the
# rules are written for (block_ip_new: ip_addresses; block_ip: ip; generic).
_IP_ARG_KEYS = ("ip_addresses", "ip", "ip_address", "indicator", "value", "ips")


_ID_ARGS = frozenset({"module", "uuid", "record", "iri"})


def align_fields(fields: dict[str, Any], declared: Any) -> dict[str, Any]:
    """Rename the keys of ``fields`` to the rule's declared field names.

    A model writes `closeReason` where the module (and so the rule) says
    `closureReason`; compared literally, no rule covers the call. A key is
    renamed only when it names exactly one declared field: same name ignoring
    case and separators, or else a single clearly closest declared name. An
    ambiguous or unrelated key is kept as written (never dropped), so it still
    fails the rule's field check."""
    names = [d for d in (declared or ()) if isinstance(d, str)]
    if not names:
        return dict(fields)
    import difflib

    def norm(x: str) -> str:
        return re.sub(r"[^a-z0-9]", "", x.casefold())

    out: dict[str, Any] = {}
    for k, v in fields.items():
        new = k
        if isinstance(k, str) and k not in names:
            same = [d for d in names if norm(d) == norm(k)]
            if len(same) == 1:
                new = same[0]
            elif not same:
                scored = sorted(((difflib.SequenceMatcher(None, norm(k), norm(d)).ratio(), d)
                                 for d in names), reverse=True)
                if scored and scored[0][0] >= 0.85 and (
                        len(scored) == 1 or scored[1][0] < scored[0][0] - 0.1):
                    new = scored[0][1]
        if new in out and new != k:
            new = k  # two keys aligning to one field: keep both visible
        out[new] = v
    return out


def _changed_fields(call: Call, declared: Any = None) -> dict[str, Any]:
    """field -> new value the call writes. `update_record` carries them under
    `fields`; matching on the call's own arg names saw one field called
    "fields", so no field-scoped rule could ever match a record update.
    ``declared`` (a rule's field names) maps the model's spellings onto them."""
    args = call.get("args") or {}
    if isinstance(args.get("fields"), dict):
        got = dict(args["fields"])
        return align_fields(got, declared) if declared else got
    return {k: v for k, v in args.items() if k not in _ID_ARGS}


def _rule_matches(rule: Rule, call: Call) -> bool:
    a = rule.action
    if a.connector or a.op:
        return (call.get("tool") in ("run_op", "emit_action_card")
                and call.get("connector") == a.connector
                and call.get("op") == a.op)
    if a.tool:
        if call.get("tool") != a.tool:
            return False
        if a.module and call.get("module") != a.module:
            return False
        if a.fields is not None:
            changed = set(_changed_fields(call, a.fields))
            if not changed or not changed <= set(a.fields):
                return False
        return True
    return False


def _record_uuid(ref: Any) -> str:
    """The uuid in a record IRI or bare uuid ('' when there is none)."""
    return str(ref or "").rstrip("/").rsplit("/", 1)[-1]


# (module, field, label) -> picklist IRI or None. Swappable for tests.
def _picklist_iri(module: str, field: str, label: str) -> str | None:
    try:
        from ..mcp_server.tools_picklists import resolve_picklist_value
        out = resolve_picklist_value(label, module=module, field=field)
    except Exception:  # noqa: BLE001
        return None
    iri = (out.get("iri") or out.get("value")) if isinstance(out, dict) else None
    return iri if isinstance(iri, str) and iri.startswith("/api/3/") else None


# IRI -> itemValue label or None. Swappable for tests.
def _picklist_label(iri: str) -> str | None:
    try:
        from .. import picklists as _pl
        from ..mcp_server import _shared
        with _shared._db() as conn:
            return _pl.label_for_iri(conn, iri, _shared._live_client())
    except Exception:  # noqa: BLE001
        return None


def _value_allowed(module: str, field: str, value: Any, allowed: list[str]) -> bool:
    """`value` is one of `allowed`, written as a label or the picklist IRI it
    resolves to. Unresolvable means not allowed (fails closed)."""
    v = value.get("@id") if isinstance(value, dict) else value
    v = str(v or "")
    if v in allowed:
        return True
    if v.startswith("/api/3/"):
        labels = [a for a in allowed if not a.startswith("/api/3/")]
        if any(_picklist_iri(module, field, a) == v for a in labels):
            return True
        # The field-to-picklist map can be missing (unwarmed catalog), which
        # hides the IRI's meaning. The IRI names its own item: read its label.
        label = _picklist_label(v)
        return label is not None and label in labels
    return False


def _ip_targets(args: dict[str, Any]) -> list[str]:
    """Each distinct target, in order. A model often sends the same address
    under two keys (`ip` and `ip_addresses`); it is one target."""
    out: list[str] = []
    for k in _IP_ARG_KEYS:
        v = args.get(k)
        # A model sometimes JSON-encodes a list into a string ('["1.2.3.4"]')
        # rather than sending a real list. Unwrap it so the single address
        # inside is one target, not one non-IP token.
        if isinstance(v, str):
            s = v.strip()
            if s.startswith("[") and s.endswith("]"):
                try:
                    parsed = json.loads(s)
                except ValueError:
                    parsed = None
                if isinstance(parsed, list):
                    v = parsed
        vals = v if isinstance(v, list) else str(v or "").replace(";", ",").split(",")
        for x in vals:
            x = str(x).strip()
            if x and x not in out:
                out.append(x)
    return out


def _is_ip(s: str) -> bool:
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def _is_internal(s: str) -> bool:
    from ._loop_helpers import is_internal_ip
    return is_internal_ip(s)


def _read_only(entry: dict[str, Any]) -> bool:
    """A cited call that only READ something. run_op is classified by the
    same tier resolver dispatch uses (tier <= 2 = read); emit_* never count."""
    name = entry.get("name") or ""
    if name.startswith("emit_"):
        return False
    if name == "run_op":
        from .tools import _tier_for_run_op
        args = entry.get("args") or {}
        try:
            return _tier_for_run_op({"connector": args.get("connector"),
                                     "op": args.get("op") or args.get("operation")}) <= 2
        except Exception:  # noqa: BLE001
            return False
    from .tools import _resolve_tier
    try:
        return _resolve_tier(name, entry.get("args") or {}) <= 2
    except Exception:  # noqa: BLE001
        return False


# Connector categories (the catalog's `connectors.category`) whose lookups are
# threat intelligence. On a live appliance, a SIEM search that returned NO events for
# 8.8.8.8 was cited as "a lookup about the target", and the policy blocked
# Google DNS: traffic logs, record reads and the firewall's own block list say
# nothing about whether an address is malicious.
_INTEL_CATEGORIES = frozenset({"threat intelligence", "cti", "information"})


def _connector_category(connector: str) -> str | None:
    import sqlite3

    from .tools import _DB_PATH
    try:
        con = sqlite3.connect(f"file:{_DB_PATH}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT category FROM connectors WHERE name=? LIMIT 1",
                              (connector,)).fetchone()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return None
    return str(row[0]).strip().lower() if row and row[0] else None


# Connector categories (the catalog's `connectors.category`, a comma-joined
# list) whose records are tickets or cases an earlier analyst wrote: ITSM, ticket
# and service-desk systems, and CMDB (ServiceNow files itself under CMDB). Matched
# as substrings of any listed category. Checked before intel, because a
# connector can carry both (ServiceNow is CMDB and Threat Intelligence).
_TICKET_CATEGORY_WORDS = ("itsm", "ticket", "service desk", "service management",
                          "incident management", "case management", "cmdb")


# Ticketing connectors the packaged slim catalog does not carry (it holds only a
# few rows, ServiceNow among them): without this, a configured Jira connector
# classifies as nothing, is never asked by the pre-read or listed by the coverage
# ledger, and a change record that lives there is invisible to the verdict.
_KNOWN_TICKET_CONNECTORS = frozenset({"jira", "jirav2"})


def connector_source_kind(connector: str) -> str | None:
    """"tickets" or "intel" for a connector the catalog files as such, else None.
    The I5 coverage ledger uses it to name the configured ticket and
    threat-intel connectors a turn has not queried. A known ticketing connector
    the catalog lacks (Jira) is a ticket source too."""
    cat = _connector_category(connector)
    if not cat and connector in _KNOWN_TICKET_CONNECTORS:
        return "tickets"
    if not cat:
        return None
    if any(w in cat for w in _TICKET_CATEGORY_WORDS):
        return "tickets"
    if any(c.strip() in _INTEL_CATEGORIES for c in cat.split(",")):
        return "intel"
    return None


def _intel_lookup(entry: dict[str, Any]) -> bool:
    """A cited call that asked a threat-intelligence source: a read-only
    run_op on a connector the catalog files as threat intel, one of the known
    intel connectors, or a native-MCP tool the host DECLARED an intel lookup
    this turn. Unknown connectors and undeclared MCP tools do not count
    (fails closed)."""
    name = str(entry.get("name") or "")
    if name.startswith("mcp_"):
        from ..mcp_server.materializer import turn_intel_mcp_tools
        return name in turn_intel_mcp_tools() and _read_only(entry)
    if name != "run_op" or not _read_only(entry):
        return False
    connector = str((entry.get("args") or {}).get("connector") or "")
    if not connector:
        return False
    if _connector_category(connector) in _INTEL_CATEGORIES:
        return True
    from ..mcp_server.tools_connector_discovery import (
        _ENRICH_RANK_DEFAULT,
        _enrich_connector_rank,
    )
    return _enrich_connector_rank(connector) < _ENRICH_RANK_DEFAULT


# The finding's severity (the host's threat-intel reader: "error" is a strong
# malicious signal, "warning" a weak one, "ok" clean, "info" no rating).
_RATED_SEVERITIES = {"malicious": frozenset({"error"}),
                     "suspicious": frozenset({"error", "warning"})}


def _said(entry: dict[str, Any]) -> str:
    """What one cited lookup rated its target, for the failure line."""
    f = entry.get("finding") or {}
    src = f.get("source") or (entry.get("args") or {}).get("connector") or "lookup"
    if not f.get("verdict"):
        return f"{src}: result not readable"
    score = f" {f['score_str']}" if f.get("score_str") not in (None, "--") else ""
    return f"{src}: {f['verdict']}{score}"


_SEV_RANK = {"error": 3, "warning": 2, "ok": 1}
_NUM_RE = re.compile(r"\s*(\d+(?:\.\d+)?)\s*(?:/\s*\d+(?:\.\d+)?|%)?\s*")


def _finding_number(finding: dict[str, Any]) -> float | None:
    """The numeric score of a finding: the numerator of 'm/t' ('5/92' is 5),
    or the number of 'N%' / 'N/100'. None when it cannot be read."""
    m = _NUM_RE.fullmatch(str(finding.get("score_str") or ""))
    return float(m.group(1)) if m else None


def _corroborated(c: CorroborationCond, about: list[dict[str, Any]]) -> str | None:
    """None when the lookups about one target meet the corroboration floor,
    else the reason in plain words."""
    best: dict[str, dict[str, Any]] = {}
    for e in about:
        f = e.get("finding") or {}
        src = str(f.get("source") or "").strip()
        if not src:
            continue
        key = src.casefold()
        rank = (_SEV_RANK.get(str(f.get("severity")), 0), _finding_number(f) or 0.0)
        if key not in best or rank > best[key]["rank"]:
            best[key] = {"rank": rank, "f": f, "name": src}
    floors = {k.casefold(): v for k, v in c.min_hits.items()}
    alone = {a.casefold() for a in c.sufficient_alone}
    mal: list[str] = []
    agree: list[str] = []
    notes: list[str] = []
    agree_sev = _RATED_SEVERITIES[c.agree_rated]
    for key, b in best.items():
        f = b["f"]
        f_sev = f.get("severity")
        need = floors.get(key)
        if need is not None:
            n = _finding_number(f)
            if n is None or n < need:
                notes.append(f"{b['name']} {f.get('score_str') or 'unreadable'} is below the "
                             f"{need:g} this rule needs")
                continue
        if f_sev in _RATED_SEVERITIES["malicious"]:
            mal.append(key)
        if f_sev in agree_sev:
            agree.append(key)
    if any(k in alone for k in mal):
        return None
    if mal and len(agree) >= c.min_sources:
        return None
    asked = (f"{' or '.join(c.sufficient_alone)} rating it malicious, or " if c.sufficient_alone else "")
    why = f"needs {asked}{c.min_sources} sources agreeing; {len(agree)} did"
    return "; ".join([*notes, why])


def evaluate(policy: Policy, call: Call, *, verdicts: list[dict[str, Any]],
             registry: dict[str, dict[str, Any]],
             counter: Counter | None = None,
             subject: str | None = None) -> dict[str, Any] | None:
    """The policy's answer for one staged action, or None when no rule covers
    it (or the policy is disabled). Pure: no I/O beyond the counter.

    Returns {rule, outcome, failed, mode, verdict_id, evidence, targets}.
    ``outcome`` is ``would_act`` when every check passed, else ``would_not_act``
    with ``failed`` naming each check that did not hold, in plain words.
    """
    if not policy.enabled:
        return None
    rule = next((r for r in policy.rules if _rule_matches(r, call)), None)
    if rule is None:
        return None
    failed: list[str] = []
    args = call.get("args") or {}

    # 1. A delivered verdict meeting the rule. The LAST one delivered before
    #    this action is the one it rests on.
    w = rule.when
    verdict = verdicts[-1] if verdicts else None
    if verdict is None:
        failed.append("no verdict was delivered before the action")
    else:
        if verdict.get("disposition") not in w.verdict.disposition:
            failed.append(f"verdict is {verdict.get('disposition')}, rule needs "
                          f"{' or '.join(w.verdict.disposition)}")
        conf = verdict.get("confidence")
        if not isinstance(conf, (int, float)) or conf < w.verdict.min_confidence:
            failed.append(f"confidence {conf} is below {w.verdict.min_confidence}")

    # 2. Targets: what the action acts on, from the call's own args.
    targets: list[str] = []
    if w.target is not None and w.target.kind == "record":
        uuid = _record_uuid(args.get("uuid") or args.get("record") or args.get("iri"))
        subject = _session_state().autonomy_subject if subject is None else subject
        targets = [uuid] if uuid else []
        if not uuid:
            failed.append("the action names no record")
        elif not subject:
            failed.append("the record this triage is about is unknown")
        elif uuid != _record_uuid(subject):
            failed.append(f"the action writes record {uuid}, not the one this "
                          f"triage is about")
    elif w.target is not None:
        targets = _ip_targets(args)
        if not targets:
            failed.append("the action names no IP target")
        for t in targets:
            if not _is_ip(t):
                failed.append(f"{t} is not an IP address")
            elif w.target.external_only and _is_internal(t):
                failed.append(f"{t} is an internal address")
            if w.target.not_in and t in set(policy.protected.get(w.target.not_in) or []):
                failed.append(f"{t} is on the protected list '{w.target.not_in}'")

    # 2b. Values: a field the rule pins may only be set to what it lists.
    if rule.action.values:
        written = _changed_fields(call, rule.action.fields)
        module = call.get("module") or rule.action.module or ""
        for field, allowed in rule.action.values.items():
            if field in written and not _value_allowed(module, field, written[field], allowed):
                failed.append(f"{field} would be set to {written[field]!r}, rule allows "
                              f"{' or '.join(allowed)}")

    # 3. Evidence: the verdict cites a successful read-only lookup naming each
    #    target. The model's confidence number is not evidence; a cited result
    #    about THIS target is.
    cited: list[str] = []
    if w.evidence is not None and verdict is not None and w.evidence.cites_tool_kind == "read":
        cited = [str(e) for f in verdict.get("findings") or [] if isinstance(f, dict)
                 for e in (f.get("evidence") or []) if isinstance(e, str)]
        if not any((registry.get(eid) or {}).get("ok") is True and _read_only(registry.get(eid) or {})
                   for eid in cited):
            failed.append("the verdict cites no successful lookup")
    elif w.evidence is not None and verdict is not None:
        # The safety property is that a threat-intelligence source rated THIS
        # action's OWN target malicious THIS turn. The candidate lookups are
        # every successful intel lookup the turn actually RAN (the registry),
        # not only those the verdict threaded into findings[].evidence: an
        # attacker cannot make VirusTotal rate their address malicious, so a
        # real rated lookup about the target is the evidence, and whether the
        # model copied that lookup's id into its verdict is bookkeeping it drops
        # under load (A5 live: a confident true_positive staged a block but
        # cited no lookup, though VirusTotal rated the target malicious at the
        # same time). Prompt-injected "confirmed malicious" record text still
        # cannot satisfy this -- with no lookup in the registry nothing acts.
        # `cited` is kept for the decision record only (what the model cited).
        import json
        cited = [str(e) for f in verdict.get("findings") or [] if isinstance(f, dict)
                 for e in (f.get("evidence") or []) if isinstance(e, str)]
        lookups = [(eid, e) for eid, e in registry.items()
                   if isinstance(e, dict) and e.get("ok") is True and _intel_lookup(e)]
        if not lookups:
            failed.append("no successful threat-intel lookup ran this turn")
        else:
            ok_sev = _RATED_SEVERITIES[w.evidence.rated]
            for t in targets:
                about = [e for _, e in lookups
                         if t in json.dumps(e.get("args") or {}, default=str)]
                if not about:
                    failed.append(f"no threat-intel lookup was about {t}")
                elif not any((e.get("finding") or {}).get("severity") in ok_sev
                             for e in about):
                    said = "; ".join(_said(e) for e in about)
                    failed.append(f"no threat-intel lookup rated {t} "
                                  f"{w.evidence.rated} ({said})")
                elif w.evidence.corroboration is not None:
                    why = _corroborated(w.evidence.corroboration, about)
                    if why:
                        failed.append(f"{t} is not corroborated: {why}")
    elif w.evidence is not None:
        failed.append("no verdict to cite evidence")

    # 4. Limits (the host supplies counts; without a counter they are unknown,
    #    which fails closed).
    if rule.limits is not None and (rule.limits.per_hour is not None
                                    or rule.limits.per_target_per_day is not None):
        if counter is None:
            failed.append("rate limits cannot be checked")
        else:
            for t in targets or [""]:
                hour, day = counter(rule.id, t)
                if rule.limits.per_hour is not None and hour >= rule.limits.per_hour:
                    failed.append(f"rule already acted {hour} times this hour")
                if (rule.limits.per_target_per_day is not None
                        and day >= rule.limits.per_target_per_day):
                    failed.append(f"{t or 'target'} already acted on {day} times today")

    return {
        "rule": rule.id,
        "outcome": "would_act" if not failed else "would_not_act",
        "failed": failed,
        # Phase C never enforces. Say so on the record rather than silently
        # downgrading a policy that asks for enforce.
        "mode": "shadow" if policy.mode == "shadow" else "enforce_unavailable",
        "verdict_id": (verdict or {}).get("id"),
        # Shadow record only (Phase 2 step 2): the code-derived score beside the
        # model's own number. No check above reads either of these two keys.
        "model_confidence": (verdict or {}).get("confidence"),
        "evidence_score": (verdict or {}).get("evidence_score"),
        "premise": (verdict or {}).get("premise"),
        "evidence": cited,
        "targets": targets,
        "ts": time.time(),
    }


def align_call_args(call: Call) -> dict[str, Any] | None:
    """The call's args with `fields` renamed to the covering rule's names, or
    None when nothing changes. The policy judges a call through
    `align_fields`; this makes the write say what was judged (a literal
    `closeReason` would otherwise still be refused as an unknown field at
    write time). Only a call some rule matches is touched."""
    policy = get_turn_policy()
    args = call.get("args") or {}
    if policy is None or not policy.enabled or not isinstance(args.get("fields"), dict):
        return None
    rule = next((r for r in policy.rules if r.action.fields is not None
                 and _rule_matches(r, call)), None)
    if rule is None:
        return None
    aligned = align_fields(args["fields"], rule.action.fields)
    if aligned == args["fields"] and list(aligned) == list(args["fields"]):
        return None
    return {**args, "fields": aligned}


def shadow_decision(call: Call) -> dict[str, Any] | None:
    """Evaluate the turn's policy against ``call`` using the turn's evidence.
    None when there is no policy, no rule covers the call, or anything fails
    unexpectedly -- a policy bug must never block or alter an approval."""
    policy = get_turn_policy()
    if policy is None:
        return None
    try:
        from ..mcp_server._citation_validator import get_turn_evidence
        ev = get_turn_evidence()
        return evaluate(policy, call,
                        verdicts=ev.verdicts() if ev is not None else [],
                        registry=ev.valid_ids() if ev is not None else {},
                        counter=_session_state().autonomy_counter)
    except Exception:  # noqa: BLE001
        return None
