# The lab catalog, version 2

`templates.yaml` (the catalog) tells the portal which labs exist and how each
machine is built. Version 1, the format `templates.example.yaml` shows,
spells out every machine in full. Version 2 is a shorter way to write the
same file:

- **profiles**: machine settings written once and reused with `extends:`;
- **an images registry**: the template VMIDs (or cloud image IDs) a build
  produced, written once and referred to by name;
- **nodes**: each Proxmox node's storage, written once;
- **defaults**: group settings every lab starts from;
- **`include:`**: the catalog split over several files, one per lab if you like.

The portal expands a version 2 catalog in memory into exactly the version 1
structure, so everything after loading (the launch page, `/create`, node
selection, cloning) is unchanged. A file without `catalog_version: 2` is read
as version 1, exactly as before. Nothing here contacts Proxmox or a cloud
while loading.

`python -m app.catalog` checks a catalog and shows what it expands to; see
[Everyday tasks](#everyday-tasks). A complete example lives in
`examples/catalog-v2/`, with `expected-v1.yaml`, the version 1 file it expands
to, written by hand.

## Before and after

A version 1 lab (from `templates.example.yaml`):

```yaml
deployment_groups:
  - display_name: "Windows Lab"
    description: >
      Generic Windows workstation available through Remote Desktop.
    enabled: true
    group_mode: false
    uptime_minutes: 240
    extend_time_minutes: 120
    load_balancing:
      enabled: true
      cpu_threshold: 80.0
      memory_threshold: 85.0
    templates:
      - name: "windows-workstation"
        type: "qemu"
        memory: 6144
        cores: 4
        entry_point: true
        full_clone: true
        internal_nic: false
        connect:
          protocol: "rdp"
          port: 3389
          username: "student"
        storage_locations:
          node1: "local-zfs"
          node2: "local-zfs"
        template_locations:
          node1: 7101
          node2: 7201
```

The same lab in version 2. The root file holds what every lab shares:

```yaml
# templates.yaml
catalog_version: 2

nodes:
  node1:
    storage: local-zfs
  node2:
    storage: local-zfs

defaults:
  uptime_minutes: 240
  extend_time_minutes: 120
  load_balancing:
    enabled: true
    cpu_threshold: 80.0
    memory_threshold: 85.0

include:
  - profiles.yaml
  - images.d/*.yaml
  - catalog.d/*.yaml
```

```yaml
# profiles.yaml
profiles:
  windows-rdp:
    type: qemu
    cores: 4
    memory: 6144
    full_clone: true
    connect:
      protocol: rdp
      port: 3389
      username: student
```

```yaml
# images.d/windows-workstation.yaml
images:
  windows-workstation:
    proxmox:
      node1:
        vmid: 7101
        name: windows-workstation-abc1234-202702081200
      node2:
        vmid: 7201
        name: windows-workstation-abc1234-202702081200
```

```yaml
# catalog.d/windows-lab.yaml
deployment_groups:
  - display_name: "Windows Lab"
    description: >
      Generic Windows workstation available through Remote Desktop.
    enabled: true
    group_mode: false
    templates:
      - name: windows-workstation
        extends: windows-rdp
        image: windows-workstation
        entry_point: true
        internal_nic: false
```

The second lab that uses the same image or profile is a few lines long, and a
rebuilt image is one file to replace. The only difference in what the portal
sees is `template_names`, which the image entry adds (see
[The images registry](#the-images-registry)).

## The files

The root file is the one `TEMPLATES_FILE` names (with the Compose overlay
below, `/app/catalog/templates.yaml`). It holds `catalog_version: 2` and
may hold:

| Key | Meaning |
|---|---|
| `nodes` | Proxmox node name to `{storage: <pool>}`. |
| `defaults` | Group settings every lab starts from. Only `uptime_minutes`, `extend_time_minutes`, `load_balancing` and `backend`; anything else is an error. `enabled`, `group_mode`, `koth_mode` and `admin_only` decide who sees or owns a lab, so each lab states them itself. |
| `include` | A list of relative glob patterns naming the other files (below). |
| `profiles` | Named machine settings. |
| `group_profiles` | Named group settings. Kept apart from machine profiles: a machine cannot extend a group profile. |
| `images` | The images registry. |
| `deployment_groups` | Labs, as in version 1, plus `extends` on a group and `extends`/`image` on a machine. |

An included file (a fragment) holds only `deployment_groups`, `images`,
`profiles` and `group_profiles`. A name (a profile, an image, a lab's
display name) is defined once across all files; a second definition is an
error that names both files.

### `include:` and the catalog directory

- Patterns are relative to the root file's directory, for example
  `catalog.d/*.yaml` or `labs/**/*.yaml`. Absolute paths, drive letters,
  `..` and anything else that could leave the directory are refused, and
  every match, followed through symlinks, must still be a regular file inside
  the directory.
- Files are read in pattern order, and within one pattern in sorted path
  order. The order of `deployment_groups` on the launch page follows it. A
  file matched by two patterns is read once.
- A pattern that matches nothing is an error, which catches a typo in it.
- A fragment cannot include further files.
- The directory is trusted operator configuration: keep it owned by the
  operator and not writable by anyone else. The Compose overlay mounts it
  read-only. To change a live catalog, edit a copy, check the copy, then swap
  the whole directory by rename (see [Changing a live catalog](#changing-a-live-catalog)).

## Merging: `extends`, defaults and `null`

A machine's settings are built in layers, and so are a group's:

1. **A group** starts from the root `defaults`, then each group profile it
   `extends`, then its own keys.
2. **A machine** starts from each profile it `extends`, then its own keys.
3. `extends` takes one name or a list. Profiles apply **left to right**, and a
   profile's own `extends` applies before the profile itself, so
   `extends: [a, b]` with `b: {extends: c}` applies `a`, `c`, `b`, then the
   machine's own keys. A cycle or an unknown name is an error that prints the
   chain.

Within those layers:

- **Mappings merge key by key**, at every depth. A lab that sets only
  `load_balancing: {memory_threshold: 75.0}` keeps the `enabled` and
  `cpu_threshold` it inherited.
- **Lists and plain values are replaced whole** by a later layer.
- **`null` deletes a key.** The key is removed from the result, whatever any
  earlier layer set, and it stays deleted: the image and node fill below
  never put it back. The portal then uses its own default, exactly as if the
  key had never been written. For example:

  ```yaml
  deployment_groups:
    - display_name: "Linux Pair Lab"
      enabled: true
      # The root defaults set 120; this lab gets the portal's own 1440.
      extend_time_minutes: null
  ```

  The portal defaults for the keys most often deleted are
  `uptime_minutes` 4320 and `extend_time_minutes` 1440 on a group, and
  `type` lxc, `memory` 2048, `cores` 2, `storage` 20, `full_clone` true and
  `internal_nic` true on a machine. `explain` shows them. Deleting a key the
  portal needs (a Proxmox machine's `template_locations`, say) makes the
  catalog fail validation, which `validate` reports.

`extends` and `image` themselves never reach the expanded catalog.

### Values that YAML reads surprisingly

Version 2 files are read with three rules that version 1 files are not, so a
value never changes meaning silently:

- Only `true` and `false` (in any case) are booleans. `yes`, `no`, `on`,
  `off`, `y` and `n` are text.
- An unquoted number with a leading zero, such as `0755` or `08`, is
  refused: YAML reads the first as octal (493) and the second as text.
- An unquoted number with a colon, such as `1:30`, `0:30` or `08:00`, is
  refused: YAML reads some of these as base 60 (`1:30` is 90) and others as
  text. Quote times, MAC addresses and port mappings.

A refused value names its file and line; quote it if it is text. A key
written twice in one mapping is an error too, where version 1 silently keeps
the last one. The flags the portal reads, `enabled`, `group_mode`,
`koth_mode` and `admin_only` on a lab and `entry_point`, `internal_nic` and
`full_clone` on a machine, must be `true` or `false`: `enabled: off` is
text in version 2, and a catalog that sets a flag to text is refused rather
than read as switched on.

These rules apply to a root file only when it declares the version directly:
a plain `catalog_version: 2`, written once in the root mapping. A file that
comes to version 2 any other way (through a `<<` merge key, a repeated key,
a quoted key or a value such as `0x2`) is refused rather than read with the
version 1 rules and expanded. Included files are always read with these
rules.

## The images registry

```yaml
images:
  linux-web:
    proxmox:
      node1:
        vmid: 7105
        name: linux-web-def5678-202702081200
      node2:
        vmid: 7205
        name: linux-web-def5678-202702081200
  linux-db:
    proxmox:
      node1: 7106            # a bare VMID per node works too
  cloud-desktop:
    aws:
      image_id: ami-0123456789abcdef0
    gcp:
      image: projects/<project>/global/images/<image>
```

An entry holds IDs, never names to look up, so loading the catalog never
waits on a provider. A machine with `image: <name>` is filled from its entry,
for the backends it can run on (its group's `backend`, Proxmox when unset):

- **Proxmox.** `template_locations` gets the entry's VMIDs, `template_names`
  the names given, and `storage_locations` each of those nodes' `storage`
  from `nodes:`. `template_locations` and `storage_locations` are filled
  only when the machine (or a profile) does not already set them, and always
  as a whole map, never node by node. `template_names` gets the entry's name
  for each node whose VMID is the entry's, beside any names the machine sets
  (see the name check below). If the machine has a nested `proxmox:` block,
  the fill goes into that block.
- **AWS and Google Cloud.** `aws.image_id` or `gcp.image` is filled into the
  machine's block, and the block is created if absent, so a profile's
  `instance_type` or `machine_type` stays.
- An `azure` entry is accepted and checked, and used once that backend
  exists.

**The name check.** When an entry gives a template's `name`, the expanded
machine carries `template_names`. Immediately before every clone attempt
(including the retry after a VMID collision) the portal reads the source VM
again and refuses unless it is still a template with exactly that name:
"source template changed; rebuild the image entry". Without a `name` there
is no check, as in version 1. (A version 1 file may set `template_names`
itself for the same check.)

- A machine (or profile) may set `template_names` for some nodes; it
  replaces the registry's name on those nodes, and the registry's names stay
  on the others.
- `template_names: null`, or `null` for one node, while the image gives a
  name there is an error: the check is never turned off silently. Use an
  image entry without names for that.
- The read and the clone are two separate requests to Proxmox, so the check
  narrows the window for a mistake but cannot close it. **Never reuse a VMID
  that an image entry names** for another VM: retire it, or update the entry
  first.

### From a build to the catalog: pending, then promote

An image builder writes the new entry to a **pending** file outside the live
catalog. For example, lab-image-builder run with `--catalog-dir DIR` writes
`DIR/<image-prefix>.json`, which holds only an `images:` mapping (JSON is
valid YAML). Nothing reads it until you promote it:

```bash
python -m app.catalog promote site/catalog.next /path/to/pending/windows-workstation.json
```

`promote` checks the entry, then checks the whole catalog as it would be with
the entry in place, and only then writes it to
`images.d/windows-workstation.yaml` through a temporary file renamed over
the target, so the directory never holds half a file. It refuses an entry
that is malformed, defines an image another file already defines, or would
make the catalog invalid; nothing is written then.

## Availability windows: `available:`

A lab may say when students can launch it. This works in version 1 files
too.

```yaml
deployment_groups:
  - display_name: "Timed Lab"
    enabled: true
    available:
      from: "2027-02-01T08:00:00-05:00"
      until: "2027-02-15T23:59:00-05:00"
    templates:
      - name: workstation
        extends: windows-rdp
        image: windows-workstation
```

- Students may launch it from `from` up to, not including, `until`. Either
  bound may be left out.
- Every time needs a UTC offset (`Z` or `+HH:MM`). A time without one is an
  error, never a guess.
- Outside the window the launch page shows the lab as "Opens <date>" (in the
  browser's time zone) or "Closed", with the option disabled, and `/create`
  refuses students: "This lab opens <time>" or "This lab closed".
- Admins are exempt and can deploy at any time. Deployments that already
  exist are not affected: they run, extend and are destroyed as before.
- A malformed window is a catalog error, and that lab is refused to everyone,
  admins included, until it is fixed. That covers King of the Hill too: a
  game is not created, deployed or redeployed from such a lab. A valid
  window never stops a game, since only admins run games.

`/create` checks a request in this order, and refuses before reserving
anything or contacting a provider:

1. the user is signed in;
2. the lab exists;
3. `enabled`: a student is refused a lab that is not `enabled: true`, even
   when naming it directly ("This lab is not available."); admins may deploy
   it;
4. `admin_only`;
5. the lab's catalog entry is valid, for everyone;
6. the window, for students;
7. one deployment per student;
8. the deploy lock;
9. the pre-flight check, then cloning.

## Running a version 2 catalog: the Compose overlay

`docker-compose.catalog.yml` mounts a catalog directory, read-only, at
`/app/catalog` and points `TEMPLATES_FILE` at `/app/catalog/templates.yaml`.
The directory defaults to `./site/catalog`; set `CATALOG_DIR` in `.env` to
use another. `site/` is ignored by git and kept out of images.

```bash
# .env
COMPOSE_FILE=docker-compose.prod.yml:docker-compose.release.yml:docker-compose.catalog.yml
CATALOG_DIR=./site/catalog
```

Leave out `docker-compose.release.yml` when building from a checkout. The
existing `./templates.yaml` stays mounted but unused while the overlay is in
effect; it is what the portal serves again after a rollback.

### Switching an existing site to version 2

1. Write the version 2 catalog in a new directory, for example
   `site/catalog.next/`.
2. Check that it expands to what the portal serves now:
   `python -m app.catalog render site/catalog.next --out /tmp/rendered.yaml`
   and compare `/tmp/rendered.yaml` with `templates.yaml`.
3. `mv site/catalog.next site/catalog`, add the overlay to `COMPOSE_FILE`,
   and `docker compose up -d`.

The portal container runs as UID 1000, which must be able to read every
directory and file of the catalog. Files the commands below create are mode
0644; a file they replace keeps its mode and owner.

### Changing a live catalog

```bash
cp -a site/catalog site/catalog.next
# edit site/catalog.next, or: python -m app.catalog new-lab site/catalog.next "Web Lab" --image linux-web
python -m app.catalog validate site/catalog.next
mv site/catalog site/catalog.prev && mv site/catalog.next site/catalog
docker compose up -d --force-recreate vm-automation
```

A running container's bind mount stays on the directory it started with,
which after the swap is `site/catalog.prev`, so recreate the container to
serve the new one. Keep `site/catalog.prev` until the new catalog has served
a deploy; swapping it back the same way undoes the change.

### Rollback snapshot and rolling back

An older portal reads only version 1 files, ignores `available:`, and lets a
student deploy a disabled lab by naming it. Rolling back therefore serves a
version 1 snapshot that an older portal can serve safely:

```bash
python -m app.catalog rollback-snapshot site/catalog --out templates.v1-rollback.yaml
```

The snapshot is the rendered catalog with every disabled lab and every lab
whose window is not open at that moment **left out** (the command lists
them), and with the windows of the remaining labs removed. An older portal
cannot enforce a closing time, so a lab kept in the snapshot stays
launchable until you take another snapshot or upgrade again, even after its
`until` has passed. Take the snapshot at the moment of the rollback, with
the portal stopped, so no window opens or closes between the snapshot and
the switch.

To roll back:

1. Stop the portal: `docker compose stop vm-automation`.
2. Take the snapshot (above) into `./templates.v1-rollback.yaml`.
3. Keep the database and `data/` as they are. Restore a database backup only
   when a migration itself failed and nothing has been written since.
4. `cp templates.v1-rollback.yaml templates.yaml`.
5. Remove `docker-compose.catalog.yml` from `COMPOSE_FILE` (and set
   `LAB_PLAYGROUND_VERSION` to the older release when rolling back the image
   too), then `docker compose up -d`.

Rehearse this once before you need it, so you know the snapshot command
works on your catalog.

Deployments of a lab the snapshot left out keep running until they expire,
and their students can still extend and destroy them. An extension then adds
the portal default of 1440 minutes, because the older portal no longer finds
the lab's own `extend_time_minutes`. No new deployment of such a lab can be
made until you upgrade again.

### Back up and restore the catalog

The catalog is one unit: the root `templates.yaml`, every file its `include:`
patterns read (such as `catalog.d/`), and the images registry `images.d/`.
They only make sense together: a lab names an image and a profile that live
in other files, so a restored fragment beside newer files can leave a name
undefined or defined twice. Archive and restore the whole directory, never a
part of it.

Take an archive before every change to the catalog, and before every
`python -m app.catalog promote`, which writes a new file into `images.d/`.
Write it outside the catalog directory, so a swap or a mistaken `rm -r` of
the directory cannot take its archive along, and keep file modes:

```bash
mkdir -p site/backups
tar -cpzf site/backups/catalog-$(date -u +%Y%m%dT%H%M%SZ).tar.gz -C site catalog
```

List the archive with `tar -tzf` to check that it reads back. Pending
image files (the input to `promote`) live outside the catalog and are not
part of the archive.

To restore, extract the archive into a new sibling directory, check that
directory, then swap it in by rename and reload the portal, exactly as in
[Changing a live catalog](#changing-a-live-catalog):

```bash
mkdir site/catalog.restore
tar -xpzf site/backups/catalog-20260101T120000Z.tar.gz -C site/catalog.restore --strip-components=1
python -m app.catalog validate site/catalog.restore
mv site/catalog site/catalog.prev && mv site/catalog.restore site/catalog
docker compose up -d --force-recreate vm-automation
```

Run `tar -xpzf` as the user that owns the catalog (or as root, which also
restores owners), so the portal's UID 1000 can still read every file. If
`site/catalog.prev` is left from an earlier swap, move it away first: `mv`
onto an existing directory moves the catalog inside it. Never restore a
single fragment out of an archive, and never copy one file over the live
directory: extract the whole archive, validate it, and swap the directory.

This is not the [rollback snapshot](#rollback-snapshot-and-rolling-back).
`rollback-snapshot` renders a version 1 `templates.yaml` for taking the portal
back to a release that cannot read Catalog v2 at all, and it drops disabled and
closed labs on the way, so it cannot rebuild the v2 files. The archive holds
the version 2 tree itself and restores it, files, modes and all, for a portal
that stays on Catalog v2.

## Everyday tasks

Every command takes the catalog directory (or its root file), works on files
only, and never opens a database or contacts a provider. They exit 0 on
success, 1 when the catalog or the request is refused, and 2 on a usage
error. Inside the portal's container they run as
`docker compose run --rm --no-deps vm-automation python -m app.catalog ...`
with the catalog under `/app/catalog`; mount a copy writable at another path
for `promote` and `new-lab`.

`promote` and `new-lab` write only inside the catalog directory: the file
they derive (`images.d/<name>.yaml`, `catalog.d/<name>.yaml`) must resolve
inside it after following symlinks, must not itself be a symlink, and must
be read by one of the root's `include:` patterns (checked with the loader's
own matching). Before writing, they validate the catalog exactly as the
portal will read it afterwards. The pending file you name for `promote`, and
the `--out` file of `render` and `rollback-snapshot`, are your explicit
choice and may be anywhere.

**Add a lab.**

```bash
python -m app.catalog new-lab site/catalog.next "Web Lab" --image linux-web --profile linux-ssh
python -m app.catalog new-lab site/catalog.next "Team Lab" --image linux-web --profile group-entry --group-mode
```

`new-lab` writes `catalog.d/web-lab.yaml` in block style with the required
keys filled in and the common optional ones (`group_mode`, `uptime_minutes`,
`extend_time_minutes`, `available`, `internal_nic`, `memory`, `cores`) as
comments to uncomment. It refuses to overwrite an existing file, and it
checks the catalog with the new lab first, so it never writes a lab that
does not validate. Without `--profile`, a lab whose image has Proxmox VMIDs
gets `type: qemu`, since a machine without a type is created as an LXC
container instead of cloned. `examples/catalog-v2/profiles.yaml` has starter
profiles to copy: `linux-ssh`, `linux-lxc`, `windows-rdp` and `group-entry`
(the entry machine of a `group_mode` lab).

**See what a lab really gets.**

```console
$ python -m app.catalog explain examples/catalog-v2 "Linux Pair Lab"
Linux Pair Lab  (catalog.d/linux-pair.yaml)
  uptime_minutes: 240  <- defaults (templates.yaml)
  load_balancing.enabled: true  <- defaults (templates.yaml)
  load_balancing.cpu_threshold: 80.0  <- defaults (templates.yaml)
  load_balancing.memory_threshold: 75.0  <- the lab (catalog.d/linux-pair.yaml)
  display_name: "Linux Pair Lab"  <- the lab (catalog.d/linux-pair.yaml)
  ...
  extend_time_minutes: 1440  <- portal default (deleted with null by the lab (catalog.d/linux-pair.yaml))
  machine web (profile linux-ssh -> machine web):
    type: "qemu"  <- profile linux-ssh (profiles.yaml)
    cores: 2  <- profile linux-ssh (profiles.yaml)
    ...
    template_locations.node1: 7105  <- image linux-web (images.d/linux.yaml)
    template_names.node1: "linux-web-def5678-202702081200"  <- image linux-web (images.d/linux.yaml)
    storage_locations.node1: "local-zfs"  <- nodes.node1.storage (templates.yaml)
    ...
  machine db (profile linux-ssh -> machine db):
    memory: 4096  <- machine db (catalog.d/linux-pair.yaml)
    ...
    connect: (not set)  <- deleted with null by machine db (catalog.d/linux-pair.yaml)
```

(`...` marks lines left out here.)

Each value names where it came from: the lab itself, a profile (the header
lists them in the order they apply), `defaults`, an image and its file,
`nodes`, or the portal default when a key was deleted with `null`.

**Switch a lab to a rebuilt image.** Promote the build's pending entry
(above): every lab that names the image picks up the new VMIDs and names.

**Preview the whole catalog.**

```bash
python -m app.catalog render site/catalog.next                # the version 1 file, on stdout
python -m app.catalog render site/catalog.next --out rendered.yaml
python -m app.catalog validate site/catalog.next
```

`render` exits 1, and writes nothing, unless the result passes the same
checks the portal applies, so a rendered file is always deployable. The
commands check one thing more than the portal does: a Proxmox machine with
no `type` (or `type: lxc`) and no `ostemplate` is refused, because the
portal would try to create it as a container and fail at deploy time.
`--backends proxmox,aws` overrides `ENABLED_BACKENDS` for any command.

Errors name the file and line, and for an unknown profile, image or key the
closest known name:

```console
$ python -m app.catalog new-lab site/catalog.next "Web Lab" --image linux-web --profile linux-sh
error: catalog.d/web-lab.yaml: machine 'linux-web': unknown profile 'linux-sh' (did you mean 'linux-ssh'?): linux-sh (catalog.d/web-lab.yaml, line 17)
```

## The schema, in editors and CI

`app/catalog/catalog-v2.schema.json` (JSON Schema, draft 2020-12) describes
a root file and a fragment; `python -m app.catalog schema` prints it, and
each release bundle carries it. With the YAML language server (VS Code's
YAML extension, and editors built on it), add a first line to each file:

```yaml
# yaml-language-server: $schema=../app/catalog/catalog-v2.schema.json
```

with the path from that file to the schema, or map the schema to
`site/catalog/**/*.yaml` in the editor's settings. The editor then completes
keys and flags a misspelled one. Machine keys it does not know pass through,
as the portal passes them through.

The schema checks each file on its own. References between files, merges
and the expanded result are checked only by `python -m app.catalog validate`,
which is what a CI job for a catalog repository should run.
