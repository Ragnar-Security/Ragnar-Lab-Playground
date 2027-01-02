"""The cloud runbook, the operator examples and the production compose file
agree with the code: every cloud setting is documented and reaches the
container, the example catalog validates on a Proxmox-only portal, the IAM
example is scoped to the site, and no real site identity is committed."""

import importlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

from app import lab_network
from app.backends.template_spec import backend_block, validate_group_backends
from app.routes import vm_creation
from app.template_manager import validate_template_config

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = ROOT / "docs" / "CLOUD_BACKENDS.md"
# The cost model as priced when the cloud backends were designed; a change
# to the runbook's table must change this copy too, on purpose.
COST_TABLE = [
    "| Item | While a session runs | Between sessions |",
    "|---|---|---|",
    "| VPC, subnets, security groups, firewall rules, routes | free | free |",
    "| Router, AWS `t4g.nano` plus public IPv4 | about $0.009/h | 8 GB gp3 disk, about $0.64/month |",
    "| Router, GCP `e2-micro` plus external IPv4 | about $0.013/h (e2-micro is free-tier eligible"
    " in some US regions) | 10 GB disk, about $0.40/month |",
    "| NAT gateway | **not used** (AWS would be $0.045/h plus $0.045/GB, about $33/month standing)"
    " | none |",
    "| Lab machine, e.g. AWS `t3.medium` | about $0.042/h each | none (deleted) |",
    "| Lab machine, e.g. GCP `e2-medium` | about $0.034/h each | none (deleted) |",
    "| Lab disk, 30 GB | about $0.003/h each | none (deleted with the instance) |",
]

CLOUD_ENV = {
    "ENABLED_BACKENDS", "LAB_SITE_ID", "VLAN_BANDS",
    "AWS_REGION", "AWS_AVAILABILITY_ZONE", "AWS_LAB_VPC_ID", "AWS_LAB_CIDR",
    "AWS_ROUTER_INSTANCE_ID", "AWS_MAX_VMS", "AWS_ROUTER_IDLE_MINUTES", "AWS_CLIENT_CIDRS",
    "AWS_LAUNCH_TIMEOUT_SECONDS", "AWS_TERMINATE_TIMEOUT_SECONDS",
    "GCP_PROJECT", "GCP_REGION", "GCP_ZONE", "GCP_NETWORK", "GCP_LAB_CIDR",
    "GCP_ROUTER_INSTANCE", "GCP_MAX_VMS", "GCP_ROUTER_IDLE_MINUTES",
    "GCP_OPERATION_TIMEOUT_SECONDS",
}
# Settings an enabled cloud cannot run without (app/config.py _CLOUD_REQUIRED
# plus the caps and the site).
CLOUD_REQUIRED_VALUES = {
    "LAB_SITE_ID": "site-a",
    "AWS_REGION": "us-test-1", "AWS_AVAILABILITY_ZONE": "us-test-1a",
    "AWS_LAB_VPC_ID": "vpc-placeholder", "AWS_ROUTER_INSTANCE_ID": "i-placeholder",
    "AWS_MAX_VMS": "3",
    "GCP_PROJECT": "project-placeholder", "GCP_REGION": "region-test1",
    "GCP_ZONE": "region-test1-a", "GCP_NETWORK": "network-placeholder",
    "GCP_ROUTER_INSTANCE": "router-placeholder", "GCP_MAX_VMS": "2",
}
# Credentials reach the container only through the operator-owned override.
CREDENTIAL_ENV = {
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "AWS_PROFILE", "AWS_SHARED_CREDENTIALS_FILE", "GOOGLE_APPLICATION_CREDENTIALS",
}

REQUIRED_HEADINGS = {
    "## Safety model and ownership",
    "## Shared address plan",
    "## AWS one-time setup",
    "## Google Cloud one-time setup",
    "## Router Tailscale flags",
    "## Using another VPN (AWS Client VPN, site-to-site)",
    "## No VPN (internal network)",
    "## Capacity and quota checks",
    "## Cost model",
    "## Configure and validate the portal",
    "## Apply the Headscale policy",
    "## Apply jumpbox VLAN isolation",
    "## Teardown and incident response",
}

# Shapes of real provider identifiers: EC2 resource ids, 12-digit AWS account
# numbers, named AWS/GCP regions and zones. Placeholders such as <aws-vpc-id>
# never match.
REAL_ID_PATTERNS = re.compile(
    r"\b(?:vpc|subnet|sg|i|ami|eni|rtb|igw|vol|eipalloc)-[0-9a-f]{8,17}\b"
    r"|\b\d{12}\b"
    r"|\b(?:us|eu|ap|sa|ca|me|af|il)-(?:gov-)?(?:east|west|north|south|central"
    r"|northeast|northwest|southeast|southwest)-\d[a-z]?\b"
    r"|\b(?:us|europe|asia|australia|northamerica|southamerica|me|africa)-"
    r"(?:central|east|west|north|south|northeast|southeast|southwest)\d(?:-[a-f])?\b"
)


def _load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


preflight_env = _load_script("preflight_env")


def parse_env_keys(path):
    return set(preflight_env.parse_env(path.read_text(encoding="utf-8")))


def markdown_headings(path):
    """Every ATX heading outside fenced code blocks, as written."""
    headings, fenced = set(), False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and re.match(r"#{1,6} ", line):
            headings.add(line.rstrip())
    return headings


def _section(text, heading):
    """The lines under `heading` up to the next heading of the same or a
    higher level, outside fenced code."""
    level = len(heading) - len(heading.lstrip("#"))
    lines, inside, fenced = [], False, False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        if not fenced and re.match(r"#{1,6} ", line):
            depth = len(line) - len(line.lstrip("#"))
            if inside and depth <= level:
                break
            if line.rstrip() == heading:
                inside = True
                continue
        if inside:
            lines.append(line)
    assert inside, f"no section {heading!r}"
    return lines


def _fenced_blocks(text, language):
    # Fences may be indented under a list item.
    return re.findall(rf"^[ ]*```{language}\n(.*?)^[ ]*```", text, re.MULTILINE | re.DOTALL)


def _table_rows(lines):
    return [line.strip() for line in lines if line.strip().startswith("|")]


# ---- .env.example ----------------------------------------------------------

def test_env_example_covers_every_cloud_config_name():
    keys = parse_env_keys(ROOT / ".env.example")
    assert CLOUD_ENV <= keys


# Catches an example that switches a copied .env to a cloud, or that ships a
# value the preflight would refuse for a cloud setting.
def test_env_example_keeps_proxmox_default_and_inert_cloud_settings():
    env = preflight_env.parse_env((ROOT / ".env.example").read_text(encoding="utf-8"))
    assert env["ENABLED_BACKENDS"] == "proxmox"
    reported = {problem.split(":", 1)[0] for problem in preflight_env.problems(env)}
    assert not reported & (CLOUD_ENV | {"FIXED_NODE"})
    for key in CLOUD_REQUIRED_VALUES:
        assert env[key] == "", f"{key} must stay empty in the example"


# ---- templates.example.yaml ------------------------------------------------

def test_template_example_has_valid_neutral_blocks_for_all_backends(monkeypatch):
    # Catches an example that only validates when a cloud is enabled.
    monkeypatch.setattr(importlib.import_module("app.config"),
                        "ENABLED_BACKENDS", ("proxmox",))
    catalog = yaml.safe_load((ROOT / "templates.example.yaml").read_text())
    group = next(g for g in catalog["deployment_groups"]
                 if g["display_name"] == "multi-backend-example")
    machine = group["templates"][0]
    assert "backend" not in group and "backend" not in machine
    assert group["enabled"] is False
    assert machine["aws"] == {"image_id": "<aws-ami-id>", "instance_type": "t3.medium", "disk_gb": 30}
    assert machine["gcp"] == {"image": "projects/<gcp-project>/global/images/<image-name>",
                              "machine_type": "e2-medium", "disk_gb": 30}
    # The flat legacy form is the Proxmox spec unchanged (the nested proxmox:
    # overlay is shown in a comment so test_templates_config holds).
    assert machine["template_locations"]
    assert set(machine["template_locations"]) == set(machine["storage_locations"])
    assert backend_block(machine, "proxmox") == machine
    assert validate_template_config(catalog) == ([], [])


# Catches cloud blocks that look right but would be refused the moment the
# operator sets backend: aws|gcp after enabling that backend.
@pytest.mark.parametrize("backend", ["aws", "gcp"])
def test_template_example_cloud_blocks_validate_once_that_backend_is_selected(backend):
    catalog = yaml.safe_load((ROOT / "templates.example.yaml").read_text())
    group = next(g for g in catalog["deployment_groups"]
                 if g["display_name"] == "multi-backend-example")
    assert validate_group_backends({**group, "backend": backend}, (backend,)) == []


# ---- docs/MULTI_MACHINE_LABS.md ---------------------------------------------

def test_multi_machine_doc_names_every_key_and_refusal():
    path = ROOT / "docs" / "MULTI_MACHINE_LABS.md"
    assert path.is_file(), "missing the multi-machine labs operator guide"
    guide = path.read_text(encoding="utf-8")
    keys = {"address", "dns", "start_after", "ready", "LAB_FIXED_HOSTS", "accept_lab_network.py"}
    assert not {key for key in keys if f"`{key}`" not in guide}

    refusals = " ".join(" ".join(_section(guide, "## Refusals")).split()).casefold()
    required = {
        "is not supported on LXC machines",
        "cannot be used in a koth game",
        "need the proxmox backend",
        "is not in the internal or group-internal band",
        lab_network.NOT_ACTIVATED,
        vm_creation.LAB_NETWORK_BUSY,
        vm_creation.LAB_ADDRESS_TAKEN.format(address="<address>"),
        vm_creation.LAB_ADDRESS_CLEANUP,
        vm_creation.LAB_ADDRESS_UNRESOLVED.format(address="<address>"),
        vm_creation.LAB_ADDRESS_UNREADABLE,
    }
    assert not {message for message in required if message.casefold() not in refusals}


# ---- docs/CLOUD_BACKENDS.md ------------------------------------------------

def test_cloud_runbook_contains_required_operator_sections_and_no_site_identity():
    headings = markdown_headings(RUNBOOK)
    assert REQUIRED_HEADINGS <= headings
    assert not REAL_ID_PATTERNS.search(RUNBOOK.read_text())


@pytest.mark.parametrize("path", [".env.example", "templates.example.yaml"])
def test_examples_carry_no_site_identity(path):
    assert not REAL_ID_PATTERNS.search((ROOT / path).read_text())


# Catches a hand-edited price drifting from the cost model.
def test_runbook_cost_table_reproduces_the_cost_model_exactly():
    runbook = _table_rows(_section(RUNBOOK.read_text(), "## Cost model"))
    assert len(COST_TABLE) == 9
    assert runbook == COST_TABLE


def _iam_policy():
    policies = [json.loads(block) for block in _fenced_blocks(RUNBOOK.read_text(), "json")
                if '"Statement"' in block]
    assert len(policies) == 1, "exactly one IAM policy example"
    return policies[0]


def _actions(statement):
    actions = statement["Action"]
    return [actions] if isinstance(actions, str) else actions


# Catches an IAM example that lets the portal terminate or delete what another
# site (or the operator) owns, or that grants writes on Resource "*".
def test_iam_example_scopes_every_write_to_the_site():
    statements = _iam_policy()["Statement"]
    site_tag = "ec2:ResourceTag/lab-playground-site"
    for statement in statements:
        assert statement["Effect"] == "Allow"
        resources = statement["Resource"]
        if "*" in ([resources] if isinstance(resources, str) else resources):
            assert all(a.startswith("ec2:Describe") for a in _actions(statement)), statement
    by_action = {}
    for statement in statements:
        for action in _actions(statement):
            by_action.setdefault(action, []).append(statement)
    for action in ("ec2:TerminateInstances", "ec2:DeleteSecurityGroup", "ec2:DeleteSubnet",
                   "ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupEgress"):
        assert by_action[action], action
        for statement in by_action[action]:
            assert statement["Condition"]["StringEquals"][site_tag] == "<site-id>", action
    launches = [s for s in by_action["ec2:RunInstances"]
                if any(r.endswith(":instance/*") for r in s["Resource"])]
    assert launches and all(
        s["Condition"]["StringEquals"]["aws:RequestTag/lab-playground-site"] == "<site-id>"
        for s in launches)
    for action in ("ec2:StartInstances", "ec2:StopInstances"):
        for statement in by_action[action]:
            assert statement["Resource"] == [
                "arn:aws:ec2:<aws-region>:<aws-account-id>:instance/<router-instance-id>"]
    for statement in by_action["ec2:CreateTags"]:
        assert set(statement["Condition"]["ForAllValues:StringEquals"]["aws:TagKeys"]) <= {
            "Name", "lab-playground-site", "lab-playground-vmid", "lab-playground-deployment",
            "lab-playground-expires", "lab-playground-slot", "lab-playground-kind",
            "lab-playground-created"}


def _override_examples():
    """Each copyable credentials override, keyed by its first-line label."""
    examples = {}
    for block in _fenced_blocks(RUNBOOK.read_text(), "yaml"):
        first = block.strip().splitlines()[0]
        if first.startswith("# docker-compose.cloud.yml"):
            examples[first] = yaml.safe_load(block)["services"]["vm-automation"]
    return examples


def _override_env_names(service):
    return {entry.split("=", 1)[0] for entry in service.get("environment", [])}


# Catches an override that demands the other cloud's credentials, so an
# AWS-only or GCP-only operator copying it fails before the app starts.
def test_credentials_overrides_are_per_cloud():
    examples = _override_examples()
    aws = [s for label, s in examples.items() if "AWS only" in label]
    gcp = [s for label, s in examples.items() if "GCP only" in label]
    assert len(aws) == 1 and len(gcp) == 1, sorted(examples)
    [aws], [gcp] = aws, gcp
    assert _override_env_names(aws) == {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"}
    assert "volumes" not in aws
    assert _override_env_names(gcp) == {"GOOGLE_APPLICATION_CREDENTIALS"}
    [mount] = gcp["volumes"]
    assert mount["read_only"] is True
    assert mount["target"] == gcp["environment"][0].split("=", 1)[1]
    assert len(examples) == 3, "AWS only, GCP only, and one labelled combined example"
    [both] = [s for label, s in examples.items() if "both" in label]
    assert _override_env_names(both) == _override_env_names(aws) | _override_env_names(gcp)


# Catches the runbook and example disagreeing on which source CIDR a Client
# VPN endpoint presents, or a live AWS_CLIENT_CIDRS change being documented
# without restarting every portal process (each reads it once, at startup).
def test_other_vpn_runbook_names_each_source_cidr_and_the_restart():
    section = "\n".join(_section(RUNBOOK.read_text(),
                                 "## Using another VPN (AWS Client VPN, site-to-site)"))
    for needle in ("https://docs.aws.amazon.com/vpn/latest/clientvpn-admin/what-is.html",
                   "https://docs.aws.amazon.com/vpn/latest/clientvpn-admin/cvpn-tgw.html",
                   "**associated with a VPC subnet**", "**target subnet's** CIDR",
                   "**associated with a Transit Gateway**", "**client CIDR**",
                   "**on-premises ranges**", "`ss -tn`",
                   "preflight_env.py --summary .env", "Never a rolling restart",
                   "docker compose -f docker-compose.prod.yml up -d --force-recreate vm-automation"):
        assert needle in section, needle
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for needle in ("associated with a VPC subnet: that dedicated target",
                   "associated with a Transit Gateway: the endpoint's",
                   "the on-premises ranges", "ss -tn"):
        assert needle in example, needle
    assert "client pool" not in example


def test_jumpbox_doc_documents_vlan_isolation():
    headings = markdown_headings(ROOT / "docs" / "JUMPBOX.md")
    assert "### VLAN isolation" in headings
    section = "\n".join(_section((ROOT / "docs" / "JUMPBOX.md").read_text(), "### VLAN isolation"))
    for needle in ("--isolate-vlans", "--allow-vlans", "systemctl disable --now "
                   "jumpbox-vlan-isolation.service", "nft list table inet jumpbox_vlan_isolation"):
        assert needle in section, needle
    # J2 is VLAN to VLAN only; the egress drop does not wait for it.
    assert 'oifname != "tailscale0"' not in section


# Catches the lab egress drop (every --apply, its own table) or the peer
# watchdog losing its documentation.
def test_jumpbox_doc_documents_lab_egress_and_the_peer_watchdog():
    text = (ROOT / "docs" / "JUMPBOX.md").read_text()
    egress = "\n".join(_section(text, "### Lab egress: routed lab traffic leaves only to the tailnet"))
    for needle in ("every `--apply` installs `inet jumpbox_lab_egress`",
                   'iifname "vlan*" oifname != "tailscale0" counter drop',
                   # The rule's one-line statement, kept verbatim.
                   "Lab VMs have no egress except the student's",
                   "nft list table inet jumpbox_lab_egress"):
        assert needle in egress, needle
    watchdog = "\n".join(_section(text, "### Headscale peer watchdog"))
    for needle in ("scripts/headscale_peer_watchdog.sh", "OnUnitActiveSec=5min",
                   "HEADSCALE_WATCHDOG_MIN_RESTART_INTERVAL", "never writes or reloads the policy"):
        assert needle in watchdog, needle


# Catches the canonical changeover runbook losing stage 4 or the pre-mutation
# preflight, and a rollback that starts the outgoing Headscale database under
# the incoming policy (or the reverse), which Headscale can refuse to start.
def test_term_changeover_doc_documents_stage_4_preflight_and_rollback():
    text = (ROOT / "docs" / "TERM_CHANGEOVER.md").read_text()
    for needle in ("### 4. Apply the Headscale policy", "apply_headscale_policy.sh --preflight",
                   "nothing was changed", "JUMPBOX_SSH",
                   "verified: the jumpbox\nlists every roster device as a peer.",
                   "sha256sum <host-policy-file>"):
        assert needle in text, needle
    restore = "\n".join(_section(text, "### Restore Headscale: database, key file and policy together"))
    block = _fenced_blocks(restore, "bash")[0]
    order = [block.index(step) for step in (
        "&& echo lines-ok", "docker compose stop headscale", 'undo_file apply "$DB_LINE"',
        'undo_file apply "$KEYS_LINE"', 'undo_file apply "$POLICY_LINE"', "docker compose start headscale",
        "headscale policy check --file", "headscale users list")]
    assert order == sorted(order), order
    rollback = "\n".join(_section(text, "## Rollback"))
    assert "kill -s HUP" not in rollback
    readme = (ROOT / "README.md").read_text()
    assert "| `JUMPBOX_SSH` |" in readme and "| `JUMPBOX_PEER_WAIT` |" in readme


ROLLOUT = ROOT / "docs" / "INTERNAL_VLAN_ROLLOUT.md"


# Same rule for the rollout runbook's Procedure R.
def test_rollout_procedure_r_restores_headscale_as_one_stopped_set():
    text = ROLLOUT.read_text()
    procedure = "\n".join(_section(text, "### Procedure R: restore Headscale as one set"))
    order = [procedure.index(step) for step in (
        "&& echo lines-ok", "docker compose stop headscale", 'undo_file apply "$DB_LINE"',
        'undo_file apply "$KEYS_LINE"', 'undo_file apply "$POLICY_LINE"', "docker compose start headscale",
        "headscale policy check --file", "headscale users list")]
    assert order == sorted(order), order
    assert "kill -s HUP" not in procedure
    assert 'docs/TERM_CHANGEOVER.md` "Undo one file"' in procedure
    changeover = "\n".join(_section(text, "## 5. Run the changeover"))
    for line in ("absent-before:", "backup:", "verified: the jumpbox lists every roster device"):
        assert line in changeover, line


# Catches the rollout runbook losing its placeholders, or the links that
# make it the one place the procedure lives.
def test_rollout_runbook_is_linked_and_carries_no_site_identity():
    text = ROLLOUT.read_text()
    assert not REAL_ID_PATTERNS.search(text)
    assert "VLAN_BANDS" in text and "JUMPBOX_VLAN_BANDS" in "\n".join(_section(text, "## 2. Deploy the portal"))
    assert "docs/INTERNAL_VLAN_ROLLOUT.md" in (ROOT / "CHANGELOG.md").read_text()
    assert "docs/INTERNAL_VLAN_ROLLOUT.md" in (ROOT / "docs" / "TERM_CHANGEOVER.md").read_text()


# Catches the upgrade's VLAN pair audit precondition being given without
# the layout it must be checked against: a pre-upgrade portal's export has
# no VLAN_BANDS, so the audit refuses it without --bands. TERM_CHANGEOVER.md
# and the README audit an upgraded portal, whose export carries its layout.
@pytest.mark.parametrize("doc", [ROLLOUT, ROOT / "CHANGELOG.md"])
def test_upgrade_pair_audit_names_the_new_layout(doc):
    text = " ".join(doc.read_text().split())
    commands = re.findall(r"python3 scripts/audit_vlan_pairs\.py[^`]*", text)
    assert commands
    for command in commands:
        assert '--bands "$NEW_VLAN_BANDS"' in command, command
    assert "NEW_VLAN_BANDS=" in text


# Catches the policy preflight required before the portal upgrade: it renders
# the policy from the portal's export, and a 1.1.0 export has no
# config.vlan_bands, so on the upgrade path it can only pass afterwards.
def test_policy_preflight_is_checked_after_the_portal_upgrade():
    text = ROLLOUT.read_text()
    preconditions = "\n".join(_section(text, "## 1. Preconditions and pre-change records"))
    deploy = " ".join("\n".join(_section(text, "## 2. Deploy the portal")).split())
    assert "preflight passed" not in preconditions
    assert "apply_headscale_policy.sh --preflight" in deploy and "preflight passed" in deploy
    notes = " ".join((ROOT / "CHANGELOG.md").read_text().split())
    precondition = notes[notes.index("1. **Preconditions.**"):notes.index("2. **Deploy the portal**")]
    assert "--preflight" not in precondition
    deploy_step = notes[notes.index("2. **Deploy the portal**"):notes.index("3. **Adopt the jumpbox.**")]
    assert "apply_headscale_policy.sh --preflight" in deploy_step


# Catches section 3 expecting the tailnet_internal drops and staff sets:
# section 3 installs an empty protection, so the table then holds only the
# two vlan rules; they arrive with section 9's apply.
def test_rollout_checks_the_tailnet_drops_only_after_the_protection_apply():
    text = ROLLOUT.read_text()
    adopt = " ".join("\n".join(_section(text, "## 3. Adopt the jumpbox")).split())
    isolate = " ".join("\n".join(_section(
        text, "## 9. Group and KOTH internal-network isolation (Proxmox)")).split())
    assert "two `tailnet_internal` drops" not in adopt and "`tailnet_staff_v4`" not in adopt
    assert 'oifname != "tailscale0" counter drop' in adopt and "no set" in adopt
    assert "`tailnet_internal`" in isolate and "`tailnet_staff_v4`" in isolate


# Catches an operator running the changeover from the deploy bundle, which
# does not ship it, or from a checkout of another release than the portal's.
def test_the_changeover_runs_from_a_checkout_of_the_release_tag():
    changeover = " ".join((ROOT / "docs" / "TERM_CHANGEOVER.md").read_text().split())
    bundle = " ".join((ROOT / "docs" / "DEPLOY-FROM-RELEASE.md").read_text().split())
    for command in ("git clone https://github.com/Ragnar-Security/Ragnar-Lab-Playground.git ~/lab-playground",
                    "git -C ~/lab-playground fetch --tags",
                    "git -C ~/lab-playground checkout --detach v<version>"):
        assert command in changeover, command
    assert "not from the release bundle" in changeover
    assert "docs/TERM_CHANGEOVER.md" in bundle and "git checkout of the same release tag" in bundle
    builder = (ROOT / "scripts" / "build_release_bundle.py").read_text()
    assert "term_changeover" not in builder and "headscale_policy" not in builder


def _flat(path):
    return " ".join((ROOT / path).read_text(encoding="utf-8").split())


# Catches a doc telling operators the production stack drops the KOTH_*
# settings; tests/test_compose_settings.py checks that every Compose file
# passes them.
def test_no_doc_claims_the_production_compose_omits_the_koth_settings():
    docs = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
    claims = [f"{doc.name}: {sentence[:120]}" for doc in docs
              for sentence in re.split(r"(?<=[.|])\s", _flat(doc.relative_to(ROOT)))
              if "KOTH_" in sentence and re.search(r"(?:does|do) not pass|doesn't pass|omits", sentence)]
    assert claims == []


# Catches a rollback from 2.0.0 to 1.1.0 described as a code rollback alone,
# or the rollback documents pointing at different procedures.
def test_every_rollback_document_points_to_the_one_two_to_one_procedure():
    source = "docs/INTERNAL_VLAN_ROLLOUT.md`, section 8, item 5"
    for path in ("docs/PRODUCTION_DEPLOYMENT.md", "docs/DEPLOY-FROM-RELEASE.md", "CHANGELOG.md"):
        text = _flat(path)
        assert source in text or source.replace("`,", "` section 8,") in text, path
        assert "JUMPBOX_VLAN_BANDS" in text, path
    runbook = _flat("docs/INTERNAL_VLAN_ROLLOUT.md")
    item5 = runbook[runbook.index("5. **Portal.**"):runbook.index("6. Run the access check.")]
    for needed in ("staff_managed", "admin_only", "Keep the migrated database and `data/`",
                   "JUMPBOX_VLAN_BANDS", "scripts/site.env"):
        assert needed in item5, needed
    deployment = _flat("docs/PRODUCTION_DEPLOYMENT.md")
    assert "A code rollback alone is therefore sufficient" not in deployment
    assert "untracked-survivors.jsonl*" in deployment
    assert "before multi-backend support (v1.0.0)" in deployment


STAGING = ROOT / "docs" / "STAGING.md"


# Catches the staging runbook losing a setting that keeps staging off production.
def test_staging_runbook_keeps_its_safety_settings_and_placeholders():
    text = STAGING.read_text()
    for required in ("ORPHAN_REAPER_ENABLED=false", "FIXED_NODE=<STAGING_NODE>",
                     "LAB_BRIDGE=<STAGING_BRIDGE>", "VMID_RANGE=<STAGING_VMID_RANGE>",
                     "bridge-ports none", "ifup <STAGING_BRIDGE>", "--accept-routes",
                     "SITE_ENV_FILE=", "pveum user token add", "network-isolated, not resource-isolated",
                     # ifupdown2's parse-only check and dry run, as measured on Proxmox VE 9.2:
                     # the check exits 1 on a stock node (bridge-fd 0), so it is diffed against
                     # a baseline, and `ifup -n` prints nothing without -v.
                     "ifup -a --syntax-check", "/root/syntax-check.before", "ifup -n -v <STAGING_BRIDGE>",
                     # VMIDs are checked against the whole cluster, never one node's `qm list`.
                     "pvesh get /cluster/resources --type vm",
                     # The acceptance test proves a lab VM has no route out but the tailnet,
                     # and the policy apply checks the jumpbox's peers after the reload.
                     "No egress except the tailnet", 'oifname != "tailscale0"',
                     "nc -w3 -z <STAGING_NODE_ADDR> 8006", "JUMPBOX_SSH=",
                     "verified: the jumpbox lists every roster device as a peer."):
        assert required in text, required
    # The bridge is brought up alone (the runbook may warn against `ifreload`, but never
    # run `ifreload -a`), and the staging portal never runs with root's API rights.
    # ifquery has no syntax check; that spelling fails on the node.
    for forbidden in ("ifreload -a", "root@pam", "ifquery -a --syntax-check"):
        assert forbidden not in text, forbidden
    assert not REAL_ID_PATTERNS.search(text)


# ---- migrations and changelog ----------------------------------------------

def _migration_loops(text):
    return re.findall(r"^[ ]*for migration in (.*?); do$", text, re.MULTILINE | re.DOTALL)


# Catches the production loop going back to `exec` in the running (old)
# container, where a new script is missing or imports modules the old release
# lacks, or carrying on past a failed migration (for instance a `set -e`
# subshell followed by `&&`, where bash ignores the `set -e`).
@pytest.mark.parametrize("failing, ran", [
    (None, 13),
    ("scripts/migrate_add_session_version.py", 2),
])
def test_production_migration_loop_runs_from_the_new_image_and_stops_on_failure(
        tmp_path, failing, ran):
    text = (ROOT / "docs" / "PRODUCTION_DEPLOYMENT.md").read_text()
    loops = _migration_loops(text)
    assert len(loops) == 1
    for name in ("migrate_add_vm_backend.py", "migrate_add_protected_vlans.py",
                 "migrate_koth_flag_submission_index.py", "migrate_add_staff_managed.py",
                 "migrate_add_vm_lab_network.py", "migrate_add_deploy_order.py",
                 "migrate_add_lab_jobs.py"):
        assert name in loops[0].split(), name
    assert "`migrate_add_vm_backend.py`" in text
    assert "CLOUD_BACKENDS.md" in text
    block = re.search(r"^```bash\n((?:(?!```).)*?for migration in.*?)^```$",
                      text, re.MULTILINE | re.DOTALL).group(1)
    assert "exec" not in block and "docker cp" not in block
    # Each call records its arguments; the one naming `failing` fails.
    shim = ('docker() { echo "$*" >> calls; '
            f'[ "${{@: -1}}" != "{failing}" ]; }}\n')
    # Bytes, so no newline translation reaches bash.
    result = subprocess.run(["bash"], input=(shim + block).encode(), cwd=tmp_path,
                            capture_output=True)
    calls = (tmp_path / "calls").read_text().splitlines()
    assert len(calls) == ran, calls
    assert all(call.startswith("compose run --rm -T vm-automation python scripts/")
               for call in calls), calls
    assert (b"migrations: ok" in result.stdout) == (failing is None)


def test_changelog_upgrade_notes_name_the_migration_and_new_settings():
    # The release that introduced the migration and the cloud settings.
    lines = _section((ROOT / "CHANGELOG.md").read_text(), "## [1.1.0] - 2026-11-14")
    notes = "\n".join(_section("\n".join(lines), "### Upgrade notes"))
    loops = _migration_loops(notes)
    assert len(loops) == 1 and "migrate_add_vm_backend.py" in loops[0].split()
    for name in ("ENABLED_BACKENDS", "LAB_SITE_ID", "docs/CLOUD_BACKENDS.md"):
        assert name in notes


# ---- rollback procedures, executed -----------------------------------------

def _fenced_after(text, marker, language):
    """The first ```language block after `marker`."""
    start = text.index(marker)
    match = re.compile(rf"^[ ]*```{language}\n(.*?)^[ ]*```$",
                       re.MULTILINE | re.DOTALL).search(text, start)
    assert match, f"no {language} block after {marker!r}"
    return match.group(1)


# Catches the Headscale rollback installing the 0600 backup's mode (the apply
# script makes backups 0600) over a live policy a non-root Headscale may need
# to read through its group or other bits.
def test_headscale_rollback_restores_contents_and_keeps_the_live_mode(tmp_path):
    block = _fenced_after(RUNBOOK.read_text(), "**Roll back** on the Headscale host",
                          "bash")
    # The file steps only: `cd` and the Headscale container calls need a host.
    steps = [line for line in block.splitlines()
             if line.strip() and not line.startswith(("cd ", "docker "))]
    assert steps, block
    live, backup = tmp_path / "acl.json", tmp_path / "acl.json.20261104T000000Z"
    live.write_text('{"acls": ["live"]}\n')
    live.chmod(0o644)
    backup.write_text('{"acls": ["backup"]}\n')
    backup.chmod(0o600)
    script = "\n".join(steps).replace("<host-policy-file>.<stamp>", backup.name) \
        .replace("<host-policy-file>", live.name)
    subprocess.run(["bash", "-euc", script], cwd=tmp_path, check=True)
    assert live.read_text() == '{"acls": ["backup"]}\n'
    assert live.stat().st_mode & 0o777 == 0o644
    assert backup.read_text() == '{"acls": ["backup"]}\n'
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([live.name, backup.name])


def _survivor_check():
    text = (ROOT / "docs" / "PRODUCTION_DEPLOYMENT.md").read_text()
    block = _fenced_after(text, "**No cloud survivor lines.**", "bash")
    match = re.search(r"<<'PY'\n(.*?)^[ ]*PY$", block, re.MULTILINE | re.DOTALL)
    assert match, block
    return textwrap.dedent(match.group(1))


# Catches a pre-cloud rollback declared safe while a cloud survivor exists
# only in the survivor files (no vm_records row), or the check passing a
# line it cannot read.
@pytest.mark.parametrize("pending, importing, safe", [
    (None, None, True),
    ('{"vmid": 101, "node": "pve1", "vm_type": "qemu"}\n\n', None, True),
    ('{"vmid": 101, "backend": "proxmox"}\n', '{"vmid": 102, "backend": "aws"}\n', False),
    ('{"vmid": 103, "backend": "gcp"}\n', None, False),
    (None, 'not json\n', False),
    (None, '[1]\n', False),
])
def test_rollback_survivor_check_blocks_any_cloud_line(tmp_path, pending, importing, safe):
    path = tmp_path / "survivors.jsonl"
    if pending is not None:
        path.write_text(pending)
    if importing is not None:
        (tmp_path / "survivors.jsonl.importing").write_text(importing)
    env = dict(os.environ, UNTRACKED_SURVIVORS_FILE=str(path),
               PROXMOX_HOST="fake-host", PROXMOX_PASSWORD="fake-password")
    result = subprocess.run([sys.executable, '-X', 'utf8', "-"], input=_survivor_check(), encoding='utf-8',
                            capture_output=True, cwd=ROOT, env=env)
    assert result.returncode == (0 if safe else 1), result.stderr
    assert ("OK: no cloud survivor lines" in result.stdout) is safe


# ---- docker-compose.prod.yml -----------------------------------------------

def _compose_environment():
    compose = yaml.safe_load((ROOT / "docker-compose.prod.yml").read_text())
    entries = compose["services"]["vm-automation"]["environment"]
    return dict(entry.split("=", 1) for entry in entries)


# Catches a cloud setting that an operator writes to .env but that never
# reaches the container (the prod stack has no env_file), or a credential
# committed to the tracked compose file.
def test_prod_compose_passes_every_cloud_setting_and_no_credential():
    environment = _compose_environment()
    for name in CLOUD_ENV:
        assert environment.get(name) == f"${{{name}:-}}", name
    assert not CREDENTIAL_ENV & set(environment)


_SNAPSHOT = r"""
import json, sys
import dotenv
dotenv.load_dotenv = lambda *args, **kwargs: False  # only this process's env
import importlib
# Not `import app.config as config`: the package re-exports a mapping under that name.
config = importlib.import_module('app.config')
names = sys.argv[1].split(',')
try:
    config.validate_config()
    verdict = 'ok'
except ValueError as error:
    verdict = str(error)
print(json.dumps({'values': {n: getattr(config, n) for n in names},
                  'verdict': verdict}))
"""


def _snapshot(overrides, blank):
    """app.config's cloud values and validate_config() verdict in a fresh
    process: every CLOUD_ENV name not in `overrides` is '' when `blank`,
    absent otherwise."""
    env = {key: value for key, value in os.environ.items() if key not in CLOUD_ENV}
    env.update(FLASK_ENV="development", PROXMOX_HOST="fake-host",
               PROXMOX_PASSWORD="fake-password")
    if blank:
        env.update({name: "" for name in CLOUD_ENV})
    env.update(overrides)
    result = subprocess.run(
        [sys.executable, '-X', 'utf8', "-c", _SNAPSHOT, ",".join(sorted(CLOUD_ENV))],
        cwd=ROOT, env=env, capture_output=True, encoding='utf-8', timeout=120)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


# Compose passes `${NAME:-}`, i.e. '' for anything the operator left out of
# .env. Catches a parser for which '' means something other than unset (an
# empty backend name, a zero cap, an empty CIDR or band string).
@pytest.mark.parametrize("overrides", [
    {},
    {"ENABLED_BACKENDS": "proxmox,aws,gcp", **CLOUD_REQUIRED_VALUES},
    {"ENABLED_BACKENDS": "aws,gcp"},
], ids=["proxmox-only", "clouds-configured", "clouds-missing-required"])
def test_empty_compose_passthrough_behaves_exactly_like_unset(overrides):
    unset = _snapshot(overrides, blank=False)
    blank = _snapshot(overrides, blank=True)
    assert blank == unset
    if overrides.get("LAB_SITE_ID"):
        assert unset["verdict"] == "ok"
    elif overrides:
        assert "LAB_SITE_ID is required" in unset["verdict"]


# Catches the example's defaulted values drifting from the code's defaults.
def test_env_example_defaults_match_the_code_defaults():
    env = preflight_env.parse_env((ROOT / ".env.example").read_text(encoding="utf-8"))
    defaults = _snapshot({}, blank=False)["values"]
    for name in CLOUD_ENV - set(CLOUD_REQUIRED_VALUES) - {"ENABLED_BACKENDS"}:
        assert env[name] == str(defaults[name]), name
