"""MCP tools: Tools Discovery"""
from __future__ import annotations

import difflib
import json
import os
import re
import sqlite3
import sys
from typing import Any

from fsr_playbooks.llm.tool_result import no_fsr_partial

from ..op_param_notes import annotate as annotate_params
from ..op_param_notes import note_for
from . import _shared
from ._shared import (
    REPO_ROOT,
    _db,
    _err,
    _rows,
    _verifications_for,
    catalog_override,
    mcp,
)

# Import DB_PATH for local use
DB_PATH = _shared.DB_PATH

# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def get_step_arg_schema(step_type: str) -> dict[str, Any]:
    """JSON Schema for a step type's `arguments`, for pre-compile validation.

    Returns `{step_type, json_schema}` when the type is modeled (coverage grows
    over time as Phase 2 lands more step models; the live set is always returned
    in `modeled_types`), else
    `{step_type, json_schema: null, modeled: false, note, modeled_types}` so the
    caller can tell "not modeled yet" from an empty schema and discover what IS
    available.
    """
    from ..compiler.typed_args.schema import (
        emit_step_arg_schema,
        list_modeled_step_types,
    )

    schema = emit_step_arg_schema(step_type)
    if schema is None:
        return {
            "step_type": step_type,
            "json_schema": None,
            "modeled": False,
            "note": f"{step_type!r} has no typed-args model yet; arguments are "
                    "validated imperatively at compile time.",
            "modeled_types": list_modeled_step_types(),
        }
    return {"step_type": step_type, "json_schema": schema, "modeled": True}


def _connector_config_required(config_schema_json: Any) -> bool:
    """Does this connector need a saved configuration to run its ops?

    False for a config-LESS connector (utilities like cyops_utilities), whose
    ops execute with `config: ''`. Derived from the connector's config schema:
    an absent/empty schema, or one with no `fields`, means no config is needed.
    """
    if not config_schema_json:
        return False
    try:
        schema = json.loads(config_schema_json) if isinstance(config_schema_json, str) \
            else config_schema_json
    except Exception:  # noqa: BLE001
        return False
    if not schema:
        return False
    if isinstance(schema, dict):
        # FSR config schemas are `{"fields": [...]}`. `{}` or `{"fields": []}`
        # → nothing to configure.
        return bool(schema.get("fields"))
    if isinstance(schema, list):
        return bool(schema)
    return False


def _blob_is_schema(blob: Any) -> bool:
    """Is this catalog column a config SCHEMA ({fields: [...]}) rather than
    empty or a list (a box-warmed row's saved configurations)?"""
    if isinstance(blob, dict):
        return True
    if not isinstance(blob, str) or not blob:
        return False
    try:
        return isinstance(json.loads(blob), dict)
    except (TypeError, ValueError):
        return False


def _plausible_name_matches(q: str, all_names: list[str],
                            n: int = 3) -> list[str]:
    """Catalog names close enough to ``q`` to be worth showing as a TYPO guess.

    A near-match suggestion is only useful if it might genuinely be the same
    thing spelled differently. Plain edit distance is not that test: at the old
    cutoff (0.45) "siem" scored against "smtp"/"imap" and "crowdstrike" against
    "cyops_utilities", and the tool presented those as "did you mean…?". The
    model relayed them to the analyst as real findings -- a wrong answer is far
    more expensive here than no answer, because it sends the whole turn down a
    false path (seen live).

    So require actual lexical evidence, not just a ratio:

      * substring containment either way (>= 4 chars), or
      * a shared prefix that is both >= 4 chars AND >= 70% of the LONGER of
        the two, or
      * a high difflib ratio (>= 0.85) against the name or one of its tokens.

    The prefix rule needs that 70% floor because a whole vendor family shares a
    stem: "fortianalyzer" and "fortigate-cloud" share "forti", which on a bare
    >=4 test made every Fortinet connector a near match for every other one.
    Measuring against the LONGER string additionally stops a short token from
    being easy to match -- "fortianalyzer" vs the token "fortiai" shares 6 chars,
    which is 86% of "fortiai" but only 46% of the query, and they are unrelated
    products. Real typos (fortgate → fortigate-firewall) still land via ratio.

    The ratio floor is 0.85 rather than a conventional ~0.7 for the same
    reason: a shared vendor stem alone drags unrelated names up. "fortianalyzer"
    vs "fortimanager" and "fortiedr" vs "fortiai" both score ~0.72-0.80 while
    being entirely different products, so anything under 0.85 reintroduces
    exactly the confident-wrong-suggestion failure this function exists to
    prevent. Genuine typos score far higher (fortgate/fortigate = 0.94).

    Vendor-prefixed catalog names ("fortinet-fortianalyzer") are why tokens are
    compared as well as whole names: the analyst types the product, not the
    packaging.
    """
    ql = (q or "").strip().lower()
    if len(ql) < 3:
        return []
    scored: list[tuple[float, str]] = []
    for name in all_names:
        nl = name.lower()
        parts = [nl] + [p for p in re.split(r"[-_]", nl) if p]
        best = 0.0
        for p in parts:
            if len(ql) >= 4 and len(p) >= 4:
                if ql in p or p in ql:
                    best = max(best, 0.95)
                    continue
                common = len(os.path.commonprefix([ql, p]))
                if common >= 4 and common >= 0.7 * max(len(ql), len(p)):
                    best = max(best, 0.85)
                    continue
            r = difflib.SequenceMatcher(None, ql, p).ratio()
            if r >= 0.85:
                best = max(best, r)
        if best:
            scored.append((best, name))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [name for _, name in scored[:n]]


@mcp.tool()
def find_connector(q: str, limit: int = 15,
                   verbose: bool = False,
                   db_path: str | None = None) -> dict[str, Any]:
    """STEP 1 of building a connector step: find which connector handles a
    vendor or capability, by name, label, category, or description. Returns
    terse matches (name/label/category); pass verbose=True for descriptions,
    and expect a `suggestion` instead of silence on zero hits. This only
    tells you a connector EXISTS in the catalog -- it does not mean it is
    installed or configured on this instance. Follow with find_operation to
    pick the op, and list_configured_connectors before committing to one in
    a playbook.

    Default response is terse (name/label/category only) to keep tool
    cost down. Pass `verbose=True` for full descriptions.

    Returns `{matches, suggestion?}`. When the query has zero hits we
    suggest a near-match instead of leaving the agent guessing.

    `db_path` (optional): search a specific catalog (e.g. a pyfsr warmed cache)
    instead of the packaged slim one.
    """
    if db_path is not None:
        with catalog_override(db_path):
            return find_connector(q, limit, verbose, db_path=None)
    with _db() as conn:
        # `config_schema_json` is fetched internally (never returned raw) so we
        # can tell the agent whether the connector needs a configuration. A
        # config-LESS connector (utilities like cyops_utilities) never appears in
        # `list_configured_connectors`, and the build model has read that absence
        # as "connector unavailable" and bailed to a skeleton (S3 run-3). The
        # `config_required` flag + guidance stops that: a config-less op runs with
        # `config: ''`, no configuration needed.
        cols = ("name, label, category, description, config_schema_json, version"
                if verbose else "name, label, category, config_schema_json, version")
        rows = _rows(
            conn,
            f"""SELECT {cols}
               FROM connectors
               WHERE name   LIKE '%' || ? || '%'
                  OR label  LIKE '%' || ? || '%'
                  OR category LIKE '%' || ? || '%'
                  OR description LIKE '%' || ? || '%'
               ORDER BY
                 (name LIKE ? || '%') DESC,
                 name
               LIMIT ?""",
            (q, q, q, q, q, limit),
        )
        # Broaden word-by-word and UNION with the whole-phrase hits.
        #
        # Two defects this replaces, both live-caught by the S3 eval against a
        # real appliance (the ask named "FortiSOAR Utilities"; the right answer
        # is `cyops_utilities`, whose label is exactly "Utilities"):
        #
        #  1. Broadening searched `words[0]` ONLY. "FortiSOAR Utilities" got zero
        #     whole-phrase hits, broadened on "FortiSOAR" alone, and returned
        #     `fortisoar-ml-engine` -- a confident WRONG match. The word that
        #     would have found the right connector was never searched. The model
        #     then correctly reported "only FortiSOAR ML Engine is found
        #     similarly named" and declined to author: a right answer to a wrong
        #     tool result. S3 scored 0/5.
        #  2. Broadening ran only `if not rows`, so a single spurious
        #     whole-phrase hit SUPPRESSED it entirely. One bad hit was worse
        #     than no hits.
        #
        # So: always broaden, and merge. Whole-phrase matches keep their rank
        # (they are the stronger signal); word matches append, deduped by name.
        # Multi-word queries are the human default ("FortiSOAR Utilities",
        # "Convert String Time to Minutes") -- every word gets a look.
        words = [w for w in q.split() if len(w) > 2]  # skip "to"/"of"/"a" noise
        if words:
            seen = {r["name"] for r in rows}
            for w in words:
                if len(rows) >= limit:
                    break
                for r in _rows(
                    conn,
                    f"""SELECT {cols}
                       FROM connectors
                       WHERE name LIKE '%'||?||'%' OR label LIKE '%'||?||'%'
                       ORDER BY name LIMIT ?""",
                    (w, w, limit),
                ):
                    if len(rows) >= limit:
                        break
                    if r["name"] not in seen:
                        seen.add(r["name"])
                        rows.append(r)
        # Derive config_required from the (internal) schema blob, then drop the
        # blob so it never bloats the tool result.
        # A box-warmed row may not hold a schema at all (empty, or the saved
        # configurations an older warm stored there): ask the box for the
        # schema then, the same rule the offer's setup notice uses. Treating
        # those rows as config-less told the model to author `config: ''` for
        # connectors that need a configuration.
        from .tools_emit import _config_required_from
        config_less: list[str] = []
        for r in rows:
            blob = r.pop("config_schema_json", None)
            version = r.pop("version", None) or ""
            if _blob_is_schema(blob):
                required = _connector_config_required(blob)
            else:
                required = _config_required_from(r["name"], blob, version)
            r["config_required"] = required
            if not required:
                config_less.append(r["name"])

        failed: list[str] = []
        if rows:
            verifs = _verifications_for(
                conn, "connector", [r["name"] for r in rows]
            )
            for r in rows:
                v = verifs.get(r["name"])
                if v:
                    r["verification"] = v
                    if v["status"] == "tested_fail":
                        failed.append(r["name"])
            rows.sort(key=lambda r: (
                0 if (r.get("verification") or {}).get("status") == "tested_pass" else
                2 if (r.get("verification") or {}).get("status") == "tested_fail" else 1
            ))
        out: dict[str, Any] = {"matches": rows}
        if config_less:
            out["note"] = (
                f"{config_less} need NO configuration -- they are usable as-is; "
                "author the connector step with `config: ''`. They will NOT "
                "appear in list_configured_connectors (that lists only "
                "connectors with a saved config); absence there does NOT mean "
                "unavailable."
            )
        if failed:
            out["warning"] = (
                f"connector(s) {failed} have a tested_fail verification "
                "in the reference store; investigate before authoring."
            )
        if not rows:
            all_names = [r["name"] for r in _rows(
                conn, "SELECT name FROM connectors", ()
            )]
            # 1. The catalog may simply be STALE. A connector installed after
            #    the last warmup is absent here while present on the box, and
            #    answering "did you mean <something else>?" then actively steers
            #    the agent onto the wrong vendor. Check the box before
            #    suggesting. (LIVE: find_connector("fortianalyzer") answered
            #    "did you mean fortinet-fortiedr?" while FortiAnalyzer WAS
            #    installed -- see _shared.stale_catalog_hint.)
            stale = _shared.stale_catalog_hint(q.strip())
            if stale is not None:
                out["suggestion"] = stale["message"]
                out["code"] = stale["code"]
                out["stale_catalog"] = True
                return out

            # 2. Otherwise suggest -- but only on real evidence, and never in a
            #    voice that implies the guess is correct.
            close = _plausible_name_matches(q, all_names)
            if close:
                out["suggestion"] = (
                    f"no connector matches {q!r} in the catalog. Names with a "
                    f"similar SPELLING: {close} -- these are spelling guesses, "
                    f"not capability matches. Verify one is actually what you "
                    f"want before using it."
                )
                out["near"] = close
            else:
                # Saying nothing beats saying something wrong. The old difflib
                # pass (cutoff 0.45, no token evidence) answered "siem" with
                # ['smtp', 'imap'] and "crowdstrike" with ['cyops_utilities'] --
                # confident nonsense that the model then faithfully relayed to
                # the analyst as if it were a finding.
                out["suggestion"] = (
                    f"no connector matching {q!r} is present in this "
                    f"instance's catalog -- it is most likely not installed. "
                    f"Do NOT substitute a different vendor's connector; report "
                    f"the capability as unavailable."
                )
        return out


# ---------------------------------------------------------------------------
# find_operation
# ---------------------------------------------------------------------------

# Cross-product vocabulary: the analyst's noun on the left, the terms other
# products use for the same thing on the right. Used ONLY as a zero-hit
# fallback in find_operation, so a miss stays a miss unless a synonym truly
# matches (FortiSIEM "incidents" ARE its alerts; QRadar calls them "offenses").
_TERM_SYNONYMS: dict[str, tuple[str, ...]] = {
    "alert": ("incident", "event", "offense", "detection"),
    "incident": ("alert", "case", "offense"),
    "event": ("log", "alert"),
    "ip": ("address", "host"),
    "block": ("quarantine", "ban", "deny"),
    "unblock": ("unquarantine", "unban", "allow"),
}


def _synonym_queries(q: str) -> list[tuple[str, tuple[str, str]]]:
    """Alternative queries for a zero-hit ``q``, worth trying in order.

    For each query word with a known synonym set, yield (a) ``q`` with the
    word substituted and (b) the bare synonym term -- the substituted form
    keeps the verb context ("get incident"), the bare term still catches
    snake_case op names ("get_incidents") the phrase form can't reach.
    Each entry carries (their_term, our_term) for the explanation note.
    """
    out: list[tuple[str, tuple[str, str]]] = []
    words = q.lower().split()
    for w in words:
        base = w[:-1] if w.endswith("s") else w
        for syn in _TERM_SYNONYMS.get(base, ()):
            substituted = " ".join(syn if x == w else x for x in words)
            if substituted != q.lower():
                out.append((substituted, (syn, base)))
            out.append((syn, (syn, base)))
    seen: set[str] = set()
    deduped: list[tuple[str, tuple[str, str]]] = []
    for alt, pair in out:
        if alt not in seen:
            seen.add(alt)
            deduped.append((alt, pair))
    return deduped


# Matches ranked by fit before the answer is cut to `limit`.
_FIT_CANDIDATES = 60
_OP_QUERY_NOISE = frozenset({"the", "and", "for", "with", "from", "that", "this",
                             "all", "any", "into", "using", "use"})
_READ_OP_PREFIXES = ("get", "list", "search", "fetch", "query", "find", "read",
                     "lookup", "describe", "show", "retrieve", "advance_search",
                     "check", "view", "count", "export")


def _op_query_tokens(q: str) -> list[str]:
    """The words of a multi-word ``q`` worth searching, each with its singular
    form ("tickets" also tries "ticket"), in order, deduplicated. Empty for a
    one-word query: the whole-string match already covers that."""
    if len(q.split()) < 2:
        return []
    words = [w for w in re.split(r"[^a-z0-9]+", q.lower())
             if len(w) > 2 and w not in _OP_QUERY_NOISE]
    out: list[str] = []
    for w in words:
        for form in ((w, w[:-1]) if w.endswith("s") and len(w) > 3 else (w,)):
            if form not in out:
                out.append(form)
    return out


def _op_token_rows(conn: Any, cols: str, connector: str, tokens: list[str],
                   limit: int) -> list[dict[str, Any]]:
    """Ops matching ANY token, best first: a token in the op name or title
    scores 2, in the description 1, summed over tokens. A phrase-only match
    ("search tickets by keyword incident change" as one substring) found
    nothing on a connector whose ops are advance_search / fetch_incidents."""
    if not tokens:
        return []
    score = " + ".join(
        "(CASE WHEN op_name LIKE '%'||?||'%' OR title LIKE '%'||?||'%' THEN 2"
        " WHEN description LIKE '%'||?||'%' THEN 1 ELSE 0 END)" for _ in tokens)
    where = " OR ".join(
        "(op_name LIKE '%'||?||'%' OR title LIKE '%'||?||'%'"
        " OR description LIKE '%'||?||'%')" for _ in tokens)
    per = [t for t in tokens for _ in range(3)]
    return _rows(
        conn,
        f"""SELECT {cols}
           FROM operations
           WHERE connector_name = ? AND ({where})
           ORDER BY ({score}) DESC, op_name LIMIT ?""",
        (connector, *per, *per, limit),
    )


def _read_op_rows(conn: Any, cols: str, connector: str,
                  limit: int) -> list[dict[str, Any]]:
    """The connector's read-shaped ops (get/list/search/fetch/...), for a query
    that matched nothing: an empty answer sends the model to give up on a
    connector it could have queried."""
    clause = " OR ".join("op_name LIKE ?||'%'" for _ in _READ_OP_PREFIXES)
    return _rows(
        conn,
        f"""SELECT {cols} FROM operations
           WHERE connector_name = ? AND ({clause})
           ORDER BY op_name LIMIT ?""",
        (connector, *_READ_OP_PREFIXES, limit),
    )


# Param types a model can fill from a key it already holds (a name, address,
# account, ticket number). Every other required type (select, datetime, json,
# file...) needs a choice or a payload it was not given.
_KEY_FILLABLE_TYPES = frozenset({"text", "textarea", "string", "integer",
                                 "number", "ip", "email", "url"})


def _op_fit_keys(conn: Any, connector: str,
                 op_names: list[str]) -> dict[str, tuple[int, int, int]]:
    """Per op, a sort key that ranks by FIT to a caller holding a name or key
    rather than a record id: (single-record getter, required params the key
    cannot fill, takes no key at all).

    Read from the op's own schema, no per-connector list: an op whose output
    schema holds a list-valued field is a search or list op (it takes a key and
    returns matches); one whose schema is a single record is a getter that
    needs the record's id, which a caller holding only a name does not have.
    Required params that have a default are free; a required select, datetime
    or payload param is one the caller cannot fill from a key. Lower sorts
    first. An op that takes no key (it lists everything) ranks after those that
    do. An op the catalog has no schema for counts as a getter, so a known
    search op ranks above it."""
    if not op_names:
        return {}
    ph = ",".join("?" * len(op_names))
    out_rows = _rows(
        conn,
        f"SELECT op_name, output_schema_json FROM operations "
        f"WHERE connector_name = ? AND op_name IN ({ph})",
        (connector, *op_names))
    is_list: dict[str, bool] = {}
    for r in out_rows:
        try:
            schema = json.loads(r["output_schema_json"] or "{}")
        except (TypeError, ValueError):
            schema = {}
        is_list[r["op_name"]] = isinstance(schema, dict) and any(
            isinstance(v, list) for v in schema.values())
    try:
        prows = _rows(
            conn,
            f"SELECT op_name, type, default_value FROM operation_params "
            f"WHERE connector_name = ? AND op_name IN ({ph}) AND required = 1 "
            f"AND (parent_param_name IS NULL OR parent_param_name = '')",
            (connector, *op_names))
    except sqlite3.OperationalError:  # a slim catalog without defaults
        prows = _rows(
            conn,
            f"SELECT op_name, type, NULL AS default_value FROM operation_params "
            f"WHERE connector_name = ? AND op_name IN ({ph}) AND required = 1 "
            f"AND (parent_param_name IS NULL OR parent_param_name = '')",
            (connector, *op_names))
    needs: dict[str, int] = {}
    hard: dict[str, int] = {}
    for pr in prows:
        if pr["default_value"] not in (None, ""):
            continue
        needs[pr["op_name"]] = needs.get(pr["op_name"], 0) + 1
        if str(pr["type"] or "").lower() not in _KEY_FILLABLE_TYPES:
            hard[pr["op_name"]] = hard.get(pr["op_name"], 0) + 1
    return {n: (0 if is_list.get(n) else 1, hard.get(n, 0),
                0 if needs.get(n, 0) else 1)
            for n in op_names}


@mcp.tool()
def find_operation(connector: str, q: str = "", limit: int = 10,
                   verbose: bool = False,
                   db_path: str | None = None) -> dict[str, Any]:
    """STEP 2 of building a connector step: list or search the operations a
    connector exposes. Pass `connector` as the name from find_connector and
    an optional `q` substring. When exactly one op matches, the response
    embeds a slim schema -- skip the follow-up get_op_schema in that case;
    multi-match responses stay terse so you can disambiguate first. On zero
    hits it suggests near-matching ops, so do not guess op names in a loop.

    Pass `connector` as the connector name (from find_connector).
    `q` is an optional substring filter on op name, title, or description. A
    multi-word `q` that is not a phrase of any op is searched word by word
    (best match first); when nothing matches, the connector's read ops are listed.

    Default response is terse (op_name + title only). Pass `verbose=True`
    for descriptions. Returns `{matches, suggestion?}`. On zero hits,
    suggests near-matching ops so the agent doesn't loop guessing.

    When the query matches exactly one op, the response also embeds a
    slim `schema` -- skip the follow-up `get_op_schema` call in that
    case. Multi-match responses stay terse so the agent can still
    disambiguate before pulling a schema.

    `db_path` (optional): search a specific catalog (e.g. a pyfsr warmed cache).
    """
    if db_path is not None:
        with catalog_override(db_path):
            return find_operation(connector, q, limit, verbose, db_path=None)
    with _db() as conn:
        # `category` is selected but not returned: it feeds the containment
        # redirect below, and adding it to the response would change a shape
        # that golden fixtures pin.
        cols = ("op_name, title, description, annotation, category" if verbose
                else "op_name, title, category")
        if q:
            rows = _rows(
                conn,
                f"""SELECT {cols}
                   FROM operations
                   WHERE connector_name = ?
                     AND (op_name LIKE '%'||?||'%'
                          OR title LIKE '%'||?||'%'
                          OR description LIKE '%'||?||'%')
                   ORDER BY op_name LIMIT ?""",
                (connector, q, q, q, _FIT_CANDIDATES),
            )
        else:
            rows = _rows(
                conn,
                f"""SELECT {cols}
                   FROM operations
                   WHERE connector_name = ?
                   ORDER BY op_name LIMIT ?""",
                (connector, _FIT_CANDIDATES),
            )
        # Zero hits on a q are often a VOCABULARY miss, not an absence: the
        # analyst's term and the product's term differ (FortiSIEM calls alerts
        # "incidents"; live 2026-08-17 the agent searched "get alert" on
        # fortinet-fortisiemv2, got nothing useful back, and concluded the
        # capability didn't exist). Retry with domain-synonym substitutions
        # before giving up, and SAY which term matched so the model learns the
        # product's vocabulary instead of looping or capitulating.
        synonym_note: str | None = None
        token_note: str | None = None
        if q and not rows:
            tokens = _op_query_tokens(q)
            rows = _op_token_rows(conn, cols, connector, tokens, limit)
            if rows:
                token_note = (f"no operation holds {q!r} as one phrase on "
                              f"{connector!r}; these match its words {tokens}, "
                              f"best match first.")
        if q and not rows:
            for alt_q, (theirs, ours) in _synonym_queries(q):
                alt_rows = _rows(
                    conn,
                    f"""SELECT {cols}
                       FROM operations
                       WHERE connector_name = ?
                         AND (op_name LIKE '%'||?||'%'
                              OR title LIKE '%'||?||'%'
                              OR description LIKE '%'||?||'%')
                       ORDER BY op_name LIMIT ?""",
                    (connector, alt_q, alt_q, alt_q, limit),
                )
                if alt_rows:
                    rows = alt_rows
                    synonym_note = (
                        f"no operations match {q!r} on {connector!r}; these "
                        f"matched {alt_q!r} instead -- this product's term "
                        f"for '{ours}' is '{theirs}'."
                    )
                    break
        listing_note: str | None = None
        if q and not rows:
            rows = _read_op_rows(conn, cols, connector, limit)
            if rows:
                listing_note = (
                    f"no operation on {connector!r} matches {q!r}; these are its "
                    f"read operations (get/list/search/fetch). Pick one and read "
                    f"its params with get_op_schema, or search again with one "
                    f"keyword.")
        op_failed: list[str] = []
        if rows:
            keys = [f"{connector}:{r['op_name']}" for r in rows]
            verifs = _verifications_for(conn, "operation", keys)
            for r in rows:
                v = verifs.get(f"{connector}:{r['op_name']}")
                if v:
                    r["verification"] = {k: vv for k, vv in v.items()
                                          if k != "notes_excerpt"
                                          or v["status"] == "tested_fail"}
                    if v["status"] == "tested_fail":
                        op_failed.append(r["op_name"])
            fit = _op_fit_keys(conn, connector, [r["op_name"] for r in rows])
            rows.sort(key=lambda r: (
                1 if (r.get("verification") or {}).get("status") == "tested_fail" else 0,
                # Reads before anything that can change state: fit must never
                # lift a write op above a read just because it takes a key. The
                # catalog files nearly every op under `investigation`, so the
                # category cannot tell them apart; the op's own risk read does.
                1 if _op_risk(r["op_name"], None, None) == "destructive" else 0,
                fit.get(r["op_name"], (1, 0, 1)),
                0 if (r.get("verification") or {}).get("status") == "tested_pass" else 1,
            ))
            del rows[limit:]
        # A containment op reached through the CATALOG is the wrong path, and
        # it fails in a way that only shows up on the box: find_operation
        # searches every connector the reference store knows, so it happily
        # returns an op this instance has not configured. Stage a card from
        # that and the analyst approves an action that cannot run.
        # find_containment_actions answers the configured-AND-healthy question
        # in one call. Redirect here, at the moment the wrong path was taken,
        # rather than hoping a system-prompt rule is recalled.
        from .tools_connector_discovery import is_containment_op
        contain_hits = [r["op_name"] for r in rows
                        if is_containment_op(r.get("op_name", ""),
                                             r.get("category", ""))]
        for r in rows:
            r.pop("category", None)

        out: dict[str, Any] = {"matches": rows}
        if synonym_note:
            out["synonym_note"] = synonym_note
        if token_note:
            out["token_note"] = token_note
        if listing_note:
            out["listing_note"] = listing_note
        if contain_hits:
            out["containment_redirect"] = (
                f"{sorted(contain_hits)} are state-changing response actions. "
                f"These are CATALOG matches -- this instance may not have the "
                f"connector configured, and a card staged from an unconfigured "
                f"op cannot run once approved. Call "
                f"find_containment_actions(target_type=...) instead: it returns "
                f"only what is configured and healthy HERE, with the tier and "
                f"required params, ready for emit_card(card_type='action'). Every one of "
                f"these must be staged via emit_card(card_type='action'), never run_op."
            )
        if op_failed:
            out["warning"] = (
                f"op(s) {op_failed} on {connector!r} have a tested_fail "
                "verification (live execution failed previously); confirm "
                "params or pick another op."
            )
        if not rows:
            all_ops = [r["op_name"] for r in _rows(
                conn,
                "SELECT op_name FROM operations WHERE connector_name = ?",
                (connector,),
            )]
            if not all_ops:
                # Connector is itself unknown -- bigger problem.
                out["suggestion"] = (
                    f"connector {connector!r} has no operations in the "
                    f"reference store. Verify the connector name with "
                    f"find_connector before searching its ops."
                )
            elif q:
                close = difflib.get_close_matches(q, all_ops, n=5, cutoff=0.4)
                out["suggestion"] = (
                    f"no operations matching {q!r} on {connector!r}; "
                    + (f"closest: {close}" if close
                       else f"this connector has {len(all_ops)} ops total -- "
                            f"omit `q=` to list them all (or pass a more "
                            f"general keyword).")
                )
                if close:
                    out["near"] = close
        # Multi-match: attach a compact param SIGNATURE per op so the agent sees
        # each op's real param names BEFORE it picks one and calls run_op --
        # pre-empting the "choose an op, then guess its params" flail that wasted
        # ~8 calls in a live export (the agent guessed `ip`/`srcIP`/`host`
        # when the real param was `value (IP Address)`). One batched query,
        # top-level params only (sub-params stay in get_op_schema). Each entry is
        # {name, required, type, label} -- the `label` (the param's human title,
        # e.g. "IP Address") is the disambiguator that stops the model from
        # substituting its own guessed name for an unintuitive one like `value`.
        # Single-match skips this; it gets the full slim schema below.
        if len(rows) > 1:
            names = [r["op_name"] for r in rows if r.get("op_name")]
            if names:
                ph = ",".join("?" * len(names))
                prows = _rows(
                    conn,
                    f"""SELECT op_name, param_name, title, type, required
                       FROM operation_params
                       WHERE connector_name = ?
                         AND op_name IN ({ph})
                         AND (parent_param_name IS NULL OR parent_param_name = '')
                       ORDER BY required DESC, ord""",
                    (connector, *names),
                )
                sig_by_op: dict[str, list[dict[str, Any]]] = {}
                for pr in prows:
                    entry: dict[str, Any] = {"name": pr["param_name"]}
                    if pr["required"]:
                        entry["required"] = True
                    if pr["type"]:
                        entry["type"] = pr["type"]
                    if pr["title"] and pr["title"] != pr["param_name"]:
                        entry["label"] = pr["title"]
                    note = note_for(connector, pr["op_name"], pr["param_name"])
                    if note:
                        entry["note"] = note
                    sig_by_op.setdefault(pr["op_name"], []).append(entry)
                for r in rows:
                    # Only when known; absence stays silent (un-probed op) rather
                    # than asserting "no params" we can't prove.
                    if r.get("op_name") in sig_by_op:
                        r["params"] = sig_by_op[r["op_name"]]

        # When the search narrows to a single op, fold the slim schema
        # into the response so the agent can skip the follow-up
        # get_op_schema round-trip (saves ~1 LLM turn + ~6KB of cache).
        # Only triggers when there is exactly one match -- multi-match
        # results stay terse so the agent can still disambiguate.
        if len(rows) == 1 and rows[0].get("op_name"):
            try:
                schema = get_op_schema(connector, rows[0]["op_name"],
                                       verbose=False)
                if isinstance(schema, dict) and schema.get("ok") is not False:
                    out["schema"] = schema
            except Exception:
                pass
        return out


# ---------------------------------------------------------------------------
# get_op_schema helpers -- param dedup + per-select param groups
# ---------------------------------------------------------------------------

def _dedupe_params(params: list[dict]) -> list[dict]:
    """Collapse duplicate param_name rows into one entry per name.

    The reference store has one row per (param_name, parent_param_name,
    condition_value) -- so a param visible under multiple conditions
    appears two or three times with the same name. The agent only needs
    one entry; aggregate the visibility rules into `applies_when`.
    """
    out: list[dict] = []
    by_name: dict[str, dict] = {}
    for p in params:
        name = p.get("param_name")
        if not name:
            out.append(p)
            continue
        existing = by_name.get(name)
        rule = None
        # Surface visibility predicates only when both columns exist on the
        # row (verbose path). Slim path drops parent/condition columns, so
        # this is a no-op there -- applies_when stays empty.
        parent = p.get("parent_param_name")
        cond = p.get("condition_value")
        if parent:
            rule = {"parent": parent, "value": cond}
        if existing is None:
            entry = {k: v for k, v in p.items()
                     if k not in ("parent_param_name", "condition_value")}
            entry["applies_when"] = [rule] if rule else []
            by_name[name] = entry
            out.append(entry)
        else:
            if rule and rule not in existing["applies_when"]:
                existing["applies_when"].append(rule)
    # Drop empty applies_when so unconditional params stay clean.
    for entry in out:
        if entry.get("applies_when") == []:
            entry.pop("applies_when", None)
    return out


def _build_param_groups_by_select(
    rules: list[tuple[str, str | None, str | None]],
    param_types: dict[str, str],
    param_options: dict[str, list[str]],
    param_defaults: dict[str, str | None],
) -> dict[str, Any]:
    """Compute {select_param: {option_value: {params, nested_selects}}}.

    Walks the parent_param→child adjacency. For each top-level select
    (parent is None, type='select'), enumerates each option value and
    lists every param that becomes visible under that choice. Nested
    selects (selects whose own visibility depends on the parent option)
    are surfaced with their own option→param map so the agent can see
    the whole feasible neighborhood without iterating.

    Returns {} when no top-level select gates other params -- most ops.
    """
    from collections import defaultdict
    children_of: dict[tuple[str, str], list[str]] = defaultdict(list)
    for name, parent, cond in rules:
        if parent is not None:
            children_of[(parent, str(cond))].append(name)
    # Top-level params (no parent rule).
    {n for n, p, _ in rules if p is not None}
    top_level = [n for n, p, _ in rules if p is None]
    # Top-level params that are NOT themselves conditioned by anyone are
    # the candidate gating selects. Among them, pick the ones of type
    # 'select' that have at least one child rule.
    gating: list[str] = []
    for n in top_level:
        if param_types.get(n) != "select":
            continue
        if any(parent == n for _, parent, _ in rules):
            gating.append(n)

    # Always-visible (top-level) non-select params and unconditional
    # nested params get included in every group too.
    unconditional = [n for n in top_level if n not in gating]

    groups: dict[str, Any] = {}
    for sel in gating:
        options = param_options.get(sel) or []
        per_option: dict[str, Any] = {}
        for opt in options:
            visible = list(unconditional)
            nested: dict[str, dict[str, list[str]]] = {}
            # Direct children of this select+option.
            direct = list(children_of.get((sel, opt), []))
            for child in direct:
                if child in visible:
                    continue
                visible.append(child)
                # If a child is itself a select with its own option-keyed
                # children, expose them as a nested map.
                if param_types.get(child) == "select":
                    child_options = param_options.get(child) or []
                    child_map: dict[str, list[str]] = {}
                    for c_opt in child_options:
                        c_kids = children_of.get((child, c_opt), [])
                        if c_kids:
                            child_map[c_opt] = list(c_kids)
                    if child_map:
                        nested[child] = child_map
            entry: dict[str, Any] = {"params": visible}
            if nested:
                entry["nested_selects"] = nested
            per_option[opt] = entry
        per_option["_options"] = options
        if param_defaults.get(sel):
            per_option["_default"] = param_defaults[sel]
        groups[sel] = per_option
    return groups


def _build_visibility_block(
    rules: list[tuple[str, str | None, str | None]],
) -> dict[str, Any]:
    """Flat-view sibling of `param_groups_by_select`.

    Returns `{always: [...], when: {"<select>=<option>": [...], ...}}`.
    `always` lists params that have no gating rule. `when` keys are
    human-readable "<gating_param>=<option_value>" strings so the agent
    can scan once and pick the right branch.

    Returns `{}` when no params have visibility rules -- most ops.
    """
    always: list[str] = []
    when: dict[str, list[str]] = {}
    any_gated = False
    seen_always: set[str] = set()
    for name, parent, cond in rules:
        if parent is None:
            if name not in seen_always:
                always.append(name)
                seen_always.add(name)
        else:
            any_gated = True
            key = f"{parent}={cond}" if cond is not None else f"{parent}=*"
            when.setdefault(key, []).append(name)
    if not any_gated:
        return {}
    out: dict[str, Any] = {"always": always}
    if when:
        out["when"] = when
    return out


def _parse_options(blob: Any) -> list[str]:
    if not blob:
        return []
    if isinstance(blob, list):
        return [str(x) for x in blob]
    try:
        parsed = json.loads(blob)
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _strip_default(raw: Any) -> str | None:
    """default_value rows in the store are JSON-quoted strings."""
    if raw in (None, ""):
        return None
    if isinstance(raw, str):
        try:
            v = json.loads(raw)
            return str(v) if v is not None else None
        except (json.JSONDecodeError, TypeError):
            return raw
    return str(raw)


# ---------------------------------------------------------------------------
# get_op_schema
# ---------------------------------------------------------------------------

# A sentence ends at ". " -- except after an abbreviation, where the cut
# used to land: 138 catalog params read "...(E.g" with the example that
# answers the question cut off (make_cyops_request's `iri` among them).
_NOT_A_SENTENCE_END = re.compile(r"\b(?:e\.g|i\.e|etc|vs|ex|no|approx|incl)\.$", re.I)


def _first_sentence(txt: str) -> str:
    start = 0
    while True:
        i = txt.find(". ", start)
        if i < 0:
            return txt
        if not _NOT_A_SENTENCE_END.search(txt[: i + 1]):
            return txt[:i]
        start = i + 2


def _short_desc(p: dict) -> str:
    """First sentence (or 120-char clip) of description, falling back
    to tooltip when description is missing. Keeps the slim response
    self-explanatory without hauling vendor doc paragraphs verbatim."""
    raw = p.get("description") or p.get("tooltip") or ""
    if not raw:
        return ""
    txt = " ".join(raw.split())  # collapse whitespace
    cut = _first_sentence(txt)
    if len(cut) > 120:
        cut = cut[:117].rstrip() + "..."
    return cut.rstrip(".")


def _format_param_line(p: dict, indent: int = 0) -> str:
    pad = "  " * indent
    name = p.get("param_name", "?")
    typ = p.get("type") or "?"
    req = "required" if p.get("required") else "optional"
    opts = p.get("options_json")
    if isinstance(opts, list) and opts:
        typ = f"select({' | '.join(str(o) for o in opts)})"
    default = _strip_default(p.get("default_value"))
    extras = []
    if default not in (None, ""):
        extras.append(f"default={default}")
    desc = _short_desc(p)
    head = f"{pad}- {name} ({typ}, {req})"
    if extras:
        head += f" [{', '.join(extras)}]"
    if desc:
        head += f" -- {desc}"
    if p.get("note"):
        # Ours, not the vendor's: never clipped like the vendor sentence.
        head += f" [{p['note']}]"
    return head


def _output_field_names(op_row: dict) -> list[str]:
    """Top-level field names that live under a connector result's `.data`
    envelope, best-effort from the catalog -- so an author binds
    `vars.steps.<name>.data.<field>` rather than a bare `.data`.

    The two catalog schemas nest DIFFERENTLY and must not be conflated:
    - `output_schema_json` (static) is the `.data` PAYLOAD shape. Untyped
      scaffolding (every leaf an empty string) so we never surface its
      *types*, but its top-level *keys* are the real `.data` field names
      (e.g. `convert_periodic_time_to_minutes` → `["minutes"]`).
    - `output_schema_observed` (run-derived) captures the FULL result, which
      for most connectors is the flattened envelope (`status`/`message` as
      siblings of the payload fields), NOT the `.data` sub-object. Surfacing
      those top-level keys as `.data.<field>` would teach a WRONG binding, so
      we only trust it when it carries an explicit nested `data` object.

    Returns [] when nothing reliable is known -- the caller then emits the
    generic envelope rule instead of a specific (possibly wrong) field list."""
    # Static payload schema first -- its keys are unambiguously `.data` fields.
    raw = op_row.get("output_schema_json")
    if raw:
        try:
            shape = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            shape = None
        if isinstance(shape, dict) and shape:
            return [str(k) for k in shape.keys()]
    # Observed schema only when it explicitly nests a `data` object.
    raw = op_row.get("output_schema_observed")
    if raw:
        try:
            shape = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            shape = None
        if isinstance(shape, dict) and isinstance(shape.get("data"), dict) \
                and shape["data"]:
            return [str(k) for k in shape["data"].keys()]
    return []


def _output_binding_hint(op_row: dict) -> str:
    """One markdown block teaching how to bind THIS op's output.

    Surfaced in `get_op_schema` because the envelope rule otherwise lives
    only in `get_step_type("connector")`, which the build sequence often
    skips -- a weak model then binds the whole envelope (`.data`, renders as
    `Array`/`[object Object]`) instead of `.data.<field>`."""
    fields = _output_field_names(op_row)
    step_ex = "Convert_Time"
    lines = ["## output binding"]
    if fields:
        first = fields[0]
        lines.append(
            f"Output fields (under the `.data` envelope): {', '.join(fields)}."
        )
        lines.append(
            f"Reference one as `vars.steps.<step_name>.data.{first}` -- NOT a "
            f"bare `vars.steps.<step_name>.data` (that is the whole object and "
            f"renders as `Array`/`[object Object]`)."
        )
        lines.append(
            f"E.g. a step named `{step_ex.replace('_', ' ')}` → "
            f"`{{{{ vars.steps.{step_ex}.data.{first} }}}}`."
        )
    else:
        lines.append(
            "A connector result is an ENVELOPE: the op's output sits under "
            "`data` (siblings `status`/`message`). Reference an output field "
            "as `vars.steps.<step_name>.data.<key>` -- NOT `vars.steps."
            "<step_name>.data` (the whole object, renders as `Array`/"
            "`[object Object]`). `<step_name>` is the step's display NAME "
            "with spaces → underscores."
        )
    return "\n".join(lines)


def _render_op_schema_md(
    op_row: dict,
    params: list[dict],
    visibility: dict,
) -> str:
    """Compact markdown skeleton for an op -- replaces the 5KB nested-JSON
    response with the same information in YAML-author-facing form."""
    name = op_row.get("op_name", "?")
    connector = op_row.get("connector_name", "?")
    title = op_row.get("title") or ""
    desc = op_row.get("description") or ""
    head = f"`{name}` -- {title}".rstrip(" --")
    by_name = {p["param_name"]: p for p in params}
    p: dict[Any, Any] | None

    lines = [f"# {head}", f"connector: {connector}"]
    if desc:
        first = _first_sentence(" ".join(desc.split()))
        if len(first) > 240:
            first = first[:237].rstrip() + "..."
        lines.append(f"_{first}_")
    lines.append("")

    if not visibility:
        lines.append("## params")
        for p in params:
            lines.append(_format_param_line(p))
    else:
        always = visibility.get("always", [])
        when = visibility.get("when", {})
        if always:
            lines.append("## always")
            for n in always:
                if n in by_name:
                    lines.append(_format_param_line(by_name[n]))
            lines.append("")
        # Group `when` entries by gating select so each branch reads as
        # one block instead of N flat `select=value` lines.
        by_gate: dict[str, dict[str, list[str]]] = {}
        for key, plist in when.items():
            if "=" in key:
                sel, val = key.split("=", 1)
            else:
                sel, val = key, "*"
            by_gate.setdefault(sel, {})[val] = plist
        for sel, branches in by_gate.items():
            lines.append(f"## when {sel} = …")
            for val, plist in branches.items():
                lines.append(f"### {val}")
                for n in plist:
                    if n in by_name:
                        lines.append(_format_param_line(by_name[n]))
            lines.append("")

    # Skeleton: required params from `always` + the first option of each
    # gating select. Keeps the skeleton runnable rather than 50/50 guessed.
    required_lines: list[str] = []
    chosen_branch: dict[str, str] = {}
    if visibility:
        for n in visibility.get("always", []):
            p = by_name.get(n)
            if not p:
                continue
            if p.get("required") and p.get("type") == "select":
                opts = p.get("options_json") or []
                if isinstance(opts, list) and opts:
                    chosen_branch[n] = str(opts[0])
                    required_lines.append(f"      {n}: {opts[0]}")
                else:
                    required_lines.append(f"      {n}: <value>")
            elif p.get("required"):
                required_lines.append(f"      {n}: <value>")
        # Walk picked branches recursively in case of nested selects.
        pending = list(chosen_branch.items())
        seen_gates = set(chosen_branch.keys())
        while pending:
            sel, val = pending.pop(0)
            for key, plist in visibility.get("when", {}).items():
                if key != f"{sel}={val}":
                    continue
                for n in plist:
                    p = by_name.get(n)
                    if not p or not p.get("required"):
                        continue
                    if p.get("type") == "select":
                        opts = p.get("options_json") or []
                        if isinstance(opts, list) and opts:
                            required_lines.append(f"      {n}: {opts[0]}")
                            if n not in seen_gates:
                                pending.append((n, str(opts[0])))
                                seen_gates.add(n)
                        else:
                            required_lines.append(f"      {n}: <value>")
                    else:
                        required_lines.append(f"      {n}: <value>")
    else:
        for p in params:
            if p.get("required"):
                required_lines.append(f"      {p['param_name']}: <value>")

    skeleton = [
        "## skeleton",
        "```yaml",
        "- type: connector",
        f"  name: {name}",
        f"  connector: {connector}",
        f"  operation: {name}",
        "  params:",
        *required_lines,
        "```",
    ]
    lines.extend(skeleton)
    lines.append("")
    lines.append(_output_binding_hint(op_row))
    return "\n".join(lines)


@mcp.tool()
def get_op_schema(connector: str, op: str,
                  verbose: bool = False,
                  db_path: str | None = None) -> dict[str, Any]:
    """STEP 3 of building a connector step: get the parameter schema for one
    connector operation, so you wire its arguments from the real field names
    instead of guessing. Slim by default (~1.5 KB); verbose=True returns the
    full output schemas. Skip this when find(kind='operation') already embedded a
    schema for a single match. On a miss it returns `connector_not_found`
    (call find(kind='connector') first) or `not_found` with a `near` list of close
    op names.

    Slim by default (~1.5 KB): `op_name`, `title`, `description`, and a
    trimmed `params` list (name/type/required/options/description). The
    raw `output_schema_json` and `conditional_output_schema_json` blobs
    are summarized to top-level keys only. Pass `verbose=True` for the
    full row with all output schemas.

    Returns the canonical `_err()` envelope (`ok:false, code, ...`) on
    miss:
    - `code: "connector_not_found"` when the connector itself is
      unknown -- call `find(kind='connector')` first.
    - `code: "not_found"` when the connector exists but the op doesn't
      -- the response includes a `near` list of close op names.

    `db_path` (optional): read from a specific catalog (e.g. a pyfsr warmed cache).
    """
    if db_path is not None:
        with catalog_override(db_path):
            return get_op_schema(connector, op, verbose, db_path=None)
    with _db() as conn:
        op_row = _rows(
            conn,
            "SELECT * FROM operations WHERE connector_name=? AND op_name=?",
            (connector, op),
        )
        if not op_row:
            connector_ops = [r["op_name"] for r in _rows(
                conn,
                "SELECT op_name FROM operations WHERE connector_name=?",
                (connector,),
            )]
            if not connector_ops:
                all_connectors = [r["name"] for r in _rows(
                    conn, "SELECT name FROM connectors", ()
                )]
                near = difflib.get_close_matches(
                    connector, all_connectors, n=3, cutoff=0.5
                )
                return _err(
                    "connector_not_found",
                    f"connector {connector!r} has no operations in the "
                    f"reference store",
                    suggestions=[
                        "call find_connector first to confirm the name"
                        + (f" -- close matches: {near}" if near else "")
                    ],
                    near=near,
                )
            near = difflib.get_close_matches(op, connector_ops, n=5, cutoff=0.4)
            return _err(
                "not_found",
                f"operation {op!r} not found on connector {connector!r}",
                suggestions=[
                    f"closest ops: {near}" if near else
                    f"call find_operation(connector={connector!r}) to "
                    f"list its {len(connector_ops)} ops"
                ],
                near=near,
            )

        params = _rows(
            conn,
            """SELECT param_name, title, type, required, editable, visible,
                      description, tooltip, placeholder, default_value,
                      options_json, parent_param_name, condition_value
               FROM operation_params
               WHERE connector_name=? AND op_name=?
               ORDER BY ord""",
            (connector, op),
        )
        annotate_params(connector, op, params)
        for p in params:
            if p.get("options_json"):
                try:
                    p["options_json"] = json.loads(p["options_json"])
                except (json.JSONDecodeError, TypeError):
                    pass

        # Build the rules tuple list once; used for param_groups_by_select
        # (callable from both verbose and slim branches below). Param-name
        # → type / options / default lookups for groups.
        rules_for_groups: list[tuple[str, str | None, str | None]] = [
            (
                p["param_name"],
                p.get("parent_param_name") or None,
                p.get("condition_value") or None,
            )
            for p in params
        ]
        param_types: dict[str, str] = {}
        param_options: dict[str, list[str]] = {}
        param_defaults: dict[str, str | None] = {}
        for p in params:
            name = p["param_name"]
            if name not in param_types and p.get("type"):
                param_types[name] = p["type"]
            opts = p.get("options_json")
            if name not in param_options and opts:
                param_options[name] = _parse_options(opts)
            if name not in param_defaults:
                param_defaults[name] = _strip_default(p.get("default_value"))
        param_groups = _build_param_groups_by_select(
            rules_for_groups, param_types, param_options, param_defaults,
        )
        visibility = _build_visibility_block(rules_for_groups)

        if verbose:
            result = dict(op_row[0])
            # FortiSOAR's static operation output schema is an untyped scaffold
            # (every leaf is an empty string) and runs ~1000 lines for chatty
            # connectors -- pure context/export bloat with no usable type info.
            # Drop it entirely; only the run-derived `output_schema_observed`
            # carries a trustworthy shape. To learn an op's output, run it (if
            # safe) and read the observed schema. (TRIAGE_BUILD_AUDIT_PLAN E3)
            for col in ("output_schema_json", "conditional_output_schema_json"):
                result.pop(col, None)
            # Wire-classification / UI-state columns the agent never authors
            # against -- pure noise in the verbose dump. (Phase C: the audit
            # also named operationTitle/version/agent/pickFromTenant, but this
            # DB's `operations` row carries none of those -- only `category`
            # plus the visible/enabled flags exist here.)
            for col in ("category", "visible", "enabled"):
                result.pop(col, None)
            if result.get("output_schema_observed"):
                try:
                    result["output_schema_observed"] = json.loads(
                        result["output_schema_observed"])
                except (json.JSONDecodeError, TypeError):
                    pass
            result["params"] = _dedupe_params(params)
            if param_groups:
                result["param_groups_by_select"] = param_groups
            if visibility:
                result["visibility"] = visibility
            return result

        # Slim path: markdown skeleton. The agent reads YAML; returning
        # YAML-shaped guidance instead of nested JSON cuts ~70% off the
        # response and matches the format it's about to write.
        deduped = _dedupe_params(params)
        md = _render_op_schema_md(op_row[0], deduped, visibility)
        out: dict[str, Any] = {
            "op_name": op_row[0].get("op_name"),
            "connector_name": op_row[0].get("connector_name"),
            "markdown": md,
        }
        # Only the run-derived observed schema is trustworthy for TYPES; the
        # static FortiSOAR output schema is excluded as untyped scaffolding
        # (E3). But its top-level KEYS are the real output field names, which
        # the author needs for `.data.<key>` binding -- surface those even when
        # the shape itself is unobserved. `output_fields` drives the binding
        # hint in the markdown skeleton above.
        out_fields = _output_field_names(op_row[0])
        if out_fields:
            out["output_fields"] = out_fields
        recorded = _recorded_output_paths(connector, op)
        if recorded:
            # A shape measured from a real run beats every other source: live,
            # the model wrote `.data.data.attributes` (VirusTotal's API docs)
            # where the run says `.data.attributes`, and the gate never knew.
            out["output_schema"] = ("recorded from a real run -- reference "
                                    "`vars.steps.<Step_Name>.<path>` with a "
                                    "path from `output_paths`")
            out["output_paths"] = recorded
            return out
        if op_row[0].get("output_schema_observed"):
            out["output_schema"] = "observed -- pass verbose=True for the run-derived shape"
        elif out_fields:
            out["output_schema"] = (
                f"field names known ({', '.join(out_fields)}); types unobserved -- "
                "run_op in a safe context for the run-derived shape"
            )
        else:
            # Building, run_op is refused, so do not send the model there.
            out["output_schema"] = (
                "unknown -- no run of this op is recorded. Do not guess a path "
                "below `vars.steps.<Step_Name>.data`: vendor API docs nest "
                "differently from the connector's result. Bind the whole "
                "`.data` (e.g. into a comment or `| to_json`), or name the "
                "assumed path in the offer so the analyst can confirm it"
                + ("; on a triage turn, run_op shows the real shape"
                   if _op_risk(op, op_row[0].get("category")) == "safe" else "")
            )
        return out


def _recorded_output_paths(connector: str, op: str, *, limit: int = 40,
                           max_depth: int = 5, wide: int = 25) -> list[str]:
    """`data.attributes.last_analysis_stats.malicious (integer)`-style paths
    from the recorded (grounded) shape of one op, envelope included. A map
    with more than `wide` keys is keyed by data (per-engine results) and is
    shown as `<key>` once instead of every key. When there are more than
    `limit`, the shallowest win -- a certificate's 30 nested fields must not
    crowd out `data.attributes.reputation`."""
    try:
        from .tools_verify import _grounded_store
        shape = _grounded_store().shape_for(connector, op)
    except Exception:  # noqa: BLE001 -- discovery never fails on the oracle
        return []
    found: list[tuple[int, str]] = []  # (depth, path), in walk order

    def walk(sh: Any, path: str, depth: int) -> None:
        if not isinstance(sh, dict) or len(found) > 2000:
            return
        kind = sh.get("kind")
        keys = sh.get("keys")
        if isinstance(keys, dict) and (kind in (None, "object")):
            if depth >= max_depth:
                found.append((depth, f"{path} (object)"))
                return
            if len(keys) > wide:
                sample = next(iter(keys.values()))
                walk(sample, f"{path}.<key>" if path else "<key>", depth + 1)
                return
            for k, v in keys.items():
                walk(v, f"{path}.{k}" if path else k, depth + 1)
            return
        if kind == "list":
            item = sh.get("item")
            if isinstance(item, dict) and item.get("keys") and depth < max_depth:
                walk(item, f"{path}[0]", depth + 1)
            else:
                found.append((depth, f"{path} (list)"))
            return
        found.append((depth, f"{path} ({sh.get('type') or kind or 'value'})"))

    walk(shape, "", 0)
    keep = {p for _, p in sorted(found, key=lambda dp: dp[0])[:limit]}
    return [p for _, p in found if p in keep]


# Op-name prefixes that are almost certainly read-only API calls.
_SAFE_NAME_PREFIXES: tuple[str, ...] = (
    "get_", "list_", "search_", "fetch_", "query_", "check_",
    "describe_", "lookup_", "find_", "read_", "show_", "view_",
)
# Op-name substrings that indicate destructive / side-effecting calls.
_DESTRUCTIVE_NAME_PARTS: tuple[str, ...] = (
    "delete_", "remove_", "block_", "quarantine_", "isolate_",
    "kill_", "terminate_", "disable_", "revoke_", "purge_",
    "wipe_", "destroy_", "reset_", "clear_", "close_",
    "ban_", "suspend_", "decommission_",
)
# Category strings that signal destructive intent.
_DESTRUCTIVE_CATEGORIES: frozenset[str] = frozenset(
    {"remediation", "Remediation", "containment", "management"}
)
# Category strings that signal a read-only / investigative op. Mirrors
# `fsr_playbooks.llm.tools._SAFE_CATEGORIES` so run_op's own confirm gate agrees
# with the dispatch tier gate (and with what find_enrichment_actions surfaces
# as a tier<=2, run-it-directly action). Without this, an op whose name lacks
# a safe prefix (e.g. `ioc_search`) but whose category is `investigation` fell
# through to 'unknown' and was needlessly gated as requires_confirmation --
# blocking enrichment the finder had just told the agent to run.
_SAFE_CATEGORIES: frozenset[str] = frozenset(
    {"investigation", "query", "utilities", "enrichment", "verification"}
)
# Read-only name substrings (not just prefixes) -- a lookup is a lookup wherever
# the verb sits. `ioc_search` / `domain_lookup` / `ip_reputation` are reads even
# though the safe verb isn't the prefix. Destructive name/category checks run
# first, so a `block_ioc` still resolves destructive.
_SAFE_NAME_SUBSTRINGS: tuple[str, ...] = (
    "search", "lookup", "reputation", "enrich", "_ioc", "ioc_",
    "geoip", "whois", "_context", "context_",
)
# Generic raw-HTTP passthrough ops -- classified by their HTTP method, not name.
_HTTP_PASSTHROUGH_OPS: frozenset[str] = frozenset(
    {"execute_api_request", "execute_api", "api_request", "make_rest_call",
     "generic_api_call", "invoke_api", "rest_api"}
)
# HTTP methods with no server-side side effect → safe to run / present without a
# confirm prompt. Everything else (POST/PUT/PATCH, or no method given) stays
# `unknown` so the human-in-the-loop confirm gate fires.
_SAFE_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})


def _op_risk(op_name: str, category: str | None,
             params: dict[str, Any] | None = None) -> str:
    """Return 'safe', 'destructive', or 'unknown'.

    Order (most reliable first): safe name prefix → safe; destructive name part
    → destructive; destructive category → destructive; raw-HTTP passthrough →
    classify by HTTP method (GET/HEAD/OPTIONS safe, DELETE destructive, else
    unknown); read-only name substring → safe; safe category → safe; else
    unknown. `unknown` is deliberate -- run_op's confirm gate prompts the human
    on it, so an op we can't prove read-only keeps a human in the loop.

    `params` (the resolved op inputs) is consulted only for HTTP passthrough
    ops, where the side-effect is the method, not the op name.
    """
    name_lower = op_name.lower()
    # A `get_`/`list_`/`search_`… prefix is the strongest read signal -- it wins
    # over an incidental destructive substring (e.g. `get_close_events`).
    if any(name_lower.startswith(p) for p in _SAFE_NAME_PREFIXES):
        return "safe"
    if any(p in name_lower for p in _DESTRUCTIVE_NAME_PARTS):
        return "destructive"
    cat_lower = category.lower() if category else ""
    if cat_lower in {c.lower() for c in _DESTRUCTIVE_CATEGORIES}:
        return "destructive"
    # Generic HTTP escape hatch: a GET is read-only by HTTP semantics; a POST/
    # PUT/PATCH (or unspecified) could mutate, so keep it gated. DELETE is a
    # mutation regardless.
    if name_lower in _HTTP_PASSTHROUGH_OPS or "api_request" in name_lower \
            or "rest_call" in name_lower:
        method = ""
        if isinstance(params, dict):
            method = str(params.get("method") or params.get("http_method")
                         or params.get("request_method") or "").strip().upper()
        if method in _SAFE_HTTP_METHODS:
            return "safe"
        if method == "DELETE":
            return "destructive"
        return "unknown"
    if any(s in name_lower for s in _SAFE_NAME_SUBSTRINGS):
        return "safe"
    if cat_lower in _SAFE_CATEGORIES:
        return "safe"
    return "unknown"


# ---------------------------------------------------------------------------
# get_connector_source
# ---------------------------------------------------------------------------
# TODO: Find and wire the DELETE endpoint for dev copies so we can clean up
# after fetching source. DELETE /api/integration/connector/development/entity/{dev_id}/
# returns 403 with current API-key auth -- needs an admin-scoped key or a
# different route. Until then, each connector accumulates at most one dev copy
# (FSR returns the same dev_id on repeat calls to edit_repo_connector).

# ---------------------------------------------------------------------------
# get_connector_icon
# ---------------------------------------------------------------------------
# In-process cache: connector name → {icon_small, icon_large, version}.
# Backed by the SQLite `connector_icons` sidecar table for persistence
# across process restarts. Icons are small base64 PNGs (~2-5 KB each)
# and never change for a given connector version.
_ICON_CACHE: dict[str, dict[str, Any]] = {}


def _ensure_icons_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS connector_icons (
            name        TEXT PRIMARY KEY,
            version     TEXT NOT NULL,
            icon_small  TEXT,
            icon_large  TEXT,
            fetched_at  INTEGER NOT NULL
        )"""
    )

@mcp.tool()
def get_connector_icon(connector: str) -> dict[str, Any]:
    """Return the connector's icon_small / icon_large as base64 PNG strings.

    Cache hierarchy:
      1. in-process dict (instant)
      2. `connector_icons` SQLite table (persists across restarts)
      3. live FSR `/api/integration/connectors/<name>/<version>/?format=json`
         (cold ~300 ms after the live client warms up; first call ~1.6 s
         due to TLS + auth handshake)

    Hit (3) → write through to (2) and (1).
    """
    cached = _ICON_CACHE.get(connector)
    if cached:
        return {"ok": True, "cached": "memory", **cached}

    # SQLite-backed cache lookup
    with _db() as conn:
        _ensure_icons_table(conn)
        row = conn.execute(
            "SELECT version, icon_small, icon_large FROM connector_icons WHERE name=?",
            (connector,),
        ).fetchone()
        if row:
            out = {
                "version": row["version"],
                "icon_small": row["icon_small"],
                "icon_large": row["icon_large"],
            }
            _ICON_CACHE[connector] = out
            return {"ok": True, "cached": "disk", **out}
        # Not cached -- need the version to address the live endpoint.
        ver_row = conn.execute(
            "SELECT version FROM connectors WHERE name=?", (connector,)
        ).fetchone()
    if not ver_row:
        return {"ok": False, "error": f"connector {connector!r} not found in store"}
    version = ver_row["version"]

    client = _shared._live_client()
    if client is None:
        return no_fsr_partial("the connector icon", error="FSR instance not configured")

    try:
        # FSR rejects GET on this endpoint ("Get method for this API
        # is forbidden, Please use POST method for same API"), so we
        # POST with an empty body -- same pattern as the rest of the
        # connector-detail callers in this module.
        detail = client.post(
            f"/api/integration/connectors/{connector}/{version}/?format=json", {}
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"live fetch failed: {exc}"}
    if not isinstance(detail, dict):
        return {"ok": False, "error": "unexpected response shape"}

    out = {
        "version": version,
        "icon_small": detail.get("icon_small"),
        "icon_large": detail.get("icon_large"),
    }
    # Persist for next time. Use INSERT OR REPLACE so a version bump
    # transparently overwrites the stale icon row.
    with _db() as conn:
        _ensure_icons_table(conn)
        conn.execute(
            """INSERT OR REPLACE INTO connector_icons
               (name, version, icon_small, icon_large, fetched_at)
               VALUES (?, ?, ?, ?, strftime('%s','now'))""",
            (connector, version, out["icon_small"], out["icon_large"]),
        )
        conn.commit()
    _ICON_CACHE[connector] = out
    return {"ok": True, "cached": "live", **out}


# In-process cache for connector configurations. Configs change rarely
# but can be added/removed by the user, so we don't persist to disk --
# a server restart re-syncs.
_CONFIG_CACHE: dict[str, list[dict[str, Any]]] = {}

@mcp.tool()
def list_connector_configurations(connector: str,
                                   refresh: bool = False) -> dict[str, Any]:
    """List the configurations the user has set up for `connector`.

    Source preference:
      1. in-process cache
      2. local `connectors.info_json` (captured at probe time --
         includes a full `configuration` array with config_id, name,
         default flag, the inline config dict, and live status)
      3. live FSR fetch via `connector_configs.list_configurations`

    `refresh=True` skips (1) and (2) and forces a live re-fetch -- use
    it after the user adds a configuration in another tab.
    """
    if not refresh and connector in _CONFIG_CACHE:
        return {"ok": True, "source": "memory",
                "configurations": _CONFIG_CACHE[connector]}

    if not refresh:
        # Prefer the locally-cached info_json -- instant, and we already
        # paid the network cost during the connector probe.
        try:
            with _db() as conn:
                row = conn.execute(
                    "SELECT info_json FROM connectors WHERE name=?",
                    (connector,),
                ).fetchone()
            if row and row["info_json"]:
                blob = json.loads(row["info_json"])
                raw = blob.get("configuration") or []
                configs = [
                    {"config_id": c.get("config_id"),
                     "name": c.get("name"),
                     "default": bool(c.get("default"))}
                    for c in raw
                ]
                if configs:
                    _CONFIG_CACHE[connector] = configs
                    return {"ok": True, "source": "sqlite",
                            "configurations": configs}
        except Exception:
            # Fall through to live fetch on any parse / DB hiccup.
            pass

    try:
        from connector_configs import list_configurations  # type: ignore
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"connector_configs unavailable: {exc}"}
    try:
        configs = list_configurations(connector)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"live fetch failed: {exc}"}
    _CONFIG_CACHE[connector] = configs
    return {"ok": True, "source": "live", "configurations": configs}

@mcp.tool()
def get_connector_source(connector: str, file: str = "operations.py") -> dict[str, Any]:
    """Fetch the Python source code for a connector from the live FSR instance.

    Returns the raw content of `operations.py` (or another file in the connector
    package -- `connector.py`, `info.json`, `release_notes.md`).

    **Use this sparingly** -- only when the op name and parameter schema are not
    sufficient to understand what the connector actually does (e.g. undocumented
    side effects, ambiguous return shape, or a newly added op with no description).

    **How it works:**
    FSR has no direct file-read API for installed connectors. This tool calls
    `POST /api/integration/connector/development/entity/{id}/` with
    `{edit_repo_connector: true}` to create a development copy, then reads the
    file from that copy.  The result is cached in the local reference store so
    subsequent calls return immediately without hitting the FSR instance again.

    On success: `{ok: true, source: "...", cached: bool}`
    On failure: `{ok: false, error: "..."}`
    """
    sys.path.insert(0, str(REPO_ROOT / "tooling"))
    try:
        from probes._env import get_client
    except ImportError:
        return {"error": "probes module not available"}

    # --- cache hit ---
    with _db() as conn:
        row = conn.execute(
            "SELECT source_code, version FROM connectors WHERE name=?", (connector,)
        ).fetchone()
        if row and row["source_code"] and file == "operations.py":
            return {"ok": True, "source": row["source_code"], "cached": True}
        version = row["version"] if row else None
    if not version:
        return {"ok": False, "error": f"connector '{connector}' not found in store"}

    client = get_client()
    if client is None:
        return no_fsr_partial("the connector source", error="FSR instance not configured")

    # --- Step 1: resolve the connector's numeric entity id ---
    try:
        detail = client.post(f"/api/integration/connectors/{connector}/{version}/?format=json", {})
        entity_id = detail.get("id") if isinstance(detail, dict) else None
    except Exception as exc:
        return {"ok": False, "error": f"could not resolve connector entity id: {exc}"}
    if not entity_id:
        return {"ok": False, "error": f"connector '{connector}' not found on FSR instance"}

    # --- Step 2: get or create the dev copy ---
    try:
        meta = client.post(
            f"/api/integration/connector/development/entity/{entity_id}/?format=json",
            {"edit_repo_connector": True},
        )
    except Exception as exc:
        return {"ok": False, "error": f"dev-copy creation failed: {exc}"}

    if not isinstance(meta, dict):
        return {"ok": False, "error": f"unexpected response from dev-copy endpoint: {meta!r:.200}"}

    dev_id = meta.get("id")
    if not dev_id:
        return {"ok": False, "error": "dev-copy response missing entity id"}

    # Derive the dev directory name from the tree key
    tree = meta.get("tree", {})
    dev_dir = next(iter(tree), None)
    if not dev_dir:
        # Fallback: construct it from name + version
        version_str = meta.get("version", "")
        dev_dir = f"{connector}_{version_str.replace('.', '_')}_dev"

    # --- Step 2: fetch the file ---
    xpath = f"/{dev_dir}/{file}"
    try:
        file_resp = client.post(
            f"/api/integration/connector/development/entity/{dev_id}/files/?format=json",
            {"xpath": xpath},
        )
    except Exception as exc:
        return {"ok": False, "error": f"file fetch failed (xpath={xpath}): {exc}"}

    if isinstance(file_resp, dict):
        content = file_resp.get("fileContent")
    elif isinstance(file_resp, str):
        content = file_resp
    else:
        return {"ok": False, "error": f"unexpected file response type: {type(file_resp).__name__}"}

    if not content:
        return {"ok": False, "error": f"empty response for {xpath}"}

    # --- Cache operations.py ---
    if file == "operations.py":
        with sqlite3.connect(_shared.DB_PATH) as conn:
            conn.execute(
                "UPDATE connectors SET source_code=? WHERE name=?",
                (content, connector),
            )

    return {"ok": True, "source": content, "cached": False}


# ---------------------------------------------------------------------------
# get_step_type
# ---------------------------------------------------------------------------

# Friendly YAML short names → canonical FSR step type names: the compiler's
# own map. A hand-kept copy here lagged it by nine types (api_endpoint,
# send_email, delete_record, start_on_delete, ...), so get_step_type told the
# model those types did not exist while the compiler accepted them.
from ..compiler.resolver._constants import SHORT_TYPE_TO_FSR  # noqa: E402

_SHORT_TO_CANONICAL: dict[str, str] = dict(SHORT_TYPE_TO_FSR)


# ── Build the inputs_shape text dynamically from the single source of truth ──
def _build_inputs_shape_text() -> str:
    """Generate the inputs_shape docstring from the validator's actual kind set.

    This ensures the taught enum can never drift from the enforcing one. The
    PicklistMixin._INPUT_FIELD_KINDS dict is the single source of truth;
    this function builds prose from its keys.
    """
    from ..compiler.resolver.picklists import PicklistMixin

    kinds = sorted(PicklistMixin._INPUT_FIELD_KINDS.keys())
    kinds_str = ", ".join(kinds)
    return (
        f"list of {{name, kind, label?, tooltip?, required?, default?, "
        f"options?}} -- kind is one of: {kinds_str}. After "
        "the operator submits, fields are read at "
        "`vars.steps.<step_name>.input.<name>`. `kind: select` "
        "requires `options:` (list of strings or jinja that resolves "
        "to a list). Prefer the most specific kind for typed values "
        "(ipv4 over text for IP addresses, etc.)."
    )


_INPUTS_SHAPE_TEXT = _build_inputs_shape_text()


# ── The COMPLETE, compact input-field reference, generated from the compiler ──
def _build_input_fields_reference() -> str:
    """The full `inputs:` field reference, rendered from the compiler's single
    source of truth so it can never drift from what the resolver accepts.

    Everything here is derived, nothing hand-copied:
      - kind -> UI title / formType       : PicklistMixin._INPUT_FIELD_KINDS / _TITLE
      - which kinds need options:/picklist:/module: : derived from each row
      - the visible_when: operators         : normalizers._VISIBLE_WHEN_OPS
      - which kinds need a data source       : normalizers._TRIGGER_INPUT_NEEDS_SOURCE

    It opens with the same `kind is one of: ...` enum sentence the slim
    inputs_shape note used, so the discovery <-> validator sync test keeps a
    single pattern to anchor on.
    """
    from ..compiler.resolver.normalizers import (
        _TRIGGER_INPUT_NEEDS_SOURCE,
        _VISIBLE_WHEN_OPS,
    )
    from ..compiler.resolver.picklists import PicklistMixin

    kinds = PicklistMixin._INPUT_FIELD_KINDS
    titles = PicklistMixin._INPUT_FIELD_TITLE
    kinds_str = ", ".join(sorted(kinds))

    def _extra_key(spec: dict) -> str:
        if spec.get("formType") == "dynamicList":
            return "`options:`"
        if spec.get("dataType") in ("picklist", "multiselectpicklist"):
            return "`picklist:`"
        if spec.get("dataType") == "lookup":
            return "`module:`"
        return "—"

    def _receives(spec: dict) -> str:
        if spec.get("dataType") == "datetime":
            return "epoch int"
        return {
            "string": "string", "integer": "integer", "number": "number",
            "boolean": "boolean", "object": "object", "array": "list",
            "picklists": "picklist value(s)", "lookup": "record",
        }.get(spec.get("type"), str(spec.get("type")))

    lines = [
        # Enum sentence first -- the sync test anchors on `kind is one of: ...`.
        f"Each entry: `{{name, kind, label?, tooltip?, required?, default?}}` "
        f"plus the per-kind key below. kind is one of: {kinds_str}.",
        "",
        "Read the submitted value at `vars.input.params.<name>` (a `type: "
        "start` record action) or `vars.steps.<step>.input.<name>` (after a "
        "`manual_input`).",
        "",
        "| kind | UI field | needs | receives |",
        "|---|---|---|---|",
    ]
    for kind in sorted(
        kinds,
        key=lambda k: (kinds[k].get("dataType", ""),
                       kinds[k].get("formType", ""), k),
    ):
        spec = kinds[kind]
        lines.append(
            f"| `{kind}` | {titles.get(kind, kind)} | "
            f"{_extra_key(spec)} | {_receives(spec)} |"
        )

    needs = ", ".join(f"`{k}`" for k in sorted(_TRIGGER_INPUT_NEEDS_SOURCE))
    ops = ", ".join(f"`{o}`" for o in _VISIBLE_WHEN_OPS)
    lines += [
        "",
        f"**Needs a data source:** {needs} — `picklist`/`multiselectpicklist` "
        "take `picklist:` (an FSR picklist name), `lookup` takes `module:`. "
        "`select`/`multiselect` take `options:` (a list, or jinja that resolves "
        "to one). These are compile-time errors when missing.",
        f"**`visible_when:` operators:** {ops} (`in`/`nin` take a list; "
        "`isnull: true`). One condition, a list (ANDed), or "
        "`{logic: OR, conditions: [...]}`.",
    ]
    return "\n".join(lines)


_INPUT_FIELDS_REFERENCE = _build_input_fields_reference()


# Friendly authoring forms the compiler resolver normalizes. The AI
# should prefer these over the wire form when both work -- they're
# shorter, more readable, and harder to malform. Keys that aren't in
# the friendly schema are rejected by the resolver. Coverage matches
# every short type the resolver handles in compiler.resolver.
_FRIENDLY_FORMS: dict[str, dict[str, Any]] = {
    "start": {
        "accepted_keys": ["module", "modules", "button_label",
                          "requires_record", "run_mode", "inputs"],
        "inputs_shape": _INPUTS_SHAPE_TEXT,
        "note": (
            "Manual / designer trigger: it runs only when someone clicks "
            "it. If the playbook should fire BY ITSELF when a record is "
            "created, updated, or deleted, this is the wrong type -- use "
            "`start_on_create`, `start_on_update`, or `start_on_delete` "
            "(get_step_type on that name), whose `when:` filters records. "
            "With NO `module:` it's a pure "
            "designer trigger. With a `module:` set it becomes a "
            "record-context Execute action -- `button_label:` is what the "
            "user sees in the Execute menu (NOT the step name). "
            "`run_mode: per_record` (default) or `once_for_all`. An optional "
            "`inputs:` list (below) prompts the operator; values arrive at "
            "`vars.input.params.<name>`. Keys go at the step level (no "
            "`arguments:` wrapper)."
        ),
        "example": {
            "type": "start",
            "name": "Run",
            "module": "alerts",
            "button_label": "Enrich This Alert",
            "run_mode": "per_record",
        },
    },
    "start_on_create": {
        "accepted_keys": ["module", "modules", "when"],
        "note": (
            "Auto-fires whenever a record is created in `module`. "
            "Optional `when:` filters by post-write field state."
        ),
        "when_shape": (
            "{logic: AND|OR, filters: [{field, op, value?}, ...]} -- "
            "use string-typed fields or `op: changed` (changed only on "
            "start_on_update); LIKE against picklist fields will not match."
        ),
        "example": {
            "type": "start_on_create",
            "module": "alerts",
            "when": {
                "logic": "AND",
                "filters": [{"field": "name", "op": "contains",
                             "value": "phish"}],
            },
        },
    },
    "start_on_update": {
        "accepted_keys": ["module", "modules", "when"],
        "note": (
            "Auto-fires whenever a record in `module` is updated. "
            "`op: changed` lets you fire only when a specific field "
            "changed value (no `value:` needed)."
        ),
        "example": {
            "type": "start_on_update",
            "module": "alerts",
            "when": {
                "logic": "AND",
                "filters": [{"field": "status", "op": "changed"}],
            },
        },
    },
    "start_on_delete": {
        "accepted_keys": ["module", "modules", "when"],
        "note": (
            "Auto-fires after a record in `module` is deleted; the deleted "
            "record(s) arrive at `vars.input.records`. `when:` filters match "
            "the record as it was before the delete."
        ),
        "example": {
            "type": "start_on_delete",
            "module": "alerts",
            "when": {
                "logic": "AND",
                "filters": [{"field": "name", "op": "contains",
                             "value": "phish"}],
            },
        },
    },
    "api_endpoint": {
        "accepted_keys": ["route", "authentication_methods"],
        "note": (
            "Trigger that exposes the playbook as an HTTP endpoint at "
            "`POST /api/triggers/1/<route>`. Token-based auth is the default "
            "(leave `authentication_methods` out); `[\"anonymous\"]` is No "
            "Auth, `[\"Basic\"]` is HTTP Basic. The request body and query "
            "params arrive at `vars.steps.<Step_Name>.input.params.api_body` "
            "and `.api_params`."
        ),
        "example": {"type": "api_endpoint", "name": "Start",
                    "route": "lookup_ip"},
    },
    "send_email": {
        "accepted_keys": ["to", "subject", "body", "from", "cc", "bcc",
                          "attachments", "config"],
        "note": (
            "Sends mail through the box's SMTP connector (no connector:/"
            "operation: needed). `to`/`cc`/`bcc` are lists; `from`, `cc`, "
            "`bcc` and `attachments` are optional."
        ),
        "example": {
            "type": "send_email",
            "name": "Notify Team",
            "to": ["soc@example.com"],
            "subject": "Alert: {{ vars.input.records[0].name }}",
            "body": "Please review this alert.",
        },
    },
    "delete_record": {
        "accepted_keys": ["record", "module", "record_id", "query",
                          "show_deleted"],
        "note": (
            "Deletes records. Exactly one target: `record:` (an IRI such as "
            "`{{ vars.input.records[0]['@id'] }}`), or `module:` + "
            "`record_id:`, or `module:` + `query: {logic, filters}` for a "
            "bulk delete. Step-level `filters:`/`logic:` are rejected -- "
            "they go inside `query:`. A bulk filter the platform rejects "
            "deletes nothing and still reports success, so check the count."
        ),
        "example": {
            "type": "delete_record",
            "name": "Delete Alert",
            "record": "{{ vars.input.records[0]['@id'] }}",
        },
    },
    "utilities": {
        "accepted_keys": ["operation", "params", "config"],
        "note": (
            "Shorthand for `connector: cyops_utilities` -- the built-in "
            "utility ops (make_cyops_request, ip_cidr_check, "
            "markdown_to_html, ...). Find the op and its params with "
            "find(kind='operation', connector='cyops_utilities') and "
            "get_op_schema; params go under `params:`."
        ),
        "example": {
            "type": "utilities",
            "name": "Is Internal",
            "operation": "ip_cidr_check",
            "params": {"ip_address": "{{ vars.input.records[0].sourceIp }}",
                       "cidr": "10.0.0.0/8"},
        },
    },
    "create_task": {
        "accepted_keys_step_level": ["resource"],
        "note": (
            "Creates a record in the tasks module. `resource:` holds the "
            "task fields (name, description, status, priority, dueBy, ...)."
        ),
        "example": {
            "type": "create_task",
            "name": "Create Task",
            "resource": {"name": "Review suspicious IP",
                         "description": "Raised by the playbook."},
        },
    },
    "set_variable": {
        "accepted_keys_step_level": ["vars", "message", "record"],
        "shape": (
            "Variables go under a step-level `vars:` mapping. Optional "
            "`message:` posts a comment to the triggered record's "
            "collaboration panel; `record:` is only needed when the "
            "playbook has no triggered record."
        ),
        "message_block": {
            "shape": (
                "Optional sibling of `vars:` at the step level. Posts a "
                "comment / Action Log entry to a record. If the playbook "
                "was triggered on a record, FSR auto-attaches the message "
                "and `record(s):` may be omitted. Otherwise supply "
                "`record:` (single IRI / Jinja) or `records:` (list)."
            ),
            "accepted_keys": [
                "content", "tags", "type", "thread", "record", "records",
            ],
            "keys": {
                "content": (
                    "required string; plain text auto-wraps in <p>…</p>, "
                    "or pass an HTML fragment for rich formatting."
                ),
                "tags": (
                    "optional list of tag names or `/api/3/tags/<slug>` "
                    "IRIs; friendly names are resolved at import."
                ),
                "type": (
                    "optional -- 'comment' (default), or a "
                    "full `/api/3/picklists/<uuid>` IRI from the "
                    "'Comment Type' picklist."
                ),
                "thread": (
                    "optional bool; true keeps the comment threaded "
                    "with prior automated messages on the record."
                ),
                "record": (
                    "single record IRI or Jinja string. Use when the "
                    "playbook has no triggered-record context."
                ),
                "records": (
                    "list of record IRIs (or a Jinja list expression). "
                    "Use to post the same message to multiple records."
                ),
            },
            "example": {
                "message": {
                    "content": "<p>Verdict: {{ vars.verdict }}</p>",
                    "tags": ["automation", "verdict"],
                    "type": "comment",
                    "thread": True,
                },
            },
        },
        "example": {
            "type": "set_variable",
            "name": "Stash Inputs",
            "vars": {
                "source_ip": "{{ vars.input.records[0].sourceIp }}",
                "verdict": "pending",
            },
            "message": {
                "content": "Triaging {{ vars.input.records[0].sourceIp }}",
                "tags": ["automation"],
            },
        },
        "do_not_use": [
            "set: / values: / variables: at step level -- only `vars:` is "
            "the recognized sugar key",
            "putting message:{} keys under arguments: -- `message:` is a "
            "step-level sibling of `vars:`",
        ],
    },
    "decision": {
        "accepted_keys": ["conditions"],
        "shape": (
            "`conditions:` lives at the step level. Do NOT wrap it in "
            "`arguments:` -- the compiler rejects the wrapper (hoist every "
            "step argument to the step level). Each non-default entry has "
            "`display`, `when`, `next`. Exactly one entry must be the "
            "default (`default: true`, no `when`) and supply `next:` for "
            "the else branch. Do NOT use a step-level `branches:` dict -- "
            "the parser hard-errors on it."
        ),
        "example": {
            "type": "decision",
            "name": "Score Check",
            "conditions": [
                {"display": "Critical",
                 "when": "{{ vars.score > 50 }}",
                 "next": "Set Critical"},
                {"display": "Else", "default": True, "next": "Set Low"},
            ],
        },
        "do_not_use": [
            "step-level `branches:` dict -- write `next:` on each "
            "conditions[] entry instead",
            "bare step-level `next:` -- declare an explicit `default: true` "
            "row in `conditions:` and put `next:` on it",
        ],
    },
    "connector": {
        "accepted_keys": ["connector", "operation", "config", "params",
                          "agent", "version"],
        "note": (
            "Always look up the operation first via "
            "find_operation/get_op_schema -- `params` keys are validated "
            "against the operation_params catalog. `config: \"\"` "
            "selects the default connector configuration."
        ),
        "step_outputs": (
            "A connector result is an ENVELOPE: the operation's output "
            "sits under `data`, with `status`/`message` as siblings. So "
            "reference an output field as "
            "`vars.steps.<step_name>.data.<key>` -- NOT "
            "`vars.steps.<step_name>.<key>` (that reads the envelope, "
            "which has no <key> and renders empty). <key> is a field from "
            "the op's `output_schema` (get_op_schema). <step_name> is the "
            "step's display NAME with spaces → underscores (NOT the YAML "
            "id:). E.g. a step named `Convert Time` whose op returns "
            "`{minutes: 180}` → `vars.steps.Convert_Time.data.minutes`."
        ),
        "example": {
            "type": "connector",
            "name": "Query VirusTotal",
            "connector": "virustotal",
            "operation": "query_ip",
            "config": "",
            "params": {"ip": "{{ vars.input.params.ip }}"},
        },
        # Beside the example, not in it: copied into a step it rode to the
        # wire as an argument FSR ignores.
        "output_ref_example": "{{ vars.steps.Query_VirusTotal.data.reputation }}",
    },
    "stop": {
        "accepted_keys": [],
        "example": {"type": "stop", "name": "End"},
        "note": (
            "Terminal no-op step. Use as a decision-branch terminator "
            "instead of dangling steps or filler set_variable."
        ),
    },
    "end": {
        "accepted_keys": [],
        "example": {"type": "end", "name": "End"},
        "note": "Alias for stop.",
    },
    "find_record": {
        "accepted_keys": ["module", "filters", "limit", "logic",
                          "relationships", "partial"],
        "note": (
            "Flat `filters:` / `limit:` / `logic:` are friendly keys that "
            "compile to the wire `query:` envelope (a raw `query:` is still "
            "accepted for back-compat). Keys go at the step level (no "
            "`arguments:` wrapper). The output is a plain LIST of records "
            "(live-verified on 8.0, with or without `partial:`): "
            "`vars.steps.<Name>[0]['@id']`, `vars.steps.<Name> | length`, or "
            "`for_each` over `vars.steps.<Name>`. NOT `.records` and NOT "
            "`['hydra:member']` -- both render empty. `partial: true` "
            "returns the first page only. Filters use `operator:` (trigger "
            "`when:` filters use `op:`)."
        ),
        "filters_shape": (
            "list of {field, operator, value} -- operator is one of "
            "eq/neq/gt/gte/lt/lte/in/contains/like. `logic: AND|OR` "
            "(default AND) joins them; `limit:` caps results (default 30)."
        ),
        "example": {
            "type": "find_record",
            "name": "find",
            "module": "indicators",
            "filters": [{"field": "value", "operator": "eq",
                         "value": "{{ vars.input.params.indicator }}"}],
            "limit": 30,
            "logic": "AND",
            "partial": True,
        },
    },
    "create_record": {
        "accepted_keys": ["module", "fields", "operation", "is_upsert"],
        "note": (
            "`module:` (required) is the friendly module name (alerts, "
            "incidents, indicators, ...) -- compiler converts to the IRI "
            "form. `fields:` is a flat dict of {field: value} (the friendly "
            "alias for the wire `resource:` key). Keys go at the step level "
            "(no `arguments:` wrapper)."
        ),
        "example": {
            "type": "create_record",
            "name": "Create alert",
            "module": "alerts",
            "fields": {
                "name": "Phishing - {{ vars.input.params.subject }}",
                "severity": "{{ 'High' | picklist('severity') }}",
            },
        },
    },
    "update_record": {
        "accepted_keys": ["module", "record", "fields", "operation"],
        "note": (
            "`module:` names the module being updated. `record:` is the "
            "RECORD IRI to update -- usually "
            "`\"{{ vars.input.records[0]['@id'] }}\"`. `fields:` is a flat "
            "dict of {field: value} to set (the friendly alias for the wire "
            "`resource:` key). Keys go at the step level (no `arguments:` "
            "wrapper)."
        ),
        "example": {
            "type": "update_record",
            "name": "Update alert severity",
            "module": "alerts",
            "record": "{{ vars.input.records[0]['@id'] }}",
            "fields": {
                "severity": "{{ 'Critical' | picklist('severity') }}",
            },
        },
    },
    "delay": {
        "accepted_keys": ["seconds", "minutes", "hours", "days"],
        "note": (
            "Pauses the playbook for the given duration. Provide one or "
            "more units at the step level (no `arguments:` wrapper); the "
            "compiler sums them."
        ),
        "example": {
            "type": "delay",
            "name": "Wait",
            "minutes": 5,
        },
    },
    "manual_input": {
        "accepted_keys": ["title", "description", "inputs", "assign_to",
                          "email"],
        "accepted_keys_step_level": ["options"],
        "shape": (
            "Prompt body keys (title, description, inputs) and optional "
            "`assign_to:` / `email:` go at the STEP LEVEL (no `arguments:` "
            "wrapper). Branch buttons go under a STEP-LEVEL `options:` list. "
            "Each option carries its own `next:` -- do not use a step-level "
            "`branches:` dict."
        ),
        "assign_to_shape": (
            "route the prompt to a team or person: `assign_to: {team: "
            "\"SOC Team\"}` or `{person: \"admin\"}`, or "
            "`{record_field: true}` to use the triggered record's owner. A "
            "team NAME is resolved to the wire shape `[{iri, teamname}]` "
            "against the warmed `teams` table -- an unknown name is a compile "
            "error, not a silently unowned gate. A team IRI also works."
        ),
        "email_shape": (
            "notify the assignee by email: `email: {enabled: true, subject: "
            "\"...\", recipients: [...], body: \"...\"}`."
        ),
        "options_shape": (
            "list of {display, next, primary?} dicts (`option:` is accepted as "
            "a synonym -- the parser rewrites the surface key `display` to "
            "the wire key `option`). The first option "
            "is treated as primary unless another carries `primary: true`."
        ),
        "inputs_shape": _INPUTS_SHAPE_TEXT,
        "example": {
            "type": "manual_input",
            "name": "Triage Decision",
            "title": "Confirm triage",
            "description": "Review the alert details and approve.",
            "assign_to": {"team": "SOC Team"},
            "inputs": [
                {"name": "comment", "kind": "textarea",
                 "label": "Analyst comment", "required": True},
                {"name": "severity", "kind": "select",
                 "label": "Severity",
                 "options": ["Low", "Medium", "High"]},
            ],
            "options": [
                {"display": "Approve", "primary": True, "next": "Act"},
                {"display": "Reject", "next": "Drop"},
            ],
        },
        "do_not_use": [
            "step-level `branches:` dict -- put `next:` on each option",
            "`options:` nested under `arguments:` -- it must be at the "
            "step level (the parser hard-errors on this)",
            "type: textarea / single-select / free-text (no such dispatch -- "
            "use `inputs: [{kind: textarea, ...}]` for a textarea field)",
            "label, message (not valid keys -- use title/description)",
            "timeout (FSR ignores it)",
            "vars.steps.<id>.input.choice (does not exist; the option's "
            "`next:` is what routes the playbook)",
        ],
    },
    "code_snippet": {
        "accepted_keys": ["code", "config"],
        "note": (
            "`code:` is the Python body. `config:` is an optional named "
            "code-snippet connector config; defaults to the default config."
        ),
        "example": {
            "type": "code_snippet",
            "name": "Compute",
            "code": "result = inputs['x'] * 2",
        },
    },
    "workflow_reference": {
        "accepted_keys": ["target", "workflowReference", "arguments"],
        "note": (
            "Either `target: <playbook_name>` (resolved within the same "
            "collection) OR `workflowReference: /api/3/workflows/<uuid>` "
            "for cross-collection refs. `arguments:` keys must match the "
            "target's declared `parameters:` list. Child output is at "
            "`vars.steps.<call_step_name>.<key>` -- does NOT auto-merge "
            "into parent vars."
        ),
        "example": {
            "type": "workflow_reference",
            "name": "Call Score Multiplier",
            "target": "FSRPB Score Multiplier",
            "arguments": {"score": "{{ vars.input.params.base_score }}"},
        },
    },
    "approval": {
        "accepted_keys": ["resource", "response_mapping", "timeout",
                          "collection"],
        "note": (
            "Legacy human-approval step. Keys go at the step level (no "
            "`arguments:` wrapper). `resource:` is the approval-record body "
            "(the compiler defaults `collection:` to `approvals`); set "
            "`approvaldescription:` for the prompt text, and optionally "
            "`assignedTo` / `owners`. `timeout:` (seconds) and "
            "`response_mapping:` pass through. "
            "PREFER a `manual_input` step with `is_approval: true` for a new "
            "approval gate: `type: approval` creates an approval record but "
            "no manual-wf-input, so it is NOT programmatically resumable "
            "(the run pauses and cannot be answered via the API)."
        ),
        "resource_shape": (
            "{approvaldescription: \"Approve?\", assignedTo?: [<team/person "
            "IRI>], owners?: [...]}"
        ),
        "example": {
            "type": "approval",
            "name": "Manager Approval",
            "resource": {
                "approvaldescription": "Approve blocking {{ vars.input.params.ip }}?",
            },
        },
    },
}


# Reverse lookup: canonical FSR name → friendly short name. Built once
# so get_step_type can slim responses regardless of which spelling the
# caller used (the agent often passes the canonical name it saw in a
# corpus row, not the friendly form).
_CANONICAL_TO_SHORT: dict[str, str] = {}
for _short, _canon in _SHORT_TO_CANONICAL.items():
    # First short per wire type wins: `Connectors` is `connector`, never one
    # of the connector-family aliases (stop, end, utilities, delete_record).
    _CANONICAL_TO_SHORT.setdefault(_canon, _short)


# Things the model asks `get_step_type` for that are real FortiSOAR concepts
# but NOT step types. Looping is a *property* of any step; scheduling is a
# platform feature outside the playbook document. Both used to fall through to
# the difflib arm, which answered `for_each` with nothing and `schedule` with
# "did you mean set_variable?" -- a wrong lead the model then chases, because
# a suggestion reads as an answer.
#
# So answer the CONCEPT, the way find_operation answers a missed op with the
# nearest real ones: say what the thing actually is, show the YAML, and name
# the tool/section that carries the detail. Keys are matched after the step
# type lookup misses, so a real step type can never be shadowed.
_STEP_CONCEPTS: dict[str, dict[str, Any]] = {
    "for_each": {
        "aliases": ("foreach", "for", "loop", "loops", "looping", "iterate",
                    "iteration", "each", "repeat", "while"),
        "concept": "step property, not a step type",
        "message": (
            "Looping is not a step type in FortiSOAR -- it is the `for_each:` "
            "key, which ANY step can carry to run once per element of a list. "
            "There is no loop step to add and no loop to close."
        ),
        "yaml": (
            "- name: Block Each IP\n"
            "  type: connector\n"
            "  connector: fortigate-firewall\n"
            "  operation: block_ip_new\n"
            "  params:\n"
            "    ip_addresses: \"{{ vars.item }}\"\n"
            "  for_each:\n"
            "    item: \"{{ vars.steps.fetch.records }}\"  # required: a list\n"
            "    parallel: false        # optional; true only with no shared state\n"
            "    max_parallel: 5        # optional; cap concurrent iterations\n"
            "    condition: \"\"          # optional Jinja filter per element\n"
            "    break_loop: \"\"         # optional; truthy stops the loop\n"
        ),
        "notes": [
            "the current element is always `vars.item` "
            "(`vars.item.<field>` for object elements)",
            "`for_each.item` must evaluate to a list, not a single record",
            "`__bulk: true` (+ `batch_size`) bypasses on-create/on-update "
            "triggers -- high-volume feeds only",
        ],
        "see": "AUTHORING.md 'Looping a step over a list (for_each)'",
    },
    "schedule": {
        "aliases": ("scheduled", "scheduling", "cron", "recurring", "timer",
                    "periodic", "interval", "every_day", "daily"),
        "concept": "platform feature, not a step type",
        "message": (
            "A playbook is not scheduled from inside itself -- there is no "
            "schedule step. Give it a plain `start` trigger and schedule THAT "
            "playbook from the platform (Automation > Schedules), which runs "
            "it on a cron. The step type's own description says it: "
            "'Triggered from another playbook using a Reference Playbook step "
            "or from a schedule.'"
        ),
        "yaml": (
            "- name: Start\n"
            "  type: start          # referenced/scheduled trigger\n"
            "  next: Do The Work\n"
        ),
        "notes": [
            "for time-based waiting INSIDE a run, that is the `delay` step "
            "(`seconds`/`minutes`/`hours`/`days`) -- call "
            "get_step_type('delay')",
            "to fire on record activity instead of a clock, use "
            "`start_on_create` / `start_on_update` / `start_on_delete`",
            "the schedule itself lives on the appliance, not in this YAML, so "
            "it is created after the playbook is pushed",
        ],
        "see": "AUTHORING.md 'Top-level shape' (trigger steps)",
    },
}

_CONCEPT_LOOKUP: dict[str, str] = {}
for _key, _spec in _STEP_CONCEPTS.items():
    _CONCEPT_LOOKUP[_key] = _key
    for _alias in _spec["aliases"]:
        _CONCEPT_LOOKUP[_alias] = _key


def _concept_answer(name: str) -> dict[str, Any] | None:
    """Answer a NOT-a-step-type question, or None if it isn't one of them."""
    key = _CONCEPT_LOOKUP.get(name.strip().lower().replace("-", "_")
                              .replace(" ", "_"))
    if key is None:
        return None
    spec = _STEP_CONCEPTS[key]
    return {
        "ok": True,
        "not_a_step_type": True,
        "query": name,
        "concept": key,
        "kind": spec["concept"],
        "message": spec["message"],
        "yaml": spec["yaml"],
        "notes": spec["notes"],
        "see": spec["see"],
    }


# Longest note the slim get_step_type page shows in full.
_NOTE_CAP = 700


def _render_step_type_md(short: str, ff: dict, st_row: dict) -> str:
    """Compact markdown for a step type. Replaces the nested
    friendly_form JSON with a single annotated YAML skeleton + the
    facts that aren't already in the YAML."""
    canonical = st_row.get("name") or _SHORT_TO_CANONICAL.get(short, short)
    label = st_row.get("label") or canonical
    lines = [f"# step type: {short}  (canonical: `{canonical}` · {label})"]

    note = ff.get("note") or ff.get("shape")
    if note:
        note = " ".join(note.split())
        # A cap, not a cut: the 320-char cut ended find_record's note at
        # "`partial: true` ret..." and hid start's and approval's guidance.
        # test_get_step_type_covers_compiler_types keeps every note under it.
        if len(note) > _NOTE_CAP:
            note = note[:_NOTE_CAP - 3].rstrip() + "..."
        lines.append("")
        lines.append(note)

    yaml_ex = ff.get("yaml_example")
    if yaml_ex:
        lines.append("")
        lines.append("## skeleton")
        lines.append("```yaml")
        lines.append(yaml_ex.rstrip())
        lines.append("```")

    # Output-read hint when present (manual_input style steps consume
    # input via `vars.steps.<name>.input.*`).
    for k in ("reads_outputs_at", "reads_inputs_at"):
        if ff.get(k):
            lines.append("")
            lines.append(f"reads at: `{ff[k]}`")
            break

    # Surface single-string supplementary shapes the friendly_form
    # carries -- `inputs_shape` for manual_input documents the `kind:`
    # enum, `when_shape` for start_on_* documents the filter object,
    # etc. Nested-dict extras (`message_block`) are too detailed for
    # slim mode and stay verbose-only.
    # `inputs_shape` is a flag that this step takes an `inputs:` form; its
    # complete reference is rendered as its own `## input fields` section
    # (generated from the compiler constants), so skip the collapsed note.
    if ff.get("inputs_shape"):
        lines.append("")
        lines.append("## input fields")
        lines.append(_INPUT_FIELDS_REFERENCE)

    skip = {"note", "shape", "example", "yaml_example",
            "accepted_keys", "accepted_keys_arguments",
            "accepted_keys_step_level", "do_not_use",
            "inputs_shape",
            "reads_outputs_at", "reads_inputs_at"}
    extras: list[tuple[str, str]] = []
    for k, val in ff.items():
        if k in skip or not isinstance(val, str):
            continue
        extras.append((k, " ".join(val.split())))
    if extras:
        lines.append("")
        lines.append("## notes")
        for k, val in extras:
            lines.append(f"- **{k}**: {val}")

    pitfalls = ff.get("do_not_use") or ff.get("pitfalls")
    if isinstance(pitfalls, list) and pitfalls:
        lines.append("")
        lines.append("## pitfalls")
        for p in pitfalls:
            lines.append(f"- {p}")

    return "\n".join(lines)


def _render_yaml_example(example: Any) -> str | None:
    """Render a friendly_form `example` dict as a YAML string.

    Authoring is YAML; the agent translating a Python/JSON dict to YAML
    is exactly where indentation and scalar-quoting bugs creep in.
    Pre-rendering removes that step.
    """
    if not isinstance(example, dict):
        return None
    try:
        import yaml as _yaml
        return _yaml.safe_dump(
            example,
            default_flow_style=False,
            sort_keys=False,
            allow_unicode=True,
        ).rstrip() + "\n"
    except Exception:  # noqa: BLE001
        return None


# Inject `yaml_example` next to every `example` so the agent can copy
# the YAML form directly. Done at import time so the cost is paid once.
for _entry in _FRIENDLY_FORMS.values():
    _ex = _entry.get("example")
    if _ex is not None:
        _y = _render_yaml_example(_ex)
        if _y:
            _entry["yaml_example"] = _y

def _to_authoring_step(snippet: Any) -> Any:
    """A corpus step is stored in the native wire shape -- ``{name, arguments:
    {...}}``. The author must never see the ``arguments:`` wrapper: the compiler
    rejects it for every step (hoist each argument to the step level), so an
    example that keeps it teaches a shape the draft gate fails. Return the step
    in authoring shape, reusing the decompiler's Phase-G hoist so there is one
    source of truth for how a wire step flattens. A non-dict snippet, or one
    with no wrapper, passes through unchanged; a corpus oddity that the hoist
    cannot handle is returned as-is rather than failing the read."""
    if not isinstance(snippet, dict) or "arguments" not in snippet:
        return snippet
    try:
        from fsr_playbooks.compiler.decompiler import _EDITOR_NOISE_KEYS, _hoist_args
        out = {k: v for k, v in snippet.items() if k != "arguments"}
        _hoist_args(out, {"arguments": snippet["arguments"]})
        # Utility / child-playbook steps nest `arguments.arguments`, so one hoist
        # can leave a wrapper behind. Flatten until none remains -- the authoring
        # form has no `arguments:` at any depth. Bounded by the finite nesting.
        for _ in range(8):
            if "arguments" not in out:
                break
            inner = out.pop("arguments")
            if not isinstance(inner, dict):
                break
            for k, v in inner.items():
                out.setdefault(k, v)
        for _noise in _EDITOR_NOISE_KEYS:
            out.pop(_noise, None)
    except Exception:
        return snippet
    return out


@mcp.tool()
def get_step_type(name: str, verbose: bool = False) -> dict[str, Any]:
    """Schema and examples for a NON-connector playbook step type --
    set_variable, decision, manual_input, for_each, delay, and friends. Use
    the `friendly_form` block it returns: that is the YAML our compiler
    actually accepts, and it is what you should author against rather than
    the wire-format args_schema_json. NOT for connector steps -- those are
    find(kind='connector') → find(kind='operation') → get_op_schema. Slim by default;
    verbose=True dumps corpus examples and is rarely needed.

    `name` can be the friendly YAML short type (`manual_input`,
    `set_variable`, `decision`, ...) or the canonical FSR name
    (`ManualInput`, `SetVariable`, `Decision`). Friendly short names
    map to their canonical form. The response includes a
    `friendly_form` block with the YAML-author-facing schema (the
    keys our compiler accepts) -- prefer that over the wire-format
    `args_schema_json` when authoring YAML.

    By default the response is slim (~1-2 KB): the friendly_form
    suffices for authoring and raw corpus examples are omitted. Pass
    `verbose=True` for the full corpus dump (3 examples, no caps) --
    only useful when debugging an unusual case the friendly_form
    doesn't cover.
    """
    short = name
    canonical = _SHORT_TO_CANONICAL.get(name, name)
    with _db() as conn:
        rows = _rows(
            conn,
            """SELECT * FROM step_types
               WHERE name = ?
                  OR name LIKE '%'||?||'%'
               ORDER BY (name=?) DESC
               LIMIT 1""",
            (canonical, canonical, canonical),
        )
        if not rows:
            rows = _rows(
                conn,
                "SELECT * FROM step_types WHERE name LIKE '%'||?||'%' LIMIT 1",
                (canonical,),
            )
        if not rows:
            # Before guessing at a typo: is this a real concept that simply
            # isn't a step type? `for_each` and `schedule` are the two the
            # model asks for, and a near-match list is the wrong answer to
            # both -- it sends it looking for a step that does not exist.
            concept = _concept_answer(name)
            if concept is not None:
                return concept
            known = list(_SHORT_TO_CANONICAL.keys()) + [
                r["name"] for r in _rows(
                    conn, "SELECT name FROM step_types", ()
                )
            ]
            near = difflib.get_close_matches(name, known, n=3, cutoff=0.4)
            return _err(
                "not_found",
                f"step type {name!r} not found",
                suggestions=[
                    f"did you mean {', '.join(near)}?" if near else
                    "use a canonical FSR name like ManualInput, "
                    "Decision, SetVariable, Connectors, UpdateRecord"
                ],
                near=near,
            )

        st = rows[0]
        for col in ("args_schema_json", "ui_schema_json"):
            if st.get(col):
                try:
                    st[col] = json.loads(st[col])
                except (json.JSONDecodeError, TypeError):
                    pass

        # Slim path: a markdown skeleton beats nested JSON every time --
        # the agent is about to author YAML and reads the rendered form
        # the same way. Verbose mode keeps the full row + corpus
        # examples for debugging unusual cases.
        #
        # Look up friendly form by EITHER the friendly short name the
        # caller passed OR the canonical name it resolved to (the agent
        # often passes canonical names it saw in corpus rows).
        ff_key = short if short in _FRIENDLY_FORMS else \
                 _CANONICAL_TO_SHORT.get(canonical) if \
                 _CANONICAL_TO_SHORT.get(canonical) in _FRIENDLY_FORMS else None
        if ff_key and not verbose:
            return {
                "name": st["name"],
                "label": st.get("label"),
                "markdown": _render_step_type_md(
                    ff_key, _FRIENDLY_FORMS[ff_key], st
                ),
            }
        if ff_key:
            st["friendly_form"] = _FRIENDLY_FORMS[ff_key]

        limit = 3 if verbose else 1
        examples = _rows(
            conn,
            """SELECT from_playbook, snippet_json FROM step_examples
               WHERE step_type_name=? LIMIT ?""",
            (st["name"], limit),
        )
        for ex in examples:
            if ex.get("snippet_json"):
                try:
                    ex["snippet_json"] = _to_authoring_step(
                        json.loads(ex["snippet_json"]))
                except (json.JSONDecodeError, TypeError):
                    pass
            if not verbose:
                blob = json.dumps(ex.get("snippet_json"), default=str)
                if len(blob) > 2048:
                    ex["snippet_json"] = (
                        f"<{len(blob)} chars truncated -- call with "
                        f"verbose=True for full payload>"
                    )
        st["examples"] = examples
        # Wire-classification noise the LLM never authors against -- strip in
        # BOTH modes (verbose keeps the wire *schemas* below, just not these).
        for k in ("uuid", "category", "occurrences"):
            st.pop(k, None)
        if not verbose:
            # Strip null / internal fields the LLM doesn't author against.
            for k in ("description", "common_pitfalls",
                      "ui_schema_json", "args_schema_json"):
                if st.get(k) in (None, "", {}):
                    st.pop(k, None)
        return st


# ---------------------------------------------------------------------------
# find_jinja_filter
# ---------------------------------------------------------------------------

@mcp.tool()
def find_operation_example(connector: str, op: str | None = None,
                            limit: int = 5) -> dict[str, Any]:
    """Return real-world (connector, op) param snippets observed in
    actual playbooks indexed in this store.

    Sourced from `playbook_steps`-derived `operation_examples`. When
    `op` is omitted, returns one example per op for the connector.
    Use this BEFORE `get_op_schema` if the agent wants idiomatic
    params (e.g. typical jinja patterns, common picklist literals)
    rather than just the schema's required/optional split.
    """
    with _db() as conn:
        if op:
            rows = _rows(
                conn,
                """SELECT op_name, snippet, notes
                   FROM operation_examples
                   WHERE connector_name=? AND op_name=? AND source='pb_examples'
                   LIMIT ?""",
                (connector, op, limit),
            )
        else:
            rows = _rows(
                conn,
                """SELECT op_name, snippet, notes
                   FROM operation_examples
                   WHERE connector_name=? AND source='pb_examples'
                   GROUP BY op_name
                   LIMIT ?""",
                (connector, limit),
            )
    out: dict[str, Any] = {"matches": rows, "count": len(rows)}
    if not rows:
        out["suggestion"] = (
            f"no playbook examples stored for {connector}"
            + (f":{op}" if op else "")
            + ". Use get_op_schema for the param contract instead."
        )
    return out
