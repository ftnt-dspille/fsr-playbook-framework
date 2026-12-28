# Collection readiness: schema and wire shape

A collection can declare what must be true before it works: its connectors have
a configuration, a system setting is on, a record exists, an operator has changed
an example value, and so on. The compiler validates the declaration and writes it
onto the box. The Playbook Control Panel widget reads it there and checks each item.

This page is the contract for anything that reads the readiness document from the
box. To add a checklist to a collection, start with [READINESS_AUTHORING.md](READINESS_AUTHORING.md). It mirrors [SETTINGS_SCHEMA.md](SETTINGS_SCHEMA.md).

## Authoring

```yaml
collection: IOC Auto-Block
settings:
  - {name: soc_admin_emails, kind: email_list}
readiness:
  connectors: auto
  checks:
    - {id: taxii_on, kind: system_setting, label: TAXII server enabled,
       setting: taxii, path: status.enabled, equals: true, fix: link}
    - {id: block_feed, kind: record_exists, label: Auto-Block dataset,
       module: system_queries, where: {name: Example Block Feed},
       fix: {run: Setup Block Feed}}
    - {id: admin_email, kind: setting_changed, setting: soc_admin_emails,
       not: [soc@example.com], label: SOC admin e-mail changed from the example}
    - {id: ad_lookup, kind: connector_action, connector: activedirectory,
       operation: global_search, params: {search_object: User},
       expect: ok, cost: slow, label: Directory lookup answers}
    - {id: fgt_feed, kind: manual, group: FortiGate, label: FortiGate external connector points at the TAXII URL,
       help: "Security Fabric > External Connectors; the URL ends ?stix=2.1&limit=5000"}
    - {id: fgt_policy, kind: manual, group: FortiGate, label: Deny policy uses the feed, after: fgt_feed}
playbooks:
  - name: Block IOC
    steps:
      - {name: start, type: start, next: Configuration}
      - name: Configuration
        type: set_variable
        next: Done
        vars:
          soc_admin_emails: ["soc@example.com"]
      - {name: Done, type: end}
  - name: Setup Block Feed
    steps:
      - {name: start, type: start, next: Configuration}
      - name: Configuration
        type: set_variable
        next: Done
        vars:
          feed_name: Example Block Feed
      - {name: Done, type: end}
```

| key | applies to | meaning |
|---|---|---|
| `connectors` | block | `auto` (default), `none`, or a list of connector names or `{name, useCase}` mappings. See below. |
| `useCases` | block | list of use case mappings; default empty. See below. |
| `checks` | block | list of check mappings; default empty |
| `id` | check | required; `[a-z0-9_-]+`, unique within the collection |
| `kind` | check | required; one of `system_setting`, `record_exists`, `setting_changed`, `global_variable`, `role_permission`, `connector_action`, `manual` |
| `useCase` | check | optional: a use case id or a list of them; the check counts only when one is chosen. No tag: always counts |
| `label` | check | required; non-empty display text |
| `help` | check | optional help text |
| `after` | check | optional id of another check that must come first; no cycles |
| `fix` | check | optional: `link`, `{run: <playbook name>}` or `{url: "/modules/..."}` |
| `cost` | check | optional: `fast` (default) or `slow` (the widget runs it after first paint) |
| `group` | check | optional display group, such as a product name (`FortiGate`). The widget groups checks by it; left out, the widget picks one (the connector's product, or the box itself) |

### connectors

- `auto` (the default when the block is present): every distinct connector called by
  any step of the collection's playbooks, sorted by name. The built-in connectors
  `code-snippet` and `cyops_utilities` need no configuration, so `auto` leaves them out.
- `none`: no connectors.
- A list: exactly these names, in this order. A listed name no step calls is still
  checked, with no pinned configs and no version.

### Check kinds

| kind | required keys | optional keys | checks |
|---|---|---|---|
| `system_setting` | `setting`, `path`, `equals` | | the value at `path` of the named system setting equals `equals` |
| `record_exists` | `module` | `where`, `min` | at least `min` (default 1) records of `module` match the `where` mapping (non-empty when given; left out, every record counts) |
| `setting_changed` | `setting`, `not` | | the value of `setting` is none of the values in `not` (a list, non-empty) |
| `global_variable` | `name` | `not`, `starts` | the global variable is set and is none of the values in `not`; with `starts`, its value begins with that text (a status a setup playbook writes) |
| `role_permission` | `role`, `module` | `grants` | the role has the listed rights on the module: any of `create`, `read`, `update`, `delete`, `execute`; default all |
| `connector_action` | `connector`, `operation` | `params`, `expect` | a read-only operation returns ok, or fails when `expect: error` |
| `manual` | | | the operator ticks it; nothing is checked on the box |

`setting` in `setting_changed` must be a Configuration var of the collection: a
declared `settings:` name, or a var of a Configuration step.

### useCases

What the setup wizard offers. Turning a use case on switches on its playbooks and schedules.

```yaml
readiness:
  connectors: [{name: servicenow, useCase: B}]
  useCases:
    - id: A
      label: Policy creation
      summary: Builds a policy from each request.
      default: on
      playbooks: ["collection:Policy Requests"]
      overview:
        metrics: [{label: Requests, module: policy_requests, tone: ok}]
        actions: [{playbook: Reset the demo, label: Reset}]
        steps: [{title: Follow the run, text: Each step is listed., tab: runs}]
    - {id: B, label: Change pull, default: off, requires: [A], schedules: [Rule pull (every 5 min)]}
```

| key | meaning |
|---|---|
| `id` | required; letters, digits, `_` or `-`; unique |
| `label`, `summary` | display text; the label defaults to the id |
| `default` | `on` (default) or `off` |
| `requires` | ids of use cases this one needs |
| `playbooks` | playbook names, or `collection:<name>` for a whole collection. They may be in another collection |
| `schedules` | scheduled task names |
| `overview` | `metrics` (`label`, `module`, optional `filters` of `{field, operator, value}` and `tone`: `ok`, `warn`, `bad`), `actions` (a playbook name or `{playbook, label}`), `steps` (`title`, optional `text` and `tab`) |

Names of playbooks in other collections and of schedules cannot be checked at compile time. The widget lists the
ones the box does not have.

### Rules enforced at compile time

- `kind` must be one of the seven kinds; `label` is required.
- Each check needs its kind's required keys; a key the kind does not use is an error.
- `id` must match `[a-z0-9_-]+` and be unique.
- Every `useCase` tag and `requires` entry must name a declared use case. Unknown keys are errors.
- `after` must name an existing check, and the `after` links must not form a cycle.
- `fix` must be one of the three forms. `fix.run` must name a playbook in this
  collection or in a use case (not checked when a use case takes in a whole `collection:<name>`). `fix.url` must be an app path starting with `/` (`#/` is read the same way).
- `cost`, when set, is `fast` or `slow`.
- Values must be plain JSON (strings, numbers, booleans, lists, mappings). A YAML date
  or other non-JSON value is an error.
- The collection must contain a Configuration step (a `set_variable` step named
  `Configuration`), because that is where the carrier lives.
- Authors must not write `_readiness` themselves; the compiler owns it.

## Carrier: `_readiness` on the box

Every Configuration step of the collection gets one extra var, `_readiness`. Its
value is a JSON-encoded string (not an object). The document is identical on every
Configuration step:

```json
{"v":1,
 "connectors":[
   {"name":"activedirectory","version":"2.4.0","configs":["primary"]},
   {"name":"fortigate-firewall","version":null,"configs":[]}],
 "checks":[
   {"id":"taxii_on","kind":"system_setting","label":"TAXII server enabled",
    "setting":"taxii","path":"status.enabled","equals":true,"fix":"link"},
   {"id":"block_feed","kind":"record_exists","label":"Auto-Block dataset",
    "module":"system_queries","where":{"name":"Example Block Feed"},
    "fix":{"run":"Setup Block Feed"}},
   {"id":"admin_email","kind":"setting_changed","label":"SOC admin e-mail changed from the example",
    "setting":"soc_admin_emails","not":["soc@example.com"]},
   {"id":"ad_lookup","kind":"connector_action","label":"Directory lookup answers",
    "connector":"activedirectory","operation":"global_search",
    "params":{"search_object":"User"},"expect":"ok","cost":"slow"},
   {"id":"fgt_feed","kind":"manual","label":"FortiGate external connector points at the TAXII URL",
    "help":"Security Fabric > External Connectors; the URL ends ?stix=2.1&limit=5000"},
   {"id":"fgt_policy","kind":"manual","label":"Deny policy uses the feed","after":"fgt_feed"}]}
```

- `v` is the document version. This page describes version `1`.
- `connectors` is the derived or explicit list, in order (derived lists are sorted).
  - `version` is the catalog version the compiler stamped on that connector's steps
    (the highest, if the steps differ), or `null` when no step carries one.
  - `configs` are the named connector configurations the steps pin (`config:`),
    sorted and de-duplicated. Empty when no step pins one.
- `useCases` is present only when the block declares some, and a connector entry then carries its `useCase` tag.
- `checks` keeps the authored order. It carries every key the author wrote, with
  `expect: "ok"` added to each `connector_action` check that sets none. Keys that were left out stay
  out, except `expect`.
- Keys starting with `_` are metadata. They are never settings and are excluded
  from settings drift checks.

Writing or reading the carrier is the widget's job. It reads `_readiness` from any
Configuration step it already loads. It does not write it. Values set in the
`Configuration` step come from `settings:` (see SETTINGS_SCHEMA.md).

## Round trip

`fsrpb pull` and `fsrpb pull-collection` rebuild the `readiness:` block from the
carrier and remove the carrier from the step vars. `connectors` comes back as `auto`
when the list equals what the playbooks derive, and as `none` or an explicit list
otherwise. Compiling the pulled YAML writes the carrier again with the same document.
`version` and `configs` are not authored, so they are derived again on compile.
