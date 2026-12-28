# Adding readiness to a collection

How to give any playbook collection a setup checklist that the Playbook Control
Panel widget shows on its **Readiness** tab and walks through in its **Setup
wizard**. The exact schema and wire format are in
[READINESS_SCHEMA.md](READINESS_SCHEMA.md); this page is the how-to.

## The short version

```yaml
readiness:
  checks:
    - {id: admin_email, kind: setting_changed, setting: soc_admin_emails,
       not: [soc@example.com], label: SOC admin e-mail changed from the example}
```

That alone already gives you every connector check (see below). Compile and push
as usual (`fsrpb push --instance <box> <file>.yaml`), then open the widget on
that collection.

## What you get for free

- **Connector checks.** `connectors: auto` is the default. Every connector a step
  calls gets three rows: it has a configuration, one configuration is the default
  (or the steps name theirs), and its healthcheck passes. Each row has **Open
  connector**, and the default row has **Set as default**.
- **Built-ins are skipped.** `auto` leaves out `code-snippet` and
  `cyops_utilities`. If your playbooks need a configured code snippet, list the
  connectors yourself: `connectors: [code-snippet, fortinet-fortimanager-json-rpc]`.
- **Groups.** Rows are grouped by product. A group with a failing row starts open
  and a passing group starts closed.
  - A connector row goes under its product: `fortinet-fortisase` becomes FortiSASE.
    `code-snippet`, `cyops_utilities` and `smtp` count as FortiSOAR.
  - `system_setting`, `record_exists` and `setting_changed` go under FortiSOAR.
  - A `manual` row goes under "To confirm".
  - `group: <name>` on a check overrides all of this.
- **Speed.** Fast checks run in one batch on open. Healthchecks and
  `connector_action` run after the first paint and are cached for 5 minutes.
- **Ticks persist.** A `manual` tick is stored on the box (`_readiness_state` on
  the Configuration step), so every operator sees it.

## Check kinds: what each is for

| kind | use it for | example |
|---|---|---|
| `system_setting` | a FortiSOAR system setting has a value | TAXII server on: `setting: taxii, path: status.enabled, equals: true` |
| `record_exists` | a record the use case needs is there, or at least `min` of them | a dataset by name; `module: ztpf_managers, min: 1` |
| `setting_changed` | an operator replaced a shipped example value | `setting: soc_admin_emails, not: [soc@example.com]` |
| `global_variable` | a global variable the playbooks read is filled in, or holds a status a setup playbook wrote | `name: FMG_Name, not: ["<name>"]`, or `name: Demo_Status, starts: READY` |
| `role_permission` | a role can work the module the playbooks use | `role: Full App Permissions, module: alerts, grants: [read, update]` |
| `connector_action` | something outside FortiSOAR exists, read through a connector | FortiSASE host group: `fortinet-fortisase` / `generic_api_call` with `params: {method: GET, endpoint: ...}` |
| `manual` | anything you cannot read from the box (a FortiGate policy, a person's sign-off) | `label: FortiGate deny policy uses the feed` |

Choose the cheapest kind that proves the point. Reach for `connector_action` only
when the fact lives on another product. It runs a real operation, so it must be
read-only, and it is marked slow automatically.

`record_exists` filters with `where: {field: value}`, which is an exact match on
each field (AND). Leave `where` out to count every record. A `min` above 1 shows
"2 of 3 needed" when it fails.

`setting_changed` can only name a Configuration var of the collection: a
`settings:` entry, or a var of a `Configuration` step.

## Several use cases in one collection

Declare `useCases` when people may want only part of a pack. The wizard then opens on a card per use case, and turning
one on switches on its playbooks and schedules. Tag checks and connectors with `useCase` so people are asked only for
what they chose; an untagged one always counts. Fields: [READINESS_SCHEMA.md](READINESS_SCHEMA.md#usecases).

## Order and the wizard

The wizard steps through rows in order, and `after: <id>` makes one row wait
for another. For example, devices come after the manager is added, and the
template walk-through comes after devices. A row whose `after` is not done yet
is shown but its buttons are disabled.

## Fix buttons and links

| `fix:` | button | does |
|---|---|---|
| `link` | Take me there | opens the page the kind implies (`system_setting`: the system configuration page) |
| `{url: /modules/ztpf_managers}` | Take me there | opens that page in FortiSOAR |
| `{run: <playbook in this collection>}` | Run setup | starts that manual playbook, then asks you to re-check |

Links are FortiSOAR app paths. The app routes are plain paths, not `#/` hashes;
`#/x` is still accepted and read as `/x`. These paths are known to be routes:

| page | path |
|---|---|
| a module's list | `/modules/<module>` |
| add a record | `/modules/<module>/add` |
| one connector (as Open connector uses) | `/content-hub/my-content/?contentType=connector&searchText=<connector name>` |
| connectors | `/connectors` |
| system configuration | `/system/system-configuration/application-configuration` |
| playbooks | `/playbooks` |

`setting_changed` needs no link: **Take me to the field** opens the widget's own
Settings tab.

## Where the checklist lives

The compiler writes the checklist onto every `Configuration` step (a
`set_variable` step with that name) as `_readiness`, so the collection needs one.
A pack whose playbooks have no Configuration step, like ZTPF, gets a small extra
collection holding one manual playbook with a Configuration step. The operator
picks that collection in the widget (example below).

## Not possible yet

- Comparing values between records, or any check other than "exists / at least N"
  on a module.
- Reading a FortiGate or other device setting directly. Use `connector_action`
  when a connector can read it, otherwise `manual` with a `help` that says where
  to look.
- Links to one record by name. Link to the module list instead.

## Worked example: a pack with no Configuration step

```yaml
collection: 10 - SP - ZTPF - Setup
readiness:
  connectors: [code-snippet, fortinet-fortimanager-json-rpc]   # code-snippet must be listed
  checks:
    - {id: manager, kind: record_exists, module: ztpf_managers, min: 1,
       label: At least one FortiManager is added, fix: {url: /modules/ztpf_managers}}
    - {id: devices, kind: record_exists, module: ztpf_devices, min: 1, after: manager,
       label: Devices are pulled in from the FortiManager, fix: {url: /modules/ztpf_devices}}
    - {id: template_walk, kind: manual, after: devices,
       label: Walked through creating a ZTPF template,
       help: "ZTPF > Templates > Add: name it, pick the manager, choose the type, add variables, save"}
    - {id: template, kind: record_exists, module: ztpf_templates, min: 1, after: template_walk,
       label: At least one ZTPF template exists, fix: {url: /modules/ztpf_templates}}
playbooks:
  - name: ZTPF - Setup Checklist
    steps:
      - {name: Start, type: start, next: Configuration}
      - {name: Configuration, type: set_variable, next: Done, vars: {checklist: ZTPF setup}}
      - {name: Done, type: end}
```

The authoring example in [READINESS_SCHEMA.md](READINESS_SCHEMA.md) uses five of the
kinds, with `group:` to put the FortiGate ticks under FortiGate.
