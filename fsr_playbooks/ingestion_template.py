"""Generate a Data Ingestion Wizard playbook collection as fsr_playbooks YAML.

The output is the canonical three-playbook ingestion chain (the shape the
FortiSIEM v2 / FortiAIGate sample collections use and the ``data-ingest``
ruleset checks). By default the vendor fetch is stubbed by the Utilities
connector's "Make REST API Call" (``cyops_utilities`` / ``api_call``): swap
that one step for the real connector action once the connector exists; set
``fetch_connector`` / ``fetch_operation`` (+ ``fetch_params``) on the spec and
the template emits the real connector Fetch step directly, with
``fetch_start_fields`` as the wizard's Start form. Everything else is the
finished pattern.

Playbooks emitted::

    >> <Label> > Init Macros   creates the last-pull-time macro if missing
    >  <Label> > Fetch         Start carries the wizard's configuration form,
                               "Configuration" set_variable, macro read,
                               "Set Time Configuration" (reads the macro
                               directly: a set_variable step cannot read a
                               var it sets itself), "Fetch" step (REST
                               stand-in or the spec's connector operation),
                               "Save Result"
       <Label> > Ingest        env_setup -> Return Sample for the Data Mapping
                               preview; else "Create Record" (bulk upsert keyed
                               on the module's natural key), then advance the
                               macro LAST so a failed write re-reads its window
   >  <Label> > Enrich        OPTIONAL (spec.enrichment_steps): receives the
                               mapped drafts before Ingest creates them,
                               decorates each with context the mapping cannot
                               supply (owner lookups, inventory joins) and
                               hands the enriched list back. Ingest calls it
                               between its Configuration and Create Record.
   >  <Label> > Sync         OPTIONAL (spec.sync_steps): the scheduled half of
                               ingestion for sources whose records keep moving
                               after creation (comments, status, enrichment
                               drift). A plain recordless start playbook the
                               operator points a schedule at; the wizard does
                               not manage it.

The enrichment contract (``> <Label> > Enrich``):

* input: the mapped drafts arrive as ``vars.input.params.drafts`` (Ingest's
  "Enrich Records" workflow_reference passes them via ``child_args``).
* the author's steps may set ``vars.enriched_records`` to the decorated list.
  Setting nothing passes the drafts through unchanged.
* the last step (emitted by the template) returns the list as ``records``,
  so Ingest reads the result off ``vars.steps.Enrich_Records.records``.
* a run that yields nothing makes Ingest adopt the ORIGINAL drafts, so
  enrichment can never silently drop records; a run that fails fails the whole
  ingest (the window is re-read next run, at-least-once) -- resilience belongs
  INSIDE the enrichment steps (per-step ``ignore_errors`` on connector calls).

Best practices baked in (each one cost a real run somewhere):

* tags: every playbook carries ``dataingestion`` + the connector slug; Fetch
  ``fetch``, Ingest ``ingest`` + ``create``; the collection exports them all.
* the create step is named exactly "Create Record" (the wizard hides the Data
  Mapping page otherwise) and targets ``/api/3/<module>``.
* ``is_upsert`` + the natural key (``sourceId`` for alerts/incidents): without
  it every run inserts a new record and looks like a failing update.
* ``__fieldsToUpdate`` so an update never wipes fields the mapping does not set.
* ``sourcedata`` is ``| toJSON`` (a bare dict renders as the string "Array").
* the watermark macro is scoped to the Fetch playbook's UUID, so two ingestion
  configurations never share a high-water mark; ``updatemacro`` upserts.
* the window end is captured BEFORE the fetch, lagged behind the clock, and is
  written back only after Create Record succeeds (at-least-once).
* a window that reaches Maximum Records Per Run fails the run instead of
  advancing the watermark past records the API's limit cut off.
* state/status are create-only: an update never resets an analyst's triage.
* a cold start (macro missing or ``'0'``) reads a bounded backfill, never the
  epoch.
* Create Record is NOT bulk by default: bulk create skips on-create playbooks
  (most shipped ingesters do bulk; ``bulk=True`` opts in).
* severity (and optionally status) map through a picklist mapping variable read
  with ``resolveRange``, the shipped M365 Defender / Elasticsearch shape; alert
  ``type`` maps the same way when the spec sets ``type_field``/``type_expr``
  (otherwise the record keeps FortiSOAR's default, Other / Unknown).
* optional paging (``page_param`` + ``total_path``): first page reports the total,
  the rest are fetched in one for_each over an offset list (FortiAnalyzer's shape).
* optional MSSP tenant, fixed or mapped per record (FortiSIEM's shape).
* the Fetch step carries a ``mock_result`` (the sample record) so
  ``fsrpb run-playbook --mock`` exercises the chain before any endpoint exists.
* the env_setup preview never writes records and falls back to a sample record
  so the mapping page renders even on an empty window.
* optional enrichment-before-create (``enrichment_steps``): Ingest hands the
  mapped drafts to ``> <Label> > Enrich`` before "Create Record" and adopts
  whatever comes back (falling back to the drafts themselves when the
  enrichment yields nothing or fails), so context decoration never blocks the
  write. The enrichment steps' connector calls should carry ``mock_result``
  entries so the chain stays exercisable offline.

Example::

    from fsr_playbooks.ingestion_template import IngestionSpec, render_ingestion_yaml

    yaml_text = render_ingestion_yaml(IngestionSpec(
        slug="acme-edr", label="Acme EDR",
        url="https://edr.example.com/api/v1/detections",
        query_params={"since": "{{ vars.last_pull_time }}", "limit": "{{ vars.max_items }}"},
        records_path="items",
        source_id_field="id",
    ))
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

__all__ = ["IngestionSpec", "render_ingestion_yaml", "ingestion_template"]

# Natural (unique-constraint) key per module for the upsert. Read from
# /api/3/model_metadatas uniqueConstraint on a live 8.0 box.
_NATURAL_KEY = {"alerts": "sourceId", "incidents": "sourceId"}

_STATUS_PICKLIST = {"alerts": "AlertStatus", "incidents": "IncidentStatus"}

_CREATE_ONLY = {"alerts": {
    "state": '{{ "AlertState" | picklist("New") }}',
    "status": '{{ "AlertStatus" | picklist("Open") }}',
}}

_DEFAULT_SAMPLE = {
    "id": "sample-0001",
    "title": "Sample detection",
    "severity": "high",
    "created": "2026-01-01T00:00:00Z",
    "description": "Representative record for the Data Mapping preview.",
}


@dataclass
class IngestionSpec:
    """Everything the template needs. ``slug`` and ``label`` are required, plus ``url`` for the
    REST stand-in (or ``fetch_connector`` + ``fetch_operation`` for a real connector Fetch step).

    Jinja in ``url`` / ``query_params`` / ``headers`` / ``body`` may use
    ``vars.window_from`` (watermark, or now minus the backfill on a cold start),
    ``vars.curr_timestamp`` (window end), ``vars.backfill_days`` and ``vars.max_items``.
    """

    slug: str
    """Connector API name, used as the discovery tag (e.g. ``acme-edr``)."""
    label: str
    """Human name used in playbook names (e.g. ``Acme EDR``)."""
    url: str | None = None
    """Stand-in REST endpoint for Utilities > Make REST API Call. Optional once
    ``fetch_connector`` is set (the template then emits the connector Fetch step)."""
    method: str = "GET"
    query_params: dict[str, str] = field(default_factory=lambda: {
        "since": "{{ vars.window_from }}",
        "until": "{{ vars.curr_timestamp }}",
        "limit": "{{ vars.max_items }}",
    })
    time_format: str = "YYYY-MM-DDTHH:mm:ss[Z]"
    """arrow format for ``window_from`` / ``curr_timestamp`` (the API's native format)."""
    headers: dict[str, str] = field(default_factory=dict)
    body: str = ""
    verify_ssl: bool = True
    records_path: str = ""
    """Dotted path into the response body to the record list (``""`` = body is the list)."""
    module: str = "alerts"
    source_id_field: str = "id"
    """Record key that becomes the natural key (``sourceId``)."""
    source_id_prefix: str = ""
    """Literal prefix prepended to the natural key (``"mdo-"``, ``"m365d-"``). Makes
    sourceIds collision-proof when vendor id spaces overlap across sources (Graph
    alert ids serve several Microsoft sources; M365 Defender incident ids are small
    integers another source could emit too). Empty keeps the bare id, the template's
    historical behavior. The record's own ``source`` field already distinguishes
    origins; the prefix makes the KEY itself unambiguous for lookups that join on
    sourceId alone."""
    name_template: str = "{{ vars.item.title | default('Untitled', true) | truncate(250) }}"
    description_template: str = "{{ vars.item.description | default('') | e }}"
    severity_field: str | None = "severity"
    severity_map: dict[str, str] = field(default_factory=lambda: {
        "critical": "Critical", "high": "High", "medium": "Medium", "low": "Low",
    })
    """Vendor value (lower-cased) -> FortiSOAR Severity picklist item."""
    default_severity: str = "Medium"
    severity_expr: str | None = None
    """Jinja expression (no braces) for the vendor severity when it is nested or
    optional, e.g. ``(vars.item.metrics.cvss or [{}])[0].get('severity')``.
    Overrides ``severity_field``."""
    status_field: str | None = None
    """Record key holding the vendor's own state. When set (or ``status_expr``),
    status is MAPPED and refreshed on every update instead of create-only New/Open."""
    status_expr: str | None = None
    status_map: dict[str, str] = field(default_factory=dict)
    """Vendor value (lower-cased) -> AlertStatus / IncidentStatus picklist item."""
    default_status: str = "Open"
    type_field: str | None = None
    """Record key holding the vendor's type / category (``category``, ``type``,
    ``alertCategory``). When set (or ``type_expr``), the alert ``type`` field is MAPPED
    through ``type_map``; left unset, FortiSOAR assigns its own default (Other / Unknown)
    -- which is what every unmapped source lands on."""
    type_expr: str | None = None
    """Jinja expression (no braces) for the vendor type when it is nested or optional.
    Overrides ``type_field``."""
    type_map: dict[str, str] = field(default_factory=dict)
    """Vendor value (lower-cased) -> AlertType picklist item (Malware, Phishing,
    Reconnaissance, ...). Values not in the map fall back to ``default_type``."""
    default_type: str = "Other / Unknown"
    """AlertType picklist item for vendor values the map does not cover."""
    tenant: str | None = None
    """MSSP: one FortiSOAR tenant name every record belongs to."""
    tenant_field: str | None = None
    """MSSP: record key naming the vendor's customer; mapped through ``tenant_mapping``."""
    tenant_mapping: dict[str, str] = field(default_factory=dict)
    """Vendor customer value -> FortiSOAR tenant name (with ``tenant_field``)."""
    page_param: str | None = None
    """Offset query parameter (``startIndex``, ``offset``). Enables paging: the first
    page reports the total (``total_path``), the rest are fetched in one for_each."""
    page_size_param: str | None = None
    """Page-size query parameter (``resultsPerPage``, ``limit``)."""
    page_size: int = 100
    page_start: int = 0
    total_path: str | None = None
    """Dotted path in the response body to the window's total record count."""
    extra_fields: dict[str, str] = field(default_factory=dict)
    """Additional module field -> Jinja over ``vars.item`` (refreshed on every update)."""
    create_only_fields: dict[str, str] | None = None
    """Fields set on create but never on update, so a re-read never resets an
    analyst's triage. ``None`` = alerts: state New / status Open; incidents: none."""
    bulk: bool = False
    """Bulk create (``__bulk``, batches of 100) -- what most shipped ingesters use
    (FortiSIEM, M365 Defender, Elasticsearch). OFF by default: a bulk create does
    not fire on-create playbooks (enrichment, escalation, dedupe), and an alert
    pipeline usually depends on them. Turn it on for high-volume windows where
    nothing downstream triggers on create."""
    backfill_days: int = 7
    max_items: int = 500
    lag_seconds: int = 60
    sample_record: dict[str, Any] = field(default_factory=lambda: dict(_DEFAULT_SAMPLE))
    version: str = "1.0.0"
    collection: str | None = None
    fetch_connector: str | None = None
    """Connector API name for the Fetch step (e.g. ``microsoft-graph-mail-v2``). When set the
    template emits a real connector Fetch step and ignores ``url`` / ``method`` /
    ``query_params`` / ``headers`` / ``body`` (the REST stand-in stays the default so the
    template can still be rendered before the connector op exists)."""
    fetch_operation: str | None = None
    """The connector operation the Fetch step runs (required with ``fetch_connector``)."""
    fetch_params: dict[str, str] = field(default_factory=dict)
    """Parameter map for the connector Fetch step. Jinja may use ``vars.window_from``,
    ``vars.curr_timestamp``, ``vars.max_items`` and every ``fetch_start_fields`` name."""
    fetch_comment: str | None = None
    """Step comment for the connector Fetch step (the generated one is generic). Use it for the
    operation's semantics: what is switched off, what the record contract is."""
    fetch_description: str | None = None
    """Fetch playbook description override (the generated one names the connector and operation)."""
    fetch_start_fields: list[dict[str, Any]] = field(default_factory=list)
    """Extra Start-form fields the wizard collects for the fetch (a mailbox UPN, a folder).
    Each dict is a configuration_schema entry (title/name/type/value/tooltip). The template
    also adds each name to the Fetch's Configuration step (the wizard bakes the analyst's
    values there -- the workflow engine never reads the Start schema) and carries each name
    to Save Result, so Ingest can key records on them (e.g. ``<mailbox>:<id>``)."""
    enrichment_steps: list[dict[str, Any]] | None = None
    """IR steps for a pre-create enrichment playbook (``> <Label> > Enrich``).
    ``None`` (or ``[]``) emits no enrichment and the chain is unchanged. Each
    entry is a fsr_playbooks step dict (``name`` required). The steps receive the
    mapped drafts as ``vars.input.params.drafts`` and may set
    ``vars.enriched_records`` to the decorated list; the template appends the
    final "Return Enriched Records" step (records = ``vars.enriched_records``
    when set, else the drafts unchanged) and routes Start into the first step.
    The last step's ``next`` is rewritten to the Return step, so the author
    never wires it. Connector steps should carry ``mock_result`` so the chain
    stays exercisable offline."""
    enrichment_description: str | None = None
    """Playbook description override for ``> <Label> > Enrich`` (the generated
    one explains the contract)."""
    sync_steps: list[dict[str, Any]] | None = None
    """Steps for a post-ingest sync playbook (``> <Label> > Sync``): the
    scheduled half of ingestion for sources whose records keep moving after
    creation (new comments both ways, status and enrichment drift). ``None``
    (or ``[]``) emits no sync playbook. The author supplies every step AFTER
    Start, including the terminal summary step (a sync's receipt is
    connector-specific); the template prepends a recordless Start (a schedule
    fires the playbook, not an analyst and not a record) and wires it into the
    first step. Connector steps should carry ``mock_result`` so the playbook
    stays exercisable offline."""
    sync_description: str | None = None
    """Playbook description override for ``> <Label> > Sync`` (required with
    sync_steps)."""

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", self.slug):
            raise ValueError(f"slug must be a connector API name (lowercase, -, _): {self.slug!r}")
        if self.module not in _NATURAL_KEY:
            raise ValueError(
                f"module {self.module!r} has no known natural key; supported: {sorted(_NATURAL_KEY)}"
            )
        self.method = self.method.upper()
        if self.create_only_fields is None:
            self.create_only_fields = dict(_CREATE_ONLY.get(self.module, {}))
            if self.status_field or self.status_expr:
                self.create_only_fields.pop("status", None)
        if self.page_param and not self.total_path:
            raise ValueError("page_param needs total_path (where the response reports the total)")
        if self.tenant and self.tenant_field:
            raise ValueError("pass tenant (one fixed tenant) or tenant_field (+ tenant_mapping), not both")
        if bool(self.fetch_connector) != bool(self.fetch_operation):
            raise ValueError("fetch_connector and fetch_operation go together")
        if not self.fetch_connector and not self.url:
            raise ValueError("url is required for the REST stand-in (or pass fetch_connector/fetch_operation)")
        if (self.fetch_comment or self.fetch_description) and not self.fetch_connector:
            raise ValueError("fetch_comment / fetch_description only apply to a fetch_connector Fetch step")
        if self.fetch_connector and self.page_param:
            raise ValueError("fetch_connector mode does not model paging yet; "
                             "use the REST stand-in with page_param, or a connector op that pages itself")
        if self.enrichment_description and not self.enrichment_steps:
            raise ValueError("enrichment_description only applies with enrichment_steps")
        if self.enrichment_steps:
            for i, step in enumerate(self.enrichment_steps):
                if not isinstance(step, dict) or not isinstance(step.get("name"), str) or not step["name"]:
                    raise ValueError(f"enrichment_steps[{i}] must be a step dict with a non-empty 'name'")
                if step["name"] in ("Start", "Return Enriched Records"):
                    raise ValueError(
                        f"enrichment_steps[{i}] reuses the template's own step name {step['name']!r}; rename it"
                    )
            names = [s["name"] for s in self.enrichment_steps]
            if len(names) != len(set(names)):
                raise ValueError(f"enrichment_steps names are not unique: {names}")
        if self.sync_description and not self.sync_steps:
            raise ValueError("sync_description only applies with sync_steps")
        if self.sync_steps:
            for i, step in enumerate(self.sync_steps):
                if not isinstance(step, dict) or not isinstance(step.get("name"), str) or not step["name"]:
                    raise ValueError(f"sync_steps[{i}] must be a step dict with a non-empty 'name'")
                if step["name"] == "Start":
                    raise ValueError(
                        f"sync_steps[{i}] reuses the template's own step name 'Start'; rename it"
                    )
            names = [s["name"] for s in self.sync_steps]
            if len(names) != len(set(names)):
                raise ValueError(f"sync_steps names are not unique: {names}")


class _Literal(str):
    """Rendered as a YAML block scalar for readability."""


def _repr_literal(dumper: yaml.SafeDumper, value: _Literal) -> yaml.Node:
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|")


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(_Literal, _repr_literal)


def _path(base: str, dotted: str) -> str:
    for part in [p for p in dotted.split(".") if p]:
        base += f"[{part!r}]" if not part.isdigit() else f"[{part}]"
    return base


def _records_expr(spec: IngestionSpec) -> str:
    """Save Result's ``data``: the first page's records, plus every later page when paging."""
    first = _path("vars.steps.Fetch.data", spec.records_path)
    if not spec.page_param:
        return "{{ " + first + " | default([]) }}"
    # FortiAnalyzer's list.append idiom: proven in shipped ingestion playbooks.
    page = _path("env.data", spec.records_path)
    return ("{% set out = [] %}"
            f"{{% for r in ({first} | default([]) or []) %}}{{% set _ = out.append(r) %}}{{% endfor %}}"
            "{% for env in (vars.steps.Fetch_Remaining_Pages | default([]) or []) %}"
            f"{{% for r in ({page} | default([]) or []) %}}{{% set _ = out.append(r) %}}{{% endfor %}}"
            "{% endfor %}{{ out }}")


def _mock_body(spec: IngestionSpec) -> Any:
    """The sample record wrapped at ``records_path``: what ``fsrpb run-playbook --mock`` returns."""
    body: Any = [spec.sample_record]
    for part in reversed([p for p in spec.records_path.split(".") if p]):
        body = {part: body}
    return body


def _picklist_map(picklist: str, table: dict[str, str]) -> str:
    """The shipped mapping-variable shape (M365 Defender, Elasticsearch):
    ``{'high': {{'Severity' | picklist('High')}}, ...}``, read with resolveRange."""
    items = ", ".join(f"{k.lower()!r}: {{{{ {picklist!r} | picklist({v!r}) }}}}" for k, v in table.items())
    return "{" + items + "}"


def _mapped(src: str, map_var: str, picklist: str, default: str) -> str:
    return (f"{{{{ (({src}) | default('') | string | lower | resolveRange(vars.{map_var})) "
            f"or ({picklist!r} | picklist({default!r})) }}}}")


def _severity_expr(spec: IngestionSpec) -> str:
    if not (spec.severity_field or spec.severity_expr):
        return f"{{{{ 'Severity' | picklist({spec.default_severity!r}) }}}}"
    src = spec.severity_expr or f"vars.item.{spec.severity_field}"
    return _mapped(src, "severity_map", "Severity", spec.default_severity)


def _type_expr(spec: IngestionSpec) -> str | None:
    """Alert ``type`` mapping, or None to leave FortiSOAR's default in place.

    Unlike severity there is no sensible universal vendor field (``category`` vs
    ``type`` vs ``alertCategory``), so mapping is opt-in per spec: unset means the
    record lands on FortiSOAR's own default (Other / Unknown) exactly as before.
    """
    if not (spec.type_field or spec.type_expr):
        return None
    src = spec.type_expr or f"vars.item.{spec.type_field}"
    return _mapped(src, "type_map", "AlertType", spec.default_type)


def ingestion_template(spec: IngestionSpec) -> dict[str, Any]:
    """Return the collection as a plain dict in fsr_playbooks YAML shape.

    Step-for-step this follows the shipped FortiEDR v2 / FortiAIGate chains
    (ConnectorsV2/fortinet-fortiedrv2/playbooks/playbooks.yaml), live-verified
    with the Data Ingestion Wizard on 8.0.
    """
    lbl, slug = spec.label, spec.slug
    stem = re.sub(r"[^A-Za-z0-9]", "", lbl)
    mname, mval = f"{stem}MacroName", f"{stem}MacroValue"
    init_name = f">> {lbl} > Init Macros"
    fetch_name = f"> {lbl} > Fetch"
    ingest_name = f"{lbl} > Ingest"
    key = _NATURAL_KEY[spec.module]
    ip = "vars.input.params"
    dv = "/api/wf/api/dynamic-variable/"

    def utils(name, op, params, **kw):
        return {"name": name, "type": "connector", "connector": "cyops_utilities",
                "operation": op, "config": "", **kw, "params": params}

    macro_body = f"{{ 'name': '{{{{{ip}.{mname}}}}}', 'value': '{{{{{ip}.{mval}}}}}' }}"
    init = {
        "name": init_name,
        "description": f"Creates the {lbl} last-pull-time macro if it does not already exist. "
                       "Called by Fetch during the wizard's environment-setup pass, and by Fetch "
                       "whenever the macro is missing.",
        "tags": [slug, "dataingestion"],
        "is_active": True,
        "parameters": [mname, mval, "overrideIfNoMatch"],
        "steps": [
            {"name": "Start", "type": "start", "next": "Get Macros"},
            utils("Get Macros", "make_cyops_request",
                  {"iri": f"{dv}?format=json&name={{{{{ip}.{mname}}}}}", "body": "", "method": "GET"},
                  next="Macro Exists"),
            {"name": "Macro Exists", "type": "decision", "conditions": [
                {"display": "Not Exist", "when": "{{ vars.steps.Get_Macros.data['hydra:totalItems'] == 0 }}",
                 "next": "Create Macro"},
                {"display": "Exist", "default": True, "next": "Fetch Macro Current Value"},
            ]},
            utils("Create Macro", "make_cyops_request",
                  {"iri": f"{dv}?format=json", "body": macro_body, "method": "POST"}),
            {"name": "Fetch Macro Current Value", "type": "set_variable",
             "vars": {"macroExistingRecord": "{{vars.steps.Get_Macros.data['hydra:member'][0]}}"},
             "next": "Update Macro If Required"},
            utils("Update Macro If Required", "make_cyops_request",
                  {"iri": f"{dv}{{{{ vars.macroExistingRecord.id }}}}/", "body": macro_body, "method": "PUT"},
                  when=f"{{{{ ({ip}.overrideIfNoMatch == true) and "
                       f"(vars.macroExistingRecord.value != {ip}.{mval}) }}}}"),
        ],
    }

    def cap(text: str) -> str:
        """Point a spec's ``vars.max_items`` at ``vars.record_cap``: the wizard passes an unedited optional
        field as an empty string, and the cap must fall back to ``spec.max_items`` instead of reading 0."""
        return text.replace("vars.max_items", "vars.record_cap")

    count = ("(vars.total | int)" if spec.page_param
             else f"({_path('vars.steps.Fetch.data', spec.records_path)} | default([], true) | length)")

    total_src = f"{_path('vars.steps.Fetch.data', spec.total_path or '')} | default(0) | int"

    def rest_params(offset: Any) -> dict[str, Any]:
        query = {k: cap(v) for k, v in spec.query_params.items()}
        if spec.page_param:
            query[spec.page_param] = str(offset)
            if spec.page_size_param:
                query[spec.page_size_param] = str(spec.page_size)
        return {k: v for k, v in {
            "url": spec.url, "method": spec.method,
            "params": json.dumps(query) if query else "",
            "body": spec.body,
            "headers": json.dumps(spec.headers) if spec.headers else "",
            "verify": spec.verify_ssl,
        }.items() if v != ""}

    if spec.fetch_connector:
        fetch_step: dict[str, Any] = {
            "name": "Fetch", "type": "connector", "connector": spec.fetch_connector,
            "operation": spec.fetch_operation, "config": "",
            "comment": spec.fetch_comment or f"The {lbl} connector's {spec.fetch_operation} operation "
                                            "over the watermark window; the Start form's fields arrive "
                                            "as vars (the wizard bakes them into the Configuration step).",
            "params": {k: cap(v) for k, v in spec.fetch_params.items()},
            "mock_result": _Literal(json.dumps({"data": _mock_body(spec)}, indent=2) + "\n"),
            "next": "Within Cap",
        }
    else:
        fetch_step = utils("Fetch", "api_call", rest_params(spec.page_start),
                           comment=f"STAND-IN for the {lbl} connector: Utilities > Make REST API Call. "
                                   "Replace with the connector's fetch action and keep the step name 'Fetch'."
                                   + (" This is the FIRST page; it also reports the window's total."
                                      if spec.page_param else ""),
                           mock_result=_Literal(json.dumps({"data": _mock_body(spec)}, indent=2) + "\n"),
                           next="Paging Plan" if spec.page_param else "Within Cap")
    fetch = {
        "name": fetch_name,
        "description": (spec.fetch_description or
                        f"Reads the last-pull-time watermark and fetches {lbl} records since then, "
                        f"through the {spec.fetch_connector} {spec.fetch_operation} operation."
                        if spec.fetch_connector else
                        f"Reads the last-pull-time watermark and fetches {lbl} records since then. "
                        "STAND-IN: the Fetch step is Utilities > Make REST API Call; replace it with "
                        f"the {lbl} connector action when one exists and keep the step name."),
        "tags": [slug, "fetch", "dataingestion"],
        "is_active": True,
        "steps": [
            {"name": "Start", "type": "start", "configuration_schema": [
                {"title": "Initial Backfill (Days)", "required": True, "editable": True, "visible": True,
                 "type": "text", "name": "backfill_days", "value": str(spec.backfill_days),
                 "tooltip": "How many days back the first run reads, before a last-pull-time "
                            "watermark exists. Later runs read from the watermark."},
                {"title": "Maximum Records Per Run", "required": False, "editable": True, "visible": True,
                 "type": "text", "name": "max_items", "value": str(spec.max_items),
                 "tooltip": "Safety cap. A window that reaches it FAILS the run instead of silently "
                            "skipping records; raise it or shorten the schedule rather than let it bind."},
                *spec.fetch_start_fields,
             ], "next": "Configuration"},
            {"name": "Configuration", "type": "set_variable",
             "comment": "Wizard-editable defaults; the schema field names map 1:1 onto these keys "
                        "(the wizard writes the analyst's values here). The macro name is scoped to "
                        "this playbook's UUID so two ingestion configurations never share a watermark.",
             "vars": {
                 "backfill_days": str(spec.backfill_days),
                 "max_items": str(spec.max_items),
                 mname: f"{stem}LastPullTime_{{{{vars['audit_info']['cyops_playbook_iri'].split('/')[-1].replace('-','_')}}}}",
                 **{f["name"]: f.get("value", "") for f in spec.fetch_start_fields},
             }, "next": "Get Macro Value"},
            utils("Get Macro Value", "make_cyops_request",
                  {"iri": f"{dv}?format=json&name={{{{vars.{mname}}}}}", "body": "", "method": "GET"},
                  next="Environment Setup"),
            {"name": "Environment Setup", "type": "workflow_reference",
             "comment": "Runs on the wizard's env_setup pass AND whenever the macro is missing: "
                        "Update Last Pull Time does not create it, so a missing macro would re-read the "
                        "backfill forever. Primed to '0', read as a cold start.",
             "when": '{{ vars.request.env_setup or not vars.steps.Get_Macro_Value.data["hydra:member"] }}',
             "target": init_name,
             mname: f"{{{{vars.{mname}}}}}", mval: "0", "overrideIfNoMatch": "false",
             "apply_async": False, "pass_parent_env": False, "pass_input_record": False,
             "next": "Set Time Configuration"},
            {"name": "Set Time Configuration", "type": "set_variable",
             "comment": f"The window end is {spec.lag_seconds}s behind the clock and written back only "
                        "after Create Record succeeds. A cold start (macro missing or '0') reads "
                        "now minus the backfill instead of the watermark.",
             "vars": {
                 # A blank Maximum Records Per Run (the wizard sends an unedited optional field as "")
                 # falls back to the spec's cap; every use below and in Fetch reads this var.
                 "record_cap": f"{{{{ (vars.max_items | int) or {spec.max_items} }}}}",
                 "curr_timestamp": f"{{{{ arrow.utcnow().shift(seconds=-{spec.lag_seconds}).format('{spec.time_format}') }}}}",
                 "last_pull_time": "{% if vars.request.env_setup or not vars.steps.Get_Macro_Value.data['hydra:member'] "
                                   "or vars.steps.Get_Macro_Value.data['hydra:member'][0].value == '0' %}{% else %}"
                                   "{{ vars.steps.Get_Macro_Value.data['hydra:member'][0].value }}{% endif %}",
                 # Read the macro lookup directly: a set_variable step's sibling vars (last_pull_time)
                 # are not visible to each other in the same step, so reading them here fell back to
                 # the backfill on every run.
                 "window_from": "{% if vars.request.env_setup or not vars.steps.Get_Macro_Value.data['hydra:member'] "
                                "or vars.steps.Get_Macro_Value.data['hydra:member'][0].value == '0' %}"
                                f"{{{{ arrow.utcnow().shift(days=-(vars.backfill_days|int)).format('{spec.time_format}') }}}}"
                                "{% else %}{{ vars.steps.Get_Macro_Value.data['hydra:member'][0].value }}{% endif %}",
             }, "next": "Fetch"},
            fetch_step,
            *([{"name": "Paging Plan", "type": "set_variable",
                "comment": "The window's true total (from the first page) and the offsets of the "
                           "remaining pages (FortiAnalyzer's offset-list pattern).",
                "vars": {
                    "total": f"{{{{ {total_src} }}}}",
                    # Reads the total inline: a set_variable step's vars are not
                    # guaranteed to see each other.
                    "offset_list": f"{{% set out = [] %}}{{% for n in range({spec.page_start + spec.page_size}, "
                                   f"{spec.page_start} + ({total_src}), {spec.page_size}) %}}"
                                   "{% set _ = out.append(n) %}{% endfor %}{{ out }}",
                }, "next": "Within Cap"}] if spec.page_param else []),
            {"name": "Within Cap", "type": "decision",
             "comment": ("A window over Maximum Records Per Run fails the run rather than advance the "
                         "watermark past records it never read (FortiEDR v2's count-verified window). "
                         + ("With paging the count is the API's own total, so every page up to the "
                            "cap is read." if spec.page_param else
                            "Without paging, reaching the cap means the API's limit may have cut the "
                            "window short, so reaching it fails too.")),
             "conditions": [
                 {"display": "Over Cap",
                  "when": f"{{{{ {count} {'>' if spec.page_param else '>='} (vars.record_cap | int) }}}}",
                  "next": "Window Over Cap"},
                 {"display": "Within Cap", "default": True,
                  "next": "Fetch Remaining Pages" if spec.page_param else "Save Result"},
             ]},
            utils("Window Over Cap", "raise_exception",
                  {"msg": f"{{{{ {count} }}}} {lbl} records in the window from {{{{vars.window_from}}}} "
                          "reach Maximum Records Per Run ({{vars.record_cap}}); the watermark was not "
                          "advanced. Raise the cap or shorten the schedule."},
                  mock_result=_Literal(json.dumps({"error": "window over Maximum Records Per Run"}) + "\n")),
            *([utils("Fetch Remaining Pages", "api_call", rest_params("{{ vars.item }}"),
                     comment="One request per remaining offset; for_each keeps every page's "
                             "envelope, in order, for Save Result to concatenate.",
                     when="{{ vars.offset_list | length > 0 }}",
                     for_each={"item": "{{ vars.offset_list }}", "condition": ""},
                     mock_result=_Literal(json.dumps({"data": _mock_body(spec)}, indent=2) + "\n"),
                     next="Save Result")] if spec.page_param else []),
            {"name": "Save Result", "type": "set_variable",
             "comment": "The Fetch -> Ingest contract; Ingest reads these off its workflow_reference step.",
             "vars": {"data": _records_expr(spec), "current_time": "{{vars.curr_timestamp}}",
                      mname: f"{{{{vars.{mname}}}}}",
                      **{f["name"]: f"{{{{ vars.{f['name']} }}}}" for f in spec.fetch_start_fields}}},
        ],
    }

    fields: dict[str, Any] = {
        "name": spec.name_template,
        "source": lbl,
        key: (f"{spec.source_id_prefix}{{{{ vars.item.{spec.source_id_field} | string }}}}"
              if spec.source_id_prefix else
              f"{{{{ vars.item.{spec.source_id_field} | string }}}}"),
        "severity": _severity_expr(spec),
        "description": spec.description_template,
        "sourcedata": "{{ vars.item | toJSON }}",
    }
    mapping_vars: dict[str, str] = {}
    if spec.severity_field or spec.severity_expr:
        mapping_vars["severity_map"] = _picklist_map("Severity", spec.severity_map)
    type_expr = _type_expr(spec)
    if type_expr:
        fields["type"] = type_expr
        mapping_vars["type_map"] = _picklist_map("AlertType", spec.type_map)
    if spec.status_field or spec.status_expr:
        sp = _STATUS_PICKLIST[spec.module]
        mapping_vars["status_map"] = _picklist_map(sp, spec.status_map)
        fields["status"] = _mapped(spec.status_expr or f"vars.item.{spec.status_field}",
                                   "status_map", sp, spec.default_status)
    tenant_steps: list[dict[str, Any]] = []
    if spec.tenant or spec.tenant_field:
        tenant_steps = [utils("Get Tenants", "make_cyops_request",
                              {"iri": "/api/3/tenants?$limit=1000", "body": "", "method": "GET"},
                              comment="MSSP: tenant name -> IRI for the records' tenant field.",
                              next="Configuration")]
        mapping_vars["tenant_ids"] = ("{% set out = {} %}{% for t in vars.steps.Get_Tenants.data['hydra:member'] %}"
                                      "{% set _ = out.update({t.name: t['@id']}) %}{% endfor %}{{ out }}")
        if spec.tenant:
            fields["tenant"] = f"{{{{ vars.tenant_ids.get({spec.tenant!r}) }}}}"
        else:
            mapping_vars["tenant_mapping"] = json.dumps(spec.tenant_mapping)
            fields["tenant"] = (f"{{{{ vars.tenant_ids.get(vars.tenant_mapping.get(vars.item.{spec.tenant_field} "
                                "| default('') | string)) }}")
    fields.update(spec.extra_fields)
    updatable = list(fields)
    fields.update(spec.create_only_fields or {})
    fields["__replace"] = "true"
    fields["__fieldsToUpdate"] = "{{ " + repr(updatable) + " }}"

    enrich_name = f"> {lbl} > Enrich"
    enrich = None
    if spec.enrichment_steps:
        enrich_steps = [dict(s) for s in spec.enrichment_steps]
        # The author never wires the terminal hop; the template owns the Return step.
        enrich_steps[-1].pop("next", None)
        enrich_steps[-1]["next"] = "Return Enriched Records"
        enrich = {
            "name": enrich_name,
            "description": spec.enrichment_description or (
                f"Pre-create enrichment for {lbl}: receives the mapped {spec.module} drafts, "
                "decorates each with context the field mapping cannot supply (owner lookups, "
                "inventory joins, reputation) and hands the enriched list back to Ingest. "
                "Setting vars.enriched_records returns the decorated list; leaving it unset "
                "passes the drafts through."),
            "tags": [slug, "dataingestion", "enrich"],
            "is_active": True,
            "parameters": ["drafts"],
            "steps": [
                {"name": "Start", "type": "start", "module": spec.module,
                 "requires_record": False,
                 "button_label": enrich_name,
                 "inputVariables": [{"name": "drafts"}],
                 "next": enrich_steps[0]["name"]},
                *enrich_steps,
                {"name": "Return Enriched Records", "type": "set_variable",
                 "comment": "vars.enriched_records when the author's steps set it, else the "
                            "drafts unchanged (a no-op enrichment). The default() truthiness "
                            "reads 'unset' and '[]' the same (passthrough); the live engine "
                            "corpus uses this form, not the 'is defined' test.",
                 "vars": {"records": "{% if vars.enriched_records | default([], true) %}"
                                     "{{ vars.enriched_records }}{% else %}"
                                     "{{ vars.input.params.drafts }}{% endif %}"}},
            ],
        }

    ingest = {
        "name": ingest_name,
        "description": "Orchestrator: calls Fetch, then either returns a sample record for the "
                       "wizard's Data Mapping preview (env_setup) or upserts one "
                       f"{spec.module} record per item and advances the last-pull-time watermark.",
        "tags": [slug, "ingest", "dataingestion", "create"],
        "is_active": True,
        "steps": [
            {"name": "Start", "type": "start", "module": spec.module,
             "button_label": ingest_name, "requires_record": False, "next": "Fetch Records"},
            {"name": "Fetch Records", "type": "workflow_reference", "target": fetch_name,
             "apply_async": False, "pass_parent_env": False, "pass_input_record": False,
             "next": "Mapping Preview"},
            {"name": "Mapping Preview", "type": "decision",
             "comment": "The wizard runs Ingest with vars.request.env_setup == true while the "
                        "analyst maps fields; return a sample and write nothing.",
             "conditions": [
                 {"display": "Mapping Preview", "when": "{{ vars.request.env_setup | default(false) | bool }}",
                  "next": "Return Sample"},
                 {"display": "Ingest", "default": True,
                  "next": "Get Tenants" if tenant_steps else "Configuration"},
             ]},
            {"name": "Return Sample", "type": "set_variable", "vars": {
                "sample": "{% if vars.steps.Fetch_Records.data | default([], true) | length > 0 %}"
                          "{{ vars.steps.Fetch_Records.data[0] }}{% else %}"
                          f"{{{{ {json.dumps(spec.sample_record)} }}}}{{% endif %}}",
            }},
            *tenant_steps,
            {"name": "Configuration", "type": "set_variable",
             "comment": "The window's records, the macro holding its watermark, and the vendor -> "
                        "picklist mappings Create Record reads with resolveRange (the shipped "
                        "M365 Defender / Elasticsearch shape). Edit the mappings here.",
             "vars": {
                "incident_source_data": "{{ vars.steps.Fetch_Records.data }}",
                mname: f"{{{{ vars.steps.Fetch_Records.{mname} }}}}",
                **mapping_vars,
                **{f["name"]: f"{{{{ vars.steps.Fetch_Records.{f['name']} }}}}"
                   for f in spec.fetch_start_fields},
             }, "next": "Enrich Records" if spec.enrichment_steps else "Create Record"},
            *([{"name": "Enrich Records", "type": "workflow_reference", "target": enrich_name,
                "child_args": {"drafts": "{{ vars.incident_source_data }}"},
                "apply_async": False, "pass_parent_env": False, "pass_input_record": False,
                "comment": f"Pre-create enrichment ({enrich_name}). The child receives the "
                            "mapped drafts and returns the decorated list as `records`; an "
                            "empty result makes the Adopt step keep the original drafts. The "
                            "reference carries no ignore_errors (workflow_reference has "
                            "none): a failed child fails the run and the window is re-read, "
                            "the same at-least-once rule every other ingest step follows. "
                            "Make the enrichment steps resilient instead (per-step "
                            "ignore_errors inside the child).",
                "next": "Adopt Enriched Records"}] if spec.enrichment_steps else []),
            *([{"name": "Adopt Enriched Records", "type": "set_variable",
                "comment": "Adopt the enriched list; an enrichment that returned nothing "
                           "(or failed) falls back to the original drafts, so the write and "
                           "its watermark cannot regress.",
                "vars": {"incident_source_data": "{% if vars.steps.Enrich_Records.records "
                                                 "| default([], true) %}"
                                                 "{{ vars.steps.Enrich_Records.records }}{% else %}"
                                                 "{{ vars.incident_source_data }}{% endif %}"},
                "next": "Create Record"}] if spec.enrichment_steps else []),
            {"name": "Create Record", "type": "create_record", "module": spec.module,
             "operation": "Overwrite", "is_upsert": True,
             "comment": "Named exactly 'Create Record': the wizard shows the Data Mapping page only "
                        f"for a step of that name. Upsert keyed on {key} so a re-read window updates "
                        "rather than duplicates. __fieldsToUpdate leaves the create-only fields "
                        "(state/status) alone on an update, so a re-read never resets triage.",
             "for_each": ({"item": "{{ vars.incident_source_data }}", "__bulk": True,
                           "batch_size": 100, "condition": ""} if spec.bulk
                          else {"item": "{{ vars.incident_source_data }}", "condition": ""}),
             "fields": fields,
             "next": "Update Last Pull Time"},
            utils("Update Last Pull Time", "updatemacro",
                  {"macro": f"{{{{vars.{mname}}}}}", "value": "{{vars.steps.Fetch_Records.current_time}}"},
                  operationTitle="FSR: Update Global Variables",
                  comment="Advance the watermark LAST, only after the records are written."),
        ],
    }

    sync_name = f"> {lbl} > Sync"
    sync = None
    if spec.sync_steps:
        sync = {
            "name": sync_name,
            "description": spec.sync_description,
            "tags": [slug, "sync", "dataingestion"],
            "is_active": True,
            "steps": [
                {"name": "Start", "type": "start", "requires_record": False,
                 "comment": "No module: the schedule fires this playbook, not an analyst "
                            "and not a record. Everything below keys off the records "
                            "Ingest created.",
                 "next": spec.sync_steps[0]["name"]},
                *spec.sync_steps,
            ],
        }

    tags = [slug, "dataingestion"]
    return {
        "collection": spec.collection or f"Sample - {lbl} - {spec.version}",
        "description": f"Data ingestion playbooks for {lbl}. Generated by "
                       "fsr_playbooks.ingestion_template; clone before customising.",
        "visible": True,
        "tags": tags,
        "exported_tags": tags + ["fetch", "create", "ingest"] + (["enrich"] if enrich else [])
        + (["sync"] if sync else []),
        "playbooks": [init, fetch] + ([enrich] if enrich else []) + [ingest] + ([sync] if sync else []),
    }


def render_ingestion_yaml(spec: IngestionSpec) -> str:
    """Render :func:`ingestion_template` as fsr_playbooks YAML text."""
    header = (
        f"# Data ingestion playbooks for {spec.label} ({spec.slug}).\n"
        "# Generated by fsr_playbooks.ingestion_template. The 'Fetch' step is a\n"
        "# Utilities > Make REST API Call stand-in: swap in the connector action.\n\n"
    )
    return header + yaml.dump(ingestion_template(spec), Dumper=_Dumper, sort_keys=False,
                              allow_unicode=True, width=100)
