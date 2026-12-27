"""fsr_playbooks.ingestion_template emits a wizard-ready collection that compiles clean."""
from __future__ import annotations

import json

import pytest
import yaml

from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler import compile_yaml
from fsr_playbooks.compiler import rulesets as rs
from fsr_playbooks.compiler.catalog_warmth import is_unwarmed_notice
from fsr_playbooks.ingestion_template import IngestionSpec, render_ingestion_yaml


def _spec(**kw):
    base = dict(slug="acme-edr", label="Acme EDR",
                url="https://edr.example.com/api/v1/detections", records_path="items")
    base.update(kw)
    return IngestionSpec(**base)


def _compile(spec):
    res = compile_yaml(render_ingestion_yaml(spec), default_db_path())
    assert res.ok, [str(e) for e in res.errors]
    return res


@pytest.mark.parametrize("module", ["alerts", "incidents"])
def test_compiles_without_diagnostics_or_ruleset_issues(module):
    res = _compile(_spec(module=module))
    assert [e for e in res.errors if e.severity == "error"] == []
    assert not [w for w in res.warnings if not is_unwarmed_notice(w)]
    doc = res.fsr_json
    assert rs.detect_rulesets(doc) == ["data-ingest"]
    assert rs.validate(doc, ["data-ingest"]) == []


def test_wizard_contract():
    doc = yaml.safe_load(render_ingestion_yaml(_spec()))
    init, fetch, ingest = doc["playbooks"]
    assert set(doc["exported_tags"]) >= {"acme-edr", "dataingestion", "fetch", "create", "ingest"}
    assert {"fetch", "dataingestion", "acme-edr"} <= set(fetch["tags"])
    assert {"ingest", "create", "dataingestion", "acme-edr"} <= set(ingest["tags"])
    names = [s["name"] for s in fetch["steps"]]
    assert "Fetch" in names and "Configuration" in names
    assert fetch["steps"][0]["configuration_schema"]

    step = {s["name"]: s for s in ingest["steps"]}
    create = step["Create Record"]
    assert create["is_upsert"] and create["fields"]["sourceId"]
    assert "__bulk" not in create["for_each"], "bulk create skips on-create alert playbooks"
    upd = create["fields"]["__fieldsToUpdate"]
    assert upd.startswith("{{ [") and "'sourceId'" in upd
    # create-only triage fields: set on create, never refreshed on update
    assert "AlertState" in create["fields"]["state"] and "'state'" not in upd and "'status'" not in upd
    assert create["fields"]["sourcedata"] == "{{ vars.item | toJSON }}"
    # watermark advances last
    assert ingest["steps"][-1]["operation"] == "updatemacro"


def test_fetch_is_utilities_rest_standin_with_mock():
    doc = yaml.safe_load(render_ingestion_yaml(_spec(method="post")))
    fetch = {s["name"]: s for s in doc["playbooks"][1]["steps"]}["Fetch"]
    assert (fetch["connector"], fetch["operation"]) == ("cyops_utilities", "api_call")
    assert fetch["params"]["method"] == "POST"
    mock = json.loads(fetch["mock_result"])
    assert mock["data"]["items"][0]["id"] == "sample-0001"


def test_bulk_is_opt_in():
    doc = yaml.safe_load(render_ingestion_yaml(_spec(bulk=True)))
    create = {s["name"]: s for s in doc["playbooks"][2]["steps"]}["Create Record"]
    assert create["for_each"]["__bulk"] is True


@pytest.mark.parametrize("kw", [{"slug": "Acme EDR"}, {"module": "indicators"}])
def test_rejects_bad_spec(kw):
    with pytest.raises(ValueError):
        _spec(**kw)


def test_init_macros_creates_with_post_like_fortiedr():
    doc = yaml.safe_load(render_ingestion_yaml(_spec()))
    steps = {s["name"]: s for s in doc["playbooks"][0]["steps"]}
    assert steps["Create Macro"]["params"]["method"] == "POST"


def test_window_over_cap_fails_before_save():
    doc = yaml.safe_load(render_ingestion_yaml(_spec()))
    steps = {s["name"]: s for s in doc["playbooks"][1]["steps"]}
    assert steps["Fetch"]["next"] == "Within Cap"
    over = steps["Window Over Cap"]
    assert over["operation"] == "raise_exception" and "next" not in over
    assert doc["playbooks"][1]["steps"][-1]["name"] == "Save Result"


def test_incidents_have_no_alert_create_only_fields():
    doc = yaml.safe_load(render_ingestion_yaml(_spec(module="incidents")))
    fields = {s["name"]: s for s in doc["playbooks"][2]["steps"]}["Create Record"]["fields"]
    assert "state" not in fields


_VARIANTS = {
    "paging": dict(page_param="offset", page_size_param="limit", page_size=200, total_path="meta.total"),
    "status": dict(status_field="state", status_map={"new": "Open", "closed": "Closed"}),
    "type_map": dict(type_field="category", type_map={"malware": "Malware", "phishing": "Phishing"}),
    "tenant": dict(tenant="Acme"),
    "tenant_map": dict(tenant_field="customer", tenant_mapping={"c1": "Tenant One"}),
    "bulk": dict(bulk=True),
}


@pytest.mark.parametrize("name", sorted(_VARIANTS))
def test_variants_compile_clean(name):
    res = _compile(_spec(**_VARIANTS[name]))
    assert not [w for w in res.warnings if not is_unwarmed_notice(w)]
    assert rs.validate(res.fsr_json, ["data-ingest"]) == []


def _steps(doc, i):
    return {s["name"]: s for s in doc["playbooks"][i]["steps"]}


def test_paging_reads_every_page_and_caps_on_true_total():
    import jinja2

    doc = yaml.safe_load(render_ingestion_yaml(_spec(**_VARIANTS["paging"])))
    st = _steps(doc, 1)
    assert st["Fetch"]["next"] == "Paging Plan"
    assert json.loads(st["Fetch"]["params"]["params"])["offset"] == "0"
    assert st["Fetch Remaining Pages"]["for_each"]["item"] == "{{ vars.offset_list }}"
    assert ">" in st["Within Cap"]["conditions"][0]["when"] and ">=" not in st["Within Cap"]["conditions"][0]["when"]

    class V(dict):
        __getattr__ = dict.get

    env = jinja2.Environment()
    fetch = {"data": {"items": [{"id": 1}], "meta": {"total": 450}}}
    plan = env.from_string(st["Paging Plan"]["vars"]["offset_list"]).render(vars=V(steps=V(Fetch=fetch)))
    assert plan == "[200, 400]"
    pages = [{"data": {"items": [{"id": 2}]}}, {"data": {"items": [{"id": 3}]}}]
    out = env.from_string(st["Save Result"]["vars"]["data"]).render(
        vars=V(steps=V(Fetch=fetch, Fetch_Remaining_Pages=pages)))
    assert out == "[{'id': 1}, {'id': 2}, {'id': 3}]"


def test_paging_requires_total_path():
    with pytest.raises(ValueError):
        _spec(page_param="offset")


def test_severity_and_status_use_resolverange_mapping():
    doc = yaml.safe_load(render_ingestion_yaml(_spec(**_VARIANTS["status"])))
    st = _steps(doc, 2)
    cfg, fields = st["Configuration"]["vars"], st["Create Record"]["fields"]
    assert "picklist('High')" in cfg["severity_map"] and "AlertStatus" in cfg["status_map"]
    assert "resolveRange(vars.severity_map)" in fields["severity"]
    assert "resolveRange(vars.status_map)" in fields["status"]
    # a mapped status follows the vendor, so it is refreshed on update
    assert "'status'" in fields["__fieldsToUpdate"] and "'state'" not in fields["__fieldsToUpdate"]


def test_type_mapping_mirrors_severity_and_unset_keeps_the_platform_default():
    # mapped: AlertType through the same resolveRange shape as severity
    doc = yaml.safe_load(render_ingestion_yaml(_spec(**_VARIANTS["type_map"])))
    st = _steps(doc, 2)
    cfg, fields = st["Configuration"]["vars"], st["Create Record"]["fields"]
    assert "picklist('Malware')" in cfg["type_map"] and "'AlertType'" in cfg["type_map"]
    assert "resolveRange(vars.type_map)" in fields["type"]
    assert "picklist('Other / Unknown')" in fields["type"]  # unmapped vendor values fall back
    assert "'type'" in fields["__fieldsToUpdate"]  # a mapped type follows the vendor on update
    # unset: no type key at all -- FortiSOAR assigns its own default (Other / Unknown)
    doc = yaml.safe_load(render_ingestion_yaml(_spec()))
    st = _steps(doc, 2)
    assert "type" not in st["Create Record"]["fields"]
    assert "type_map" not in st["Configuration"]["vars"]
    # a nested vendor type goes through type_expr, like severity_expr
    doc = yaml.safe_load(render_ingestion_yaml(
        _spec(type_expr="(vars.item.classification or {}).get('name')",
              type_map={"malware": "Malware"}, default_type="Policy Violation")))
    fields = _steps(doc, 2)["Create Record"]["fields"]
    assert "vars.item.classification" in fields["type"]
    assert "picklist('Policy Violation')" in fields["type"]


def test_source_id_prefix_prepends_the_natural_key():
    # prefixed: the literal rides in front of the rendered item key
    doc = yaml.safe_load(render_ingestion_yaml(_spec(source_id_prefix="m365d-")))
    fields = _steps(doc, 2)["Create Record"]["fields"]
    assert fields["sourceId"] == "m365d-{{ vars.item.id | string }}"
    # unset: the bare id, exactly as before
    doc = yaml.safe_load(render_ingestion_yaml(_spec()))
    assert _steps(doc, 2)["Create Record"]["fields"]["sourceId"] == "{{ vars.item.id | string }}"


def test_tenant_lookup_runs_before_configuration():
    doc = yaml.safe_load(render_ingestion_yaml(_spec(**_VARIANTS["tenant_map"])))
    st = _steps(doc, 2)
    assert st["Mapping Preview"]["conditions"][1]["next"] == "Get Tenants"
    assert st["Get Tenants"]["next"] == "Configuration"
    assert "tenant_mapping" in st["Configuration"]["vars"]
    assert "'tenant'" in st["Create Record"]["fields"]["__fieldsToUpdate"]
    with pytest.raises(ValueError):
        _spec(tenant="A", tenant_field="customer")


def _window_from_render(member, env_setup=False):
    """Render Set Time Configuration's window_from the way the runtime sees it.

    ``vars.last_pull_time`` is deliberately absent: within one set_variable step the
    sibling vars are not visible to each other (live-caught: every run fell back to
    the backfill and re-read the whole window).
    """
    import datetime as dt

    import jinja2

    class _Shift:
        def __init__(self, when):
            self.when = when

        def shift(self, **kw):
            return _Shift(self.when + dt.timedelta(**kw))

        def format(self, _fmt):
            return self.when.strftime("%Y-%m-%dT%H:%M:%SZ")

    class _Arrow:
        @staticmethod
        def utcnow():
            return _Shift(dt.datetime(2026, 11, 30, 12, 0, 0))

    doc = yaml.safe_load(render_ingestion_yaml(_spec()))
    fetch = next(p for p in doc["playbooks"] if p["name"].endswith("> Fetch"))
    step = next(s for s in fetch["steps"] if s["name"] == "Set Time Configuration")
    tpl = jinja2.Environment(undefined=jinja2.ChainableUndefined).from_string(step["vars"]["window_from"])
    ctx = {"arrow": _Arrow(), "vars": {
        "request": {"env_setup": env_setup}, "backfill_days": 7,
        "steps": {"Get_Macro_Value": {"data": {"hydra:member": member}}}}}
    return tpl.render(ctx).strip()


def test_window_from_resumes_from_the_watermark_without_a_sibling_var():
    member = [{"value": "2026-11-29T08:00:00Z"}]
    assert _window_from_render(member) == "2026-11-29T08:00:00Z"


def test_window_from_cold_start_and_env_setup_read_the_backfill():
    assert _window_from_render([]) == "2026-11-23T12:00:00Z"
    assert _window_from_render([{"value": "0"}]) == "2026-11-23T12:00:00Z"
    assert _window_from_render([{"value": "2026-11-29T08:00:00Z"}], env_setup=True) == "2026-11-23T12:00:00Z"


def _enrich_steps():
    return [
        {"name": "Lookup Owner", "type": "set_variable",
         "vars": {"owner": "{{ vars.input.params.drafts[0].device }}"}, "next": "Decorate"},
        {"name": "Decorate", "type": "set_variable",
         "vars": {"enriched_records": "{{ vars.owner_reply | default([]) }}"},
         "next": "author-must-not-wire-this"},
    ]


def test_enrichment_absent_by_default():
    doc = yaml.safe_load(render_ingestion_yaml(_spec()))
    assert [p["name"] for p in doc["playbooks"]] == [">> Acme EDR > Init Macros",
                                                     "> Acme EDR > Fetch", "Acme EDR > Ingest"]
    step = {s["name"]: s for s in doc["playbooks"][2]["steps"]}
    assert step["Configuration"]["next"] == "Create Record"
    assert "Enrich Records" not in step and "Adopt Enriched Records" not in step
    assert "enrich" not in doc["exported_tags"]
    _compile(_spec())


def test_enrichment_wires_a_pre_create_reference():
    doc = yaml.safe_load(render_ingestion_yaml(_spec(enrichment_steps=_enrich_steps())))
    names = [p["name"] for p in doc["playbooks"]]
    assert names == [">> Acme EDR > Init Macros", "> Acme EDR > Fetch",
                     "> Acme EDR > Enrich", "Acme EDR > Ingest"]
    assert "enrich" in doc["exported_tags"]

    enrich = doc["playbooks"][2]
    assert enrich["parameters"] == ["drafts"] and enrich["tags"][1:] == ["dataingestion", "enrich"]
    estep = {s["name"]: s for s in enrich["steps"]}
    assert estep["Start"]["next"] == "Lookup Owner"
    assert estep["Start"]["inputVariables"] == [{"name": "drafts"}]
    # the terminal hop is the template's, never the author's
    assert estep["Decorate"]["next"] == "Return Enriched Records"
    assert estep["Return Enriched Records"]["vars"]["records"] == (
        "{% if vars.enriched_records | default([], true) %}{{ vars.enriched_records }}{% else %}"
        "{{ vars.input.params.drafts }}{% endif %}")

    istep = {s["name"]: s for s in doc["playbooks"][3]["steps"]}
    ref = istep["Enrich Records"]
    assert ref["target"] == "> Acme EDR > Enrich"
    assert ref["child_args"] == {"drafts": "{{ vars.incident_source_data }}"}
    assert ref["apply_async"] is False and ref["pass_input_record"] is False
    assert ref["next"] == "Adopt Enriched Records"
    assert istep["Configuration"]["next"] == "Enrich Records"
    fallback = istep["Adopt Enriched Records"]["vars"]["incident_source_data"]
    assert ("vars.steps.Enrich_Records.records" in fallback
            and "{% else %}" in fallback
            and "vars.incident_source_data" in fallback)
    assert istep["Adopt Enriched Records"]["next"] == "Create Record"
    # Create Record itself is untouched: the adopt step overwrites the same var it reads
    assert istep["Create Record"]["for_each"]["item"] == "{{ vars.incident_source_data }}"
    assert istep["Create Record"]["next"] == "Update Last Pull Time"
    # and the whole collection still compiles clean under the data-ingest ruleset
    res = _compile(_spec(enrichment_steps=_enrich_steps()))
    assert rs.detect_rulesets(res.fsr_json) == ["data-ingest"]
    assert rs.validate(res.fsr_json, ["data-ingest"]) == []


def test_enrichment_passthrough_when_nothing_set():
    doc = yaml.safe_load(render_ingestion_yaml(_spec(enrichment_steps=[
        {"name": "Probe Owner", "type": "set_variable", "vars": {"probe": True}},
    ])))
    enrich = {s["name"]: s for s in doc["playbooks"][2]["steps"]}
    # a single author step: Start hops straight into it and it returns to the Return step
    assert enrich["Start"]["next"] == "Probe Owner"
    assert enrich["Probe Owner"]["next"] == "Return Enriched Records"
    assert enrich["Return Enriched Records"]["vars"]["records"].endswith(
        "{{ vars.input.params.drafts }}{% endif %}")


@pytest.mark.parametrize("kw", [
    {"enrichment_steps": [{"type": "set_variable"}]},                       # no name
    {"enrichment_steps": [{"name": "Start"}]},                             # template's own step
    {"enrichment_steps": [{"name": "Return Enriched Records"}]},           # template's own step
    {"enrichment_steps": [{"name": "A"}, {"name": "A"}]},                   # duplicate names
    {"enrichment_description": "without steps"},                           # description needs steps
    {"enrichment_steps": ["nope"]},                                        # not a dict
])
def test_rejects_bad_enrichment_spec(kw):
    with pytest.raises(ValueError):
        _spec(**kw)


def test_sync_absent_by_default():
    doc = yaml.safe_load(render_ingestion_yaml(_spec()))
    assert all(not p["name"].endswith("> Sync") for p in doc["playbooks"])
    assert "sync" not in doc["exported_tags"]


def test_sync_wires_a_recordless_schedule_playbook():
    steps = [
        {"name": "Get Records", "type": "find_record", "module": "alerts",
         "filters": [{"field": "source", "operator": "eq", "value": "Acme EDR"}],
         "next": "Apply"},
        {"name": "Apply", "type": "update_record", "module": "alerts",
         "record": "{{ vars.steps.Get_Records[0]['@id'] }}", "next": "DONE"},
        {"name": "DONE", "type": "set_variable", "vars": {"summary": "done"}},
    ]
    doc = yaml.safe_load(render_ingestion_yaml(_spec(sync_steps=steps,
                                                     sync_description="Keeps the records current.")))
    names = [p["name"] for p in doc["playbooks"]]
    assert names == [">> Acme EDR > Init Macros", "> Acme EDR > Fetch", "Acme EDR > Ingest",
                     "> Acme EDR > Sync"]
    assert "sync" in doc["exported_tags"]
    sync = doc["playbooks"][3]
    assert sync["tags"] == ["acme-edr", "sync", "dataingestion"]
    assert sync["is_active"] is True
    # recordless Start: a schedule fires the playbook, not an analyst and not
    # a record; the author owns every step after it, including the terminal
    assert sync["steps"][0] == {"name": "Start", "type": "start", "requires_record": False,
                                "comment": sync["steps"][0]["comment"],
                                "next": "Get Records"}
    assert [s["name"] for s in sync["steps"]] == ["Start", "Get Records", "Apply", "DONE"]
    assert "next" not in sync["steps"][3] or sync["steps"][3]["next"] is None, \
        "the author's terminal step stays terminal"
    # and the whole collection still compiles clean under the data-ingest ruleset
    res = _compile(_spec(sync_steps=steps, sync_description="Keeps the records current."))
    assert rs.detect_rulesets(res.fsr_json) == ["data-ingest"]
    assert rs.validate(res.fsr_json, ["data-ingest"]) == []


@pytest.mark.parametrize("kw", [
    {"sync_steps": [{"type": "set_variable"}]},            # no name
    {"sync_steps": [{"name": "Start"}]},                   # template's own step
    {"sync_steps": [{"name": "A"}, {"name": "A"}]},        # duplicate names
    {"sync_description": "without steps"},                 # description needs steps
    {"sync_steps": ["nope"]},                              # not a dict
])
def test_rejects_bad_sync_spec(kw):
    with pytest.raises(ValueError):
        _spec(**kw)


def test_blank_cap_falls_back_to_the_spec_default():
    """The wizard sends an unedited optional field as ''; the cap must not read as 0."""
    text = render_ingestion_yaml(_spec(max_items=300, fetch_connector="acme-edr", fetch_operation="get",
                                       fetch_params={"limit": "{{ vars.max_items }}"}))
    assert "(vars.max_items | int) or 300" in text
    fetch = next(p for p in yaml.safe_load(text)["playbooks"] if p["name"] == "> Acme EDR > Fetch")
    over = [c["when"] for s in fetch["steps"] for c in s.get("conditions", []) if c.get("display") == "Over Cap"]
    assert over and "(vars.record_cap | int)" in over[0]   # parsed: the dumped YAML may wrap the line
    assert "{{ vars.record_cap }}" in text             # Fetch's own params read it too
    assert "vars.max_items }}" not in text.replace("(vars.max_items | int) or 300 }}", "")
