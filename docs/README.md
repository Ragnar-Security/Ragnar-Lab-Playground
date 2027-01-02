# Documentation Index

These documents describe `main`. The latest tagged release can be behind it:
`../CHANGELOG.md` lists what `main` adds under `## [Unreleased]` and, per
release, what that release contains and how to upgrade to it. A release's deploy
bundle carries only `DEPLOY-FROM-RELEASE.md`, `CHANGELOG.md` and the example files of its own tag; read the other docs at that tag (`git show vX.Y.Z:docs/<file>`).

## Getting started

- **[../README.md](../README.md)**: project overview, features, configuration tables, API reference
- **[PRODUCTION_QUICK_START.md](PRODUCTION_QUICK_START.md)**: production commands and a quick reference
- **[DEVELOPMENT.md](DEVELOPMENT.md)**: development setup, running, debugging
- **[../CONTRIBUTING.md](../CONTRIBUTING.md)**: repository rules, conventions, test commands and the change workflow

## Deployment

- **[PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md)**: the complete production guide: setup, migrations, upgrade, rollback, backup, troubleshooting
- **[DEPLOY-FROM-RELEASE.md](DEPLOY-FROM-RELEASE.md)**: run a published release image from its deploy bundle (shipped in every release)
- **[RELEASING.md](RELEASING.md)**: maintainer checklist for cutting a `vX.Y.Z` release; how the latest tag relates to `main`
- **[DEPLOYMENT.md](DEPLOYMENT.md)**: general deployment and verification, development stack
- **[DOCKER.md](DOCKER.md)**: container architecture, volumes, networking
- **[STAGING.md](STAGING.md)**: the permanent staging stack (isolated bridge, jumpbox, Headscale, portal) and the acceptance test that gates changes to the lab network
- **[MULTI_MACHINE_LABS.md](MULTI_MACHINE_LABS.md)**: Proxmox QEMU lab addresses, DNS, ordered starts, activation and rollback
- **[LOCAL_TEST_INSTANCE.md](LOCAL_TEST_INSTANCE.md)**: a throwaway local portal against a real Proxmox cluster

## Operating a term

- **[TERM_CHANGEOVER.md](TERM_CHANGEOVER.md)**: replace the roster across Headscale, the roster file and the database; key rotation; rollback
- **[JUMPBOX.md](JUMPBOX.md)**: the router for every Proxmox lab VLAN: address plan (`VLAN_BANDS`), DHCP, Tailscale subnet router, lab egress table, staff-only SSH, VLAN isolation, peer watchdog
- **[INTERNAL_VLAN_ROLLOUT.md](INTERNAL_VLAN_ROLLOUT.md)**: the runbook that upgrades a running site to per-student internal VLANs and to group and KOTH internal-network isolation (section 9), with checks and rollback
- **[CLOUD_BACKENDS.md](CLOUD_BACKENDS.md)**: Amazon EC2 and Google Compute Engine beside Proxmox (the only backends are `proxmox`, `aws` and `gcp`): safety model, address plan, one-time setup, `VPN_MODE` (headscale, another VPN, none), `deploy_order` across backends with thresholds, the per-student Headscale policy, teardown
- **[KING_OF_THE_HILL.md](KING_OF_THE_HILL.md)**: the competitive arena: admin and player guides, claim modes (`beacon`, `file`, `both`), scoring, protected internal networks, API
- **[LOAD_BALANCING.md](LOAD_BALANCING.md)**: Proxmox node selection and memory admission (cloud backends use a machine cap instead)
- **[../TESTING_ALERTS.md](../TESTING_ALERTS.md)**: test the alert channels from the Settings page

## For students

- **[STUDENT_GUIDE.md](STUDENT_GUIDE.md)**: connecting, launching and destroying labs

## Architecture and authentication

- **[AUTHENTICATION.md](AUTHENTICATION.md)**: registration, sessions, admin accounts
- **[DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md)**: module map, code flow, the backend contract
- **[FRONTEND.md](FRONTEND.md)**: styles, components and how to add a page
- **[NFS_LOCK_FIX.md](NFS_LOCK_FIX.md)**: why every Proxmox node keeps its own copy of each template
- **[../VLAN_MIGRATION_GUIDE.md](../VLAN_MIGRATION_GUIDE.md)**: the per-student VLAN pair and the NICs each machine gets

## Quick reference by use case

- **Deploy in production**: PRODUCTION_QUICK_START, then PRODUCTION_DEPLOYMENT, then CLOUD_BACKENDS if labs go on AWS or Google Cloud
- **Run a release**: DEPLOY-FROM-RELEASE, then the `### Upgrade notes` of each release in `../CHANGELOG.md`
- **Upgrade to per-student internal VLANs**: INTERNAL_VLAN_ROLLOUT, after a recorded pass of STAGING section 7
- **Start a new term**: TERM_CHANGEOVER
- **Build the Proxmox lab network**: JUMPBOX, then the Headscale policy section of CLOUD_BACKENDS
- **Develop or contribute**: CONTRIBUTING, DEVELOPMENT, DEVELOPER_GUIDE
- **Something is wrong**: the Troubleshooting sections of PRODUCTION_QUICK_START and PRODUCTION_DEPLOYMENT

## VM images

The tool that builds lab VM images (Proxmox, AWS, GCP and Azure) is its own
repository, [`Ragnar-Security/lab-image-builder`](https://github.com/Ragnar-Security/lab-image-builder).
This repository only keeps `../scripts/sync_template.sh`, which that builder's Proxmox backend
also calls. The portal itself places labs on Proxmox, AWS and GCP only.
