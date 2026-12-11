# Collection settings: schema and wire shape

A collection can declare operator-facing settings (thresholds, admin e-mail lists,
durations). The values live in each playbook's `Configuration` step, so the box is
the source of truth at run time. This page is the contract for anything that reads
the schema from the box, such as the Playbook Control Panel widget.

## Authoring

```yaml
collection: IOC Auto-Block
settings:
  - {name: soc_admin_emails, kind: email_list, label: SOC admins, tooltip: Who gets the block report}
  - {name: fg_critical, kind: integer, min: 0, max: 100}
  - {name: initial_block_seconds, kind: duration, unit: hours, min: 1, max: 168}
  - {name: mode, kind: select, options: [observe, enforce]}
  - {name: enforce_group, kind: text, visible_when: {setting: mode, equals: enforce}}
playbooks:
  - name: Block IOC
    steps:
      - {name: start, type: start, next: Configuration}
      - name: Configuration
        type: set_variable
        next: Done
        vars:
          soc_admin_emails: ["soc@example.com"]
          fg_critical: 50
          initial_block_seconds: 2
          mode: observe
          enforce_group: ""
      - {name: Done, type: end}
```

| key | applies to | meaning |
|---|---|---|
| `name` | all | identifier; the Configuration var it binds to |
| `kind` | all | `text`, `textarea`, `integer`, `select`, `ipv4`, `email_list`, `boolean`, `duration` |
| `label` | all | display label (default: `name`) |
| `tooltip` | all | help text |
| `min`, `max` | `integer`, `duration` | inclusive bounds |
| `options` | `select` | non-empty list of distinct strings |
| `unit` | `duration` (required) | `seconds`, `minutes`, `hours` or `days`; the stored value is an integer count of this unit |
| `visible_when` | all | `{setting: <other setting>, equals: <value>}`; show this field only then |

Rules enforced at compile time (`fsrpb validate`, `fsrpb push`):

- Every setting must be a var of at least one Configuration step: a `set_variable`
  step named `Configuration` in the same collection. A setting bound nowhere is an error.
- A setting may be a var of several Configuration steps (for example one shared
  e-mail list). It is written to each of them.
- A literal value must fit its kind (integer in range, select value in `options`,
  IPv4 address, e-mail list, and so on).
- A Jinja value (`{{ ... }}`) is allowed in a Configuration var. It is not checked and
  it is flagged `read_only` in the schema.
- Authors must not write `_settings_schema` themselves; the compiler owns it.

## Carrier: `_settings_schema` on the box

Every Configuration step that carries at least one setting gets one extra var,
`_settings_schema`. Its value is a JSON-encoded string (not an object):

```json
{"v":1,"settings":[
  {"name":"soc_admin_emails","kind":"email_list","label":"SOC admins",
   "tooltip":"Who gets the block report","read_only":false,"order":1},
  {"name":"fg_critical","kind":"integer","label":"fg_critical",
   "min":0,"max":100,"read_only":false,"order":2},
  {"name":"initial_block_seconds","kind":"duration","label":"initial_block_seconds",
   "min":1,"max":168,"unit":"hours","read_only":false,"order":3}
]}
```

- `v` is the schema version. This page describes version `1`.
- `settings` lists only the settings this step carries, in collection order.
- `label` is always present (defaults to `name`). `tooltip`, `min`, `max`, `options`,
  `unit` and `visible_when` appear only when set.
- `read_only` is true when this step's value is a Jinja expression. The UI shows it
  and never writes it.
- `order` is the setting's position in the collection's `settings:` list.
- Keys starting with `_` are metadata. They are never settings and are excluded from
  drift checks.

A widget reads the schema by parsing `_settings_schema` on each `Configuration` step.
Settings with the same `name` on several steps are one field: union the entries,
sort by `order`, and write the value to every step that carries it.

Writing a value: `PUT /api/3/workflow_steps/<uuid>` with only `arguments` changed
(the step's flat var map, with `_settings_schema` left as it is). New runs use the new
values.

## Round trip

`fsrpb pull` and `fsrpb pull-collection` rebuild the `settings:` block from the carrier
and remove the carrier from the step vars. Compiling the pulled YAML writes the carrier
again with the same schema.

## Drift guard and pull-settings

The box can be edited from the dashboard, so the YAML and the box can disagree.

- `fsrpb push` compares the Configuration vars (excluding `_` keys) of each playbook
  that already exists on the box with the YAML. If a value differs, or the box holds a
  var the YAML lacks, the push is refused with a diff (exit code 3). YAML-only vars
  are not drift; they are added.
  - `--take-box`: rewrite the YAML's values from the box (comments are kept), then push.
    Input must be YAML, not compiled JSON.
  - `--overwrite-box`: skip the check and publish the YAML values. A push merges step
    arguments, so box-only vars stay on the box.
- `fsrpb pull-settings <yaml> --instance <name>` writes the box's Configuration values
  into the YAML in place, keeping comments and key order. It changes nothing else.
