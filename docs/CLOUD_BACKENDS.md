# Cloud backends: AWS and Google Cloud

The portal can place labs on Proxmox, on Amazon EC2, and on Google Compute
Engine. `ENABLED_BACKENDS` (default `proxmox`) selects which; a deployment
group's `backend:` selects where each lab goes, or a
[`deploy_order`](#deploy-order) picks the first backend with room. This runbook is for the
operator who adds a cloud: what the portal creates and deletes, the base
infrastructure you create once by hand, the settings, the Headscale policy and
jumpbox isolation that go with it, and how to take it all down again.

Every value in this file is a placeholder: `<aws-region>`, `<aws-vpc-id>`,
`<gcp-project>`, `<site-id>` and so on. Real account, project, VPC, image and
router identifiers belong only in your untracked `.env` and `templates.yaml`
(repository rule 13 in `CONTRIBUTING.md`).

The cloud base infrastructure (VPC, router subnet, router instance, route,
firewall rules, IAM) is created by the operator from this document, not by
Terraform. Everything per deployment (instances, slot subnets, security groups
and firewall rules) is created and deleted by the portal and scales to zero.

## Safety model and ownership

**`LAB_SITE_ID` is the ownership boundary.** Every cloud resource the portal
creates carries it, and every inventory, reuse and delete is filtered by it:

| Resource | AWS identity | GCP identity |
|---|---|---|
| Lab instance | tags `lab-playground-site`, `-vmid`, `-deployment`, `-expires`, `-slot`, `-kind=instance`; `Name` is the portal VM name | name `lp-<site-id>-<vmid>` plus the same labels; the portal VM name is in `description` |
| Disks | every EBS volume of the launch (the root and any data disk the AMI maps) tagged like its instance (no expiry), `kind=instance-volume`, `DeleteOnTermination`; an AMI mapping that cannot be made disposable is refused | one boot disk with `autoDelete: true` (a Compute image is a single disk) |
| Slot network | subnet tagged `site`, `slot`, `kind=slot-network`, `lab-playground-created`; `Name` `lp-<site-id>-s-<slot>` | subnetwork named exactly `lp-<site-id>-s-<slot>` in `GCP_NETWORK` |
| Deployment network | security group `lp-<site-id>-d-<key>` tagged `site`, `deployment`, `kind=deployment-network`, `created` | firewall rule named exactly `lp-<site-id>-d-<key>` whose source and target tags are that name |
| Router (operator-made) | tags `lab-playground-site=<site-id>`, `lab-playground-kind=router` | labels `lab-playground-site=<site-id>`, `lab-playground-kind=router` |

`<key>` is the first 16 characters of the deployment id. GCP networks carry no
labels, so their names are their identity; anything that only shares the
`lp-<site-id>-` prefix is never listed or deleted.

Rules the code keeps, and you must keep too:

- **Identity is re-read before every action.** A destroy, an expiry update
  and every sweeper delete first read the resource again and act only if
  every identity tag or label still matches and the instance still sits in
  the lab VPC/network and, when its slot is known, that slot's subnet. A
  changed identity or placement is refused (`DestroyRefused`) and nothing is
  mutated. Multi-step changes re-read before each step: every AWS
  security-group rule change, and a router start or stop after waiting out a
  transition.
- **Absence needs positive evidence.** Only `InvalidInstanceID.NotFound`, a
  `terminated` instance, or (GCP) a complete project-wide aggregated list
  without the name counts as gone. Any other failure is "unknown", and an
  unknown never retires a `vm_records` row whose machine may still bill.
- **Routers must be tagged (AWS) or labelled (GCP)
  `lab-playground-site=<LAB_SITE_ID>` and `lab-playground-kind=router`.**
  The configured id or name alone never proves which machine it is: an
  untagged or foreign router makes every router start and stop fail, so every
  cloud deploy fails before anything is launched.
- **Lab machines answer metadata requests only with a session token (IMDSv2) on
  AWS.** The portal asks for it at every launch, whatever the image or the
  account defaults to. On Google Cloud the legacy metadata endpoints are off and
  no service account is attached. Software in an AWS image that reads the
  metadata without a token has to be updated.
- **No public lab address, no NAT: no direct TCP/UDP route to public
  addresses; the provider's DNS stays reachable until blocked separately.**
  Lab instances launch with `AssociatePublicIpAddress: false` (AWS; slot
  subnets also get `MapPublicIpOnLaunch=false`) or no `accessConfigs` (GCP).
  There is no NAT gateway or Cloud NAT, and the slot subnets have no route
  to public addresses, so a lab image must be complete. **Name resolution
  still works unless you close it.** On AWS the VPC's Amazon-provided
  resolver (the VPC base address + 2) answers
  a lab machine for any public name, and security groups do not filter it:
  measured on a live lab VM, `getent hosts example.com` resolved while every
  TCP and HTTPS attempt timed out. Recursive resolution of arbitrary names is
  a DNS-tunnel channel out of the lab (for example `iodine`), and a privilege
  escalation lab hands students root. **Before students run labs on AWS**,
  close it with AWS one-time setup step 7. GCP has the same gap (measured: a
  lab VM without any route out resolved public names through the metadata
  server, `169.254.169.254`, which firewall rules do not filter). **Before
  students run labs on GCP**, close it with Google Cloud one-time setup
  step 6.
- **Caps and expiry bound the bill.** `AWS_MAX_VMS` / `GCP_MAX_VMS` are
  required when the backend is enabled; admission counts live records plus
  unexpired reservations in one locked transaction and refuses past the cap.
  Every machine carries its expiry and is destroyed by the expiry loop like a
  Proxmox guest.
- **Leftovers are swept conservatively.** After the expiry pass, the orphan
  reaper lists each enabled cloud's site inventory and deletes an instance
  only when no record or create reservation names it and its expiry plus
  `ORPHAN_REAPER_GRACE_MINUTES` (default 60) has passed, and a network only
  when nothing uses it and its creation time plus that grace has passed.
  `ORPHAN_REAPER_DRY_RUN=true` logs each decision (`would delete …`) without
  deleting. The Proxmox and cloud passes share one budget
  (`ORPHAN_REAPER_MAX_PASS_SECONDS`, `ORPHAN_REAPER_MAX_PASS_GUESTS`).
- **Never share a site id.** Two portals with the same `LAB_SITE_ID` would
  each sweep the other's resources. The live contract runs use their own
  `live-<name>` site, which no portal may use, and refuse to start unless that
  site's inventory is empty.

## Shared address plan

Every student and every group owns two VLAN tags, an entry tag and an
internal tag (`app/vlan_allocator.py`). On every backend a tag is the identity
of a **network slot**. A cloud deployment is refused for an owner that lacks
either tag, exactly as on Proxmox. The entry-point machine goes in the
owner's entry slot and every other machine in the owner's internal slot; a
group deployment uses the group's two slots.

A cloud slot *N* (0–500) is the `/26` at `base + N × 64`
(`app/backends/network_slots.py`):

| Backend | Base | Slot 101 | Slot 400 | Slot 500 (highest) |
|---|---|---|---|---|
| Proxmox | `VLAN_BANDS` (default shown) | `10.101.0.0/24` | `10.100.4.0/24` | `10.200.4.0/24` |
| AWS | `AWS_LAB_CIDR`, default `172.20.0.0/16` | `172.20.25.64/26` | `172.20.100.0/26` | `172.20.125.0/26` |
| GCP | `GCP_LAB_CIDR`, default `172.21.0.0/16` | `172.21.25.64/26` | `172.21.100.0/26` | `172.21.125.0/26` |

```
AWS_LAB_CIDR 172.20.0.0/16 (inside the lab VPC's CIDR)
172.20.0.0 ─────────────────────────── 172.20.125.63   172.20.255.240/28
│ slot 0 │ slot 1 │ … │ slot 101 │ … │ slot 500 │  …  │ router subnet  │
│  /26   │  /26   │   │172.20.25.64│ │172.20.125.0│   │ (example, kept │
└────────┴────────┴───┴──────────┴───┴──────────┘     │ clear of slots)│
   created on first use, deleted when unused          └────────────────┘
```

- **Forbidden overlaps.** Startup (and `scripts/preflight_env.py`) refuses a
  base that overlaps `10.0.0.0/8` (Proxmox labs), `172.17.0.0/16` (Docker's
  default bridge, present on the jumpbox), the other enabled cloud's base,
  any network in `AWS_CLIENT_CIDRS` (AWS) and, with `VPN_MODE=headscale`,
  `100.64.0.0/10` (the tailnet), and a base smaller than a `/17` (slots
  0–500 need 32,064 addresses).
- **One shared VPC per cloud.** A VPC costs nothing on either cloud. All
  students share it; isolation comes from the per-deployment security group
  or firewall rule and the Headscale policy, not from separate VPCs.
- **Deployment networks.** A deployment's first launch creates its security
  group (AWS: all traffic to and from the group itself and each network in
  `AWS_CLIENT_CIDRS`, by default the tailnet `100.64.0.0/10`, both
  directions, nothing else; the default allow-all egress is revoked) or
  firewall rule (GCP: ingress from instances with that deployment's network
  tag only). It is deleted after the deployment's last record retires.
- **Slot networks.** A slot's subnet or subnetwork is created by the first
  deployment that needs it and deleted once no live record and no unexpired
  admission on that backend uses it. One the lifecycle leaves behind is
  reaped by the sweeper.

## AWS one-time setup

Create these once, in `<aws-region>`. None of them carries a
`lab-playground-kind` other than the router's `router`, so the portal never
lists or deletes them. Steps 2–5 build the Headscale subnet router; with
another VPN or an internal network, follow
[Using another VPN](#using-another-vpn-aws-client-vpn-site-to-site) or
[No VPN](#no-vpn-internal-network) for those steps instead.

1. **VPC** with a CIDR that contains `AWS_LAB_CIDR` (the default base needs
   the whole `172.20.0.0/16`):

   ```bash
   aws ec2 create-vpc --region <aws-region> --cidr-block 172.20.0.0/16 \
     --tag-specifications 'ResourceType=vpc,Tags=[{Key=Name,Value=<site-id>-lab}]'
   ```

2. **Public router subnet**, inside the VPC but outside the slot range
   (`172.20.0.0`–`172.20.125.63` for the default base), in
   `<aws-availability-zone>`, with its own route table to an internet
   gateway. The private slot subnets are created later by the portal and use
   the VPC's **main** route table, which must never get a `0.0.0.0/0` route:

   ```bash
   aws ec2 create-subnet --region <aws-region> --vpc-id <aws-vpc-id> \
     --availability-zone <aws-availability-zone> --cidr-block 172.20.255.240/28
   aws ec2 modify-subnet-attribute --region <aws-region> \
     --subnet-id <router-subnet-id> --map-public-ip-on-launch
   aws ec2 create-internet-gateway --region <aws-region>
   aws ec2 attach-internet-gateway --region <aws-region> \
     --internet-gateway-id <igw-id> --vpc-id <aws-vpc-id>
   aws ec2 create-route-table --region <aws-region> --vpc-id <aws-vpc-id>
   aws ec2 create-route --region <aws-region> --route-table-id <router-route-table-id> \
     --destination-cidr-block 0.0.0.0/0 --gateway-id <igw-id>
   aws ec2 associate-route-table --region <aws-region> \
     --route-table-id <router-route-table-id> --subnet-id <router-subnet-id>
   ```

   **No NAT gateway.** It would cost about $33/month standing and give the
   labs an internet route they must not have.

3. **Router security group**: SSH (`tcp/22`) only from the staff addresses,
   and all traffic from `AWS_LAB_CIDR` (lab replies and reverse shells it
   forwards to the tailnet). Keep the default egress, which Tailscale needs
   to reach Headscale:

   ```bash
   aws ec2 create-security-group --region <aws-region> --vpc-id <aws-vpc-id> \
     --group-name <site-id>-router --description "lab subnet router"
   aws ec2 authorize-security-group-ingress --region <aws-region> --group-id <router-sg-id> \
     --protocol tcp --port 22 --cidr <staff-cidr>
   aws ec2 authorize-security-group-ingress --region <aws-region> --group-id <router-sg-id> \
     --protocol -1 --cidr 172.20.0.0/16
   ```

4. **Router instance**, a `t4g.nano` (arm64, so an arm64 image) in the router
   subnet with an ephemeral public IPv4, tagged for this site, requiring
   IMDSv2, with the source/destination check off so it may forward:

   ```bash
   aws ec2 run-instances --region <aws-region> --image-id <arm64-linux-ami-id> \
     --instance-type t4g.nano --subnet-id <router-subnet-id> \
     --security-group-ids <router-sg-id> --key-name <staff-key-pair> \
     --metadata-options HttpTokens=required,HttpEndpoint=enabled \
     --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=<site-id>-router},{Key=lab-playground-site,Value=<site-id>},{Key=lab-playground-kind,Value=router}]'
   aws ec2 modify-instance-attribute --region <aws-region> \
     --instance-id <router-instance-id> --no-source-dest-check
   ```

   An account on the AWS **Free plan** refuses every instance type outside
   a short eligible list (`InvalidParameterCombination: ... not eligible for
   Free Tier`), `t4g.nano` included; use `t4g.micro` there, the smallest
   eligible arm64 type.

   Inside it, enable forwarding (`net.ipv4.ip_forward=1` in
   `/etc/sysctl.d/`), join Headscale and install the host input filter (both
   in [Router Tailscale flags](#router-tailscale-flags)). The portal starts
   and stops this instance; never terminate it.

5. **Return route.** Lab machines see students' tailnet addresses (no SNAT),
   so the main route table sends `100.64.0.0/10` to the router's network
   interface:

   ```bash
   aws ec2 describe-route-tables --region <aws-region> \
     --filters Name=vpc-id,Values=<aws-vpc-id> Name=association.main,Values=true
   aws ec2 create-route --region <aws-region> --route-table-id <main-route-table-id> \
     --destination-cidr-block 100.64.0.0/10 --network-interface-id <router-eni-id>
   ```

6. **Portal IAM policy.** Give the portal an identity with exactly this
   policy. Replace every placeholder: `<aws-region>`, `<aws-account-id>`,
   `<aws-vpc-id>`, `<router-instance-id>` and `<site-id>` (your
   `LAB_SITE_ID`). Launch and tag permissions require the site tag on the
   request; terminate, delete and security-group rule changes require it on
   the resource; router start and stop name the one router. `Resource: "*"`
   appears only on the read-only `Describe*` actions, which EC2 does not
   scope to resources.

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Sid": "ReadInventory",
         "Effect": "Allow",
         "Action": [
           "ec2:DescribeInstances",
           "ec2:DescribeImages",
           "ec2:DescribeSubnets",
           "ec2:DescribeSecurityGroups"
         ],
         "Resource": "*"
       },
       {
         "Sid": "LaunchSiteTaggedInstances",
         "Effect": "Allow",
         "Action": "ec2:RunInstances",
         "Resource": [
           "arn:aws:ec2:<aws-region>:<aws-account-id>:instance/*",
           "arn:aws:ec2:<aws-region>:<aws-account-id>:volume/*"
         ],
         "Condition": {
           "StringEquals": {"aws:RequestTag/lab-playground-site": "<site-id>"}
         }
       },
       {
         "Sid": "LaunchIntoTheLabVpc",
         "Effect": "Allow",
         "Action": "ec2:RunInstances",
         "Resource": [
           "arn:aws:ec2:<aws-region>:<aws-account-id>:subnet/*",
           "arn:aws:ec2:<aws-region>:<aws-account-id>:security-group/*",
           "arn:aws:ec2:<aws-region>:<aws-account-id>:network-interface/*"
         ],
         "Condition": {
           "ArnEquals": {"ec2:Vpc": "arn:aws:ec2:<aws-region>:<aws-account-id>:vpc/<aws-vpc-id>"}
         }
       },
       {
         "Sid": "LaunchFromImages",
         "Effect": "Allow",
         "Action": "ec2:RunInstances",
         "Resource": "arn:aws:ec2:<aws-region>::image/*"
       },
       {
         "Sid": "CreateSiteTaggedNetworks",
         "Effect": "Allow",
         "Action": ["ec2:CreateSubnet", "ec2:CreateSecurityGroup"],
         "Resource": [
           "arn:aws:ec2:<aws-region>:<aws-account-id>:subnet/*",
           "arn:aws:ec2:<aws-region>:<aws-account-id>:security-group/*"
         ],
         "Condition": {
           "StringEquals": {"aws:RequestTag/lab-playground-site": "<site-id>"}
         }
       },
       {
         "Sid": "CreateNetworksInTheLabVpc",
         "Effect": "Allow",
         "Action": ["ec2:CreateSubnet", "ec2:CreateSecurityGroup"],
         "Resource": "arn:aws:ec2:<aws-region>:<aws-account-id>:vpc/<aws-vpc-id>"
       },
       {
         "Sid": "TagOnlyAtCreation",
         "Effect": "Allow",
         "Action": "ec2:CreateTags",
         "Resource": [
           "arn:aws:ec2:<aws-region>:<aws-account-id>:instance/*",
           "arn:aws:ec2:<aws-region>:<aws-account-id>:volume/*",
           "arn:aws:ec2:<aws-region>:<aws-account-id>:subnet/*",
           "arn:aws:ec2:<aws-region>:<aws-account-id>:security-group/*"
         ],
         "Condition": {
           "StringEquals": {
             "ec2:CreateAction": ["RunInstances", "CreateSubnet", "CreateSecurityGroup"],
             "aws:RequestTag/lab-playground-site": "<site-id>"
           },
           "ForAllValues:StringEquals": {
             "aws:TagKeys": [
               "Name", "lab-playground-site", "lab-playground-vmid",
               "lab-playground-deployment", "lab-playground-expires",
               "lab-playground-slot", "lab-playground-kind", "lab-playground-created"
             ]
           }
         }
       },
       {
         "Sid": "ExtendSiteInstances",
         "Effect": "Allow",
         "Action": "ec2:CreateTags",
         "Resource": "arn:aws:ec2:<aws-region>:<aws-account-id>:instance/*",
         "Condition": {
           "StringEquals": {"ec2:ResourceTag/lab-playground-site": "<site-id>"},
           "ForAllValues:StringEquals": {"aws:TagKeys": ["lab-playground-expires"]}
         }
       },
       {
         "Sid": "ManageSiteNetworks",
         "Effect": "Allow",
         "Action": [
           "ec2:ModifySubnetAttribute",
           "ec2:AuthorizeSecurityGroupIngress",
           "ec2:AuthorizeSecurityGroupEgress",
           "ec2:RevokeSecurityGroupIngress",
           "ec2:RevokeSecurityGroupEgress",
           "ec2:DeleteSecurityGroup",
           "ec2:DeleteSubnet"
         ],
         "Resource": [
           "arn:aws:ec2:<aws-region>:<aws-account-id>:subnet/*",
           "arn:aws:ec2:<aws-region>:<aws-account-id>:security-group/*"
         ],
         "Condition": {
           "StringEquals": {"ec2:ResourceTag/lab-playground-site": "<site-id>"}
         }
       },
       {
         "Sid": "TerminateSiteInstances",
         "Effect": "Allow",
         "Action": "ec2:TerminateInstances",
         "Resource": "arn:aws:ec2:<aws-region>:<aws-account-id>:instance/*",
         "Condition": {
           "StringEquals": {"ec2:ResourceTag/lab-playground-site": "<site-id>"}
         }
       },
       {
         "Sid": "StartStopTheRouter",
         "Effect": "Allow",
         "Action": ["ec2:StartInstances", "ec2:StopInstances"],
         "Resource": ["arn:aws:ec2:<aws-region>:<aws-account-id>:instance/<router-instance-id>"]
       }
     ]
   }
   ```

   The router carries the site tag too, so `TerminateSiteInstances` could
   terminate it; the portal never does (it only lists `kind=instance`). If
   you want IAM to forbid that as well, add a `Deny` on
   `ec2:TerminateInstances` for the router's ARN. A router-less site (empty
   `AWS_ROUTER_INSTANCE_ID`) never calls `StartInstances` or
   `StopInstances`: drop the `StartStopTheRouter` statement.

   Test the policy before the class with the
   [live contract run](#live-contract-runs) and with the portal in sweeper
   dry run (`ORPHAN_REAPER_DRY_RUN=true`): a missing permission surfaces as a
   `BackendError` naming the refused EC2 call in the portal log, and the
   record or resource is kept, never retired.

7. **Close lab DNS before students use AWS.** The Amazon-provided resolver
   answers lab machines for any name (see the safety model above). Use Route
   53 Resolver DNS Firewall to block every name the labs do not need: it is
   associated with the whole VPC, so first make the router resolve through
   public resolvers rather than the VPC resolver, or the block also cuts the
   router off from Headscale. On the router:

   ```bash
   sudo mkdir -p /etc/systemd/resolved.conf.d
   printf '[Resolve]\nDNS=1.1.1.1 9.9.9.9\nDomains=~.\n' | \
     sudo tee /etc/systemd/resolved.conf.d/90-public-dns.conf
   sudo systemctl restart systemd-resolved
   resolvectl status   # the global servers above, not the VPC resolver
   ```

   Then, on the VPC (wait for each association to reach `COMPLETE`):

   ```bash
   all=$(aws route53resolver create-firewall-domain-list --region <aws-region> \
     --creator-request-id <site-id>-dns-all --name <site-id>-all \
     --query FirewallDomainList.Id --output text)
   aws route53resolver update-firewall-domains --region <aws-region> \
     --firewall-domain-list-id "$all" --operation ADD --domains '*'
   group=$(aws route53resolver create-firewall-rule-group --region <aws-region> \
     --creator-request-id <site-id>-dns-group --name <site-id>-lab-dns \
     --query FirewallRuleGroup.Id --output text)
   aws route53resolver create-firewall-rule --region <aws-region> \
     --creator-request-id <site-id>-dns-block --firewall-rule-group-id "$group" \
     --firewall-domain-list-id "$all" --priority 200 --action BLOCK \
     --block-response NXDOMAIN --name block-everything-else
   aws route53resolver associate-firewall-rule-group --region <aws-region> \
     --creator-request-id <site-id>-dns-assoc --firewall-rule-group-id "$group" \
     --vpc-id <aws-vpc-id> --priority 101 --name <site-id>-lab-dns
   aws route53resolver list-firewall-rule-group-associations --region <aws-region> \
     --query "FirewallRuleGroupAssociations[?VpcId=='<aws-vpc-id>']"
   ```

   If a lab needs a name, put it in a second domain list and add an `ALLOW`
   rule for it at a lower priority (for example `100`) than the block.
   Verify from a lab machine that `getent hosts example.com` now fails, and
   from the router that `tailscale status` still shows it online after a
   `sudo reboot`. The alternative is to turn VPC DNS off
   (`aws ec2 modify-vpc-attribute --vpc-id <aws-vpc-id> --no-enable-dns-support`)
   with the router on public resolvers as above; then lab images must not
   depend on name resolution at all (a Windows image may log on slowly).

## Google Cloud one-time setup

Create these once in `<gcp-project>`. Name your own resources without the
`lp-<site-id>-` prefix: the portal owns names of the form
`lp-<site-id>-s-<slot>` and `lp-<site-id>-d-<16 hex>`.

1. **Custom-mode VPC** and a **public router subnetwork** outside the slot
   range (`172.21.0.0`–`172.21.125.63` for the default base). The portal
   creates the private slot subnetworks in `GCP_REGION`, with Private Google
   Access off:

   ```bash
   gcloud compute networks create <gcp-network> --project <gcp-project> --subnet-mode=custom
   gcloud compute networks subnets create <site-id>-router --project <gcp-project> \
     --network <gcp-network> --region <gcp-region> --range 172.21.255.240/28
   ```

   A new network has a default route to the internet for every machine. Lab
   VMs cannot use it without an external address, but only the router needs
   it, so replace it with one that applies to the router alone:

   ```bash
   gcloud compute routes list --project <gcp-project> \
     --filter='network="https://www.googleapis.com/compute/v1/projects/<gcp-project>/global/networks/<gcp-network>" AND destRange="0.0.0.0/0"' \
     --format='table(name,network.basename(),destRange,tags.list())'
   gcloud compute routes create <site-id>-router-internet --project <gcp-project> \
     --network <gcp-network> --destination-range 0.0.0.0/0 \
     --next-hop-gateway default-internet-gateway --tags <site-id>-router
   gcloud compute routes delete <listed-default-route> --project <gcp-project>
   ```

   Delete only a route the list shows for `<gcp-network>` with an empty
   `TAGS` column.

2. **Router instance**: an `e2-micro` with `canIpForward`, an ephemeral
   external IP (the default), the network tag `<site-id>-router`, and this
   site's labels:

   ```bash
   gcloud compute instances create <gcp-router-name> --project <gcp-project> \
     --zone <gcp-zone> --machine-type e2-micro --subnet <site-id>-router \
     --can-ip-forward --tags <site-id>-router \
     --labels lab-playground-site=<site-id>,lab-playground-kind=router \
     --image-family <linux-image-family> --image-project <linux-image-project> \
     --no-service-account --no-scopes
   ```

   These two options do not change a router you already have. Without them
   Compute attaches its default service account, whose token anyone with a
   shell on the router can read. Check an existing router, and if it names an
   account, remove it while the router is stopped:

   ```bash
   gcloud compute instances describe <gcp-router-name> --project <gcp-project> \
     --zone <gcp-zone> --format='value(serviceAccounts[].email)'
   gcloud compute instances set-service-account <gcp-router-name> --project <gcp-project> \
     --zone <gcp-zone> --no-service-account --no-scopes
   ```

   Enable forwarding inside it (`net.ipv4.ip_forward=1`) and join Headscale
   ([Router Tailscale flags](#router-tailscale-flags)). The portal starts
   and stops it; never delete it, and never stop it by hand while a lab runs:
   the portal starts it again only for the next deployment.

3. **Firewall rules.** A custom-mode VPC denies all ingress by default.
   Add three operator rules; the portal adds one rule per live deployment
   and never touches these:

   ```bash
   # Staff-only SSH to the router
   gcloud compute firewall-rules create <site-id>-router-ssh --project <gcp-project> \
     --network <gcp-network> --direction INGRESS --allow tcp:22 \
     --source-ranges <staff-cidr> --target-tags <site-id>-router
   # Lab replies and reverse shells reach the router to be forwarded to the
   # tailnet, never the router's own address in the network
   gcloud compute firewall-rules create <site-id>-router-from-labs --project <gcp-project> \
     --network <gcp-network> --direction INGRESS --allow all \
     --source-ranges 172.21.0.0/16 --destination-ranges 100.64.0.0/10 \
     --target-tags <site-id>-router
   # The static tailnet rule: students' (policy-narrowed) traffic reaches lab VMs.
   # Every lab VM carries the network tag lp-<site-id>-lab.
   gcloud compute firewall-rules create <site-id>-lab-tailnet --project <gcp-project> \
     --network <gcp-network> --direction INGRESS --allow all \
     --source-ranges 100.64.0.0/10 --target-tags lp-<site-id>-lab
   ```

   For a rule created without `--destination-ranges`, narrow it with
   `gcloud compute firewall-rules update <site-id>-router-from-labs --project
   <gcp-project> --destination-ranges 100.64.0.0/10`.

4. **Return route** for the tailnet range through the router, for lab VMs
   only:

   ```bash
   gcloud compute routes create <site-id>-tailnet-return --project <gcp-project> \
     --network <gcp-network> --destination-range 100.64.0.0/10 \
     --next-hop-instance <gcp-router-name> --next-hop-instance-zone <gcp-zone> \
     --tags lp-<site-id>-lab
   ```

   **No Cloud NAT.** Lab VMs have no external IP, so without NAT they have
   no internet route.

5. **Portal service account.** Give it only what the portal calls, in five
   custom roles, each bound on the project:

   | Role | Permissions | IAM condition |
   |---|---|---|
   | inventory | `compute.instances.get`, `.list`; `compute.subnetworks.get`, `.list`; `compute.firewalls.get`, `.list`; `compute.zoneOperations.get`, `compute.regionOperations.get`, `compute.globalOperations.get`; `compute.images.useReadOnly` | none |
   | lab resources | `compute.instances.create`, `.delete`, `.setLabels`, `.setTags`; `compute.disks.create`; `compute.firewalls.create`, `.delete` | below |
   | slot subnetworks | `compute.subnetworks.create`, `.delete`, `.use` | none: the name condition below was refused for subnetworks (measured) |
   | network change | `compute.networks.updatePolicy` | `resource.name.endsWith("/networks/<gcp-network>")` |
   | router power | `compute.instances.start`, `.stop` | `resource.name.endsWith("/instances/<gcp-router-name>")` |

   Every deployment creates a firewall rule, which needs the network change
   role on the lab network. Google's documentation does not list networks
   among the resources a name condition supports, but the condition works
   (measured: the insert was refused while the condition named another
   network, and accepted once it named this one). If a deployment is refused
   with HTTP 403 for `compute.networks.updatePolicy`, wait a few minutes for
   the grant to apply; if that does not help, bind this one role without a
   condition, in a project that holds nothing but the labs.

   The condition of the lab resources role keeps the portal away from every
   machine and rule it did not create, the router included:

   ```
   (resource.type == "compute.googleapis.com/Instance" && resource.name.extract("/instances/{n}").startsWith("lp-<site-id>-")) ||
   (resource.type == "compute.googleapis.com/Disk" && resource.name.extract("/disks/{n}").startsWith("lp-<site-id>-")) ||
   (resource.type == "compute.googleapis.com/Firewall" && resource.name.extract("/firewalls/{n}").startsWith("lp-<site-id>-d-"))
   ```

   The predefined `roles/compute.instanceAdmin.v1`,
   `roles/compute.networkAdmin` and `roles/compute.securityAdmin` together
   also work, but let the portal delete the router and the operator's rules.
   The portal attaches no service account to lab VMs, so
   `roles/iam.serviceAccountUser` is not needed, and the metadata server
   issues them no access token. Everything else on it stays readable from a
   lab machine: the project's ID and number, the instance's name,
   description and labels, and all custom metadata of the project. **Never
   put a secret, a key or a private name into project metadata.**

   If your images live in another project, grant `roles/compute.imageUser`
   there. **Never grant Owner or Editor.**

   Newer organizations forbid service account keys by default
   (`constraints/iam.disableServiceAccountKeyCreation`). A portal outside
   Google Cloud then needs an exception for this project from an
   organization policy administrator, or workload identity federation.

6. **Close lab DNS before students use GCP.** An empty private zone for the
   DNS root answers every public name on the lab network with NXDOMAIN, for
   every record type and over UDP and TCP. Cloud DNS asks a network's private
   zones before Compute's internal names, so do not rely on any `*.internal`
   name on this network either; the metadata server stays reachable at
   `169.254.169.254`. The zone covers the router too, so first point the
   router at public resolvers, exactly as in AWS one-time setup step 7, and
   join it with `--accept-dns=false`, so that the VPN does not replace them.
   Then:

   ```bash
   gcloud services enable dns.googleapis.com --project <gcp-project>
   gcloud dns managed-zones create <site-id>-lab-dns-block --project <gcp-project> \
     --dns-name . --visibility private --networks <gcp-network> \
     --description "Answers NXDOMAIN for every public name on the lab network"
   ```

   It takes about a minute to apply. Verify from a lab machine, against the
   metadata server directly and with a public name that exists and was not
   looked up there before:

   ```bash
   dig @169.254.169.254 <public-name> | grep status        # NXDOMAIN
   dig +tcp @169.254.169.254 <public-name> | grep status   # NXDOMAIN
   ```

   Only `NXDOMAIN` proves the block: a timeout or `SERVFAIL` is a broken
   resolver, and a failed `getent` can be either. Then `sudo reboot` the
   router and check there that `getent hosts <headscale-host>` answers and
   `tailscale status` shows the router online. A lab that needs a public name
   needs its own, more specific private zone.

## Using another VPN (AWS Client VPN, site-to-site)

The tailnet is one way in, not the only one. A university may want students
to reach AWS labs through its own VPN: AWS Client VPN into the lab VPC, or a
site-to-site VPN or Transit Gateway from its campus network. Set:

```bash
VPN_MODE=external
VPN_NAME="the lab VPN"                     # what students are told to connect to
VPN_INSTRUCTIONS_URL=https://<your-vpn-guide>   # and/or a short VPN_INSTRUCTIONS text
AWS_CLIENT_CIDRS=<observed-source-cidr>    # what lab VMs see; table below. At most 8
# empty: the VPN does the routing
AWS_ROUTER_INSTANCE_ID=
```

**What the university must provide:**

- **The source CIDR(s) lab VMs see**, which is what `AWS_CLIENT_CIDRS`
  lists. It depends on how students arrive:

  | How students connect | What lab VMs see as the source | `AWS_CLIENT_CIDRS` |
  |---|---|---|
  | Client VPN endpoint **associated with a VPC subnet** (IPv4) | the endpoint's network interface in that target subnet: the endpoint source-NATs client traffic | the **target subnet's** CIDR. Make it a dedicated subnet outside `AWS_LAB_CIDR` with nothing else in it, since every lab admits all of it |
  | Client VPN endpoint **associated with a Transit Gateway** | the student's own client address: the source is preserved | the endpoint's **client CIDR** |
  | Site-to-site VPN or Transit Gateway from campus | the campus address | the **on-premises ranges** routed over the link |

  See [What is AWS Client VPN](https://docs.aws.amazon.com/vpn/latest/clientvpn-admin/what-is.html)
  and [Client VPN with a Transit Gateway](https://docs.aws.amazon.com/vpn/latest/clientvpn-admin/cvpn-tgw.html).
  **Confirm the observed source on one lab VM before the class:** connect
  over the VPN, open a session to the lab, and run `ss -tn` on the lab; the
  peer address must fall inside `AWS_CLIENT_CIDRS`. Each entry must be an
  IPv4 network no broader than a `/8`; `0.0.0.0/0` is always refused.
- **Routes to `AWS_LAB_CIDR`**, both ways: the VPN gives its clients a route
  to `AWS_LAB_CIDR` (a Client VPN route and authorization rule; the campus
  side of a site-to-site), and replies find their way back. With a
  subnet-associated Client VPN endpoint the replies go to its interfaces
  inside the VPC and need no route; with a Transit Gateway association or a
  site-to-site link, the VPC's main route table needs an entry sending the
  client CIDR or campus ranges to the Transit Gateway attachment or virtual
  private gateway. The main route table must still never get a `0.0.0.0/0`
  route.
- **No overlap:** the client CIDRs must not overlap `AWS_LAB_CIDR`, the
  Proxmox `10.0.0.0/8` or Docker's `172.17.0.0/16`. Startup and the
  preflight refuse an overlap with `AWS_LAB_CIDR`.

**What changes:**

- **Each deployment's security group admits exactly `AWS_CLIENT_CIDRS`** and
  itself, both directions, instead of the tailnet. Egress is still limited to
  those, so labs keep no internet route.
- **No router.** With `AWS_ROUTER_INSTANCE_ID` empty (likewise
  `GCP_ROUTER_INSTANCE`), the portal never starts, stops, waits for or reads
  a router: deploys skip the router step, and the idle-stop job skips that
  backend. Skip AWS setup steps 2–5 (router subnet, router security group,
  router instance, tailnet return route) and drop the `StartStopTheRouter`
  IAM statement. Steps 1, 6 and 7 (VPC, IAM, closing lab DNS) still apply.
  A router may still be configured with another VPN (say, a VPN appliance
  the portal should start on demand); it must be tagged as above.
- **The vpn page** names `VPN_NAME` and shows your instructions and link
  instead of the Tailscale steps, and never shows a Headscale key: `/auth/me`
  stops returning it. Messages such as "you must be on the course VPN" stay.
- **Headscale becomes optional.** `scripts/apply_headscale_policy.sh`,
  `scripts/rotate_headscale_keys.sh` and the Headscale steps of the term
  changeover are not needed; the roster's `headscale_key` column may be
  empty or absent.

**The isolation trade-off, plainly:** on the tailnet, the Headscale policy
lets each student reach only their own and their groups' slots. Group and
KOTH internal-network isolation (reached only through a pivot) is enforced
on the Proxmox labs through Headscale only; it is not enforced through
another VPN. Another VPN
has no such per-student policy here: **any connected VPN user can reach any
lab VM's address.** Labs remain isolated from each other (each deployment's
security group admits only itself and the client networks) and have no
internet or public address. If per-student isolation matters, the
university's VPN must enforce it (Client VPN authorization rules per group,
for example), or keep `VPN_MODE=headscale`.

**GCP** has no client-network setting: the portal never writes a source
range. GCP labs admit students through the operator's static
`<site-id>-lab-tailnet` rule (setup step 3); point its `--source-ranges` at
the source range lab VMs observe from the VPN instead of `100.64.0.0/10`,
and replace the `<site-id>-tailnet-return` route (step 4) with the VPN's
own return route.

**Proxmox** needs no portal change: labs are reached through the jumpbox's
routed lab VLANs, so any VPN that routes the lab VLAN ranges (by default
`10.0.0.0/8`) to the jumpbox works. The jumpbox's Tailscale steps
(`docs/JUMPBOX.md`) become optional.

**Changing `AWS_CLIENT_CIDRS` on a live site.** Every portal process reads
it once, at startup, so a process left running keeps the old value and
would converge groups back to it. Change it atomically:

1. Edit `AWS_CLIENT_CIDRS` (and `VPN_MODE`, if it changes) in `.env`.
2. Run `python3 scripts/preflight_env.py --summary .env`; fix every problem
   and check the `aws:` line lists the new networks.
3. Recreate the `vm-automation` container (the only one that runs portal
   code: every web worker and the scheduler) from the edited `.env`, using
   the deployment's own production Compose files:

   ```bash
   # .env names COMPOSE_FILE (as "Running a released image" sets it up):
   docker compose up -d --force-recreate vm-automation
   # no COMPOSE_FILE in .env (e.g. instance-role or metadata credentials):
   docker compose -f docker-compose.prod.yml up -d --force-recreate vm-automation
   ```

   A bare `docker compose` without `COMPOSE_FILE` reads `docker-compose.yml`,
   the development stack, and leaves the production container running with
   the old ranges. Never a rolling restart either: one old process left
   running can launch a VM and put the old ranges back on its group.
4. Only then let students launch again.

After the restart, a deployment's group is brought to the new set the next
time one of its VMs launches, and each such convergence logs a warning
naming the old and new networks. A deployment that launches nothing more
keeps its old ranges until it is deleted, so change the setting between
sessions, or expect running deployments to keep the old set until they end.

## No VPN (internal network)

`VPN_MODE=none` is for students who are already on an internal network that
routes to the labs, with no VPN client at all: a campus or on-premises
network, or for a cloud, private connectivity the operator set up (a
site-to-site link or Direct Connect into the lab VPC). **Labs are never
exposed publicly in this mode either:** they keep private addresses and no
internet route, and access relies entirely on the internal network's
routing.

- **Pages:** there is no vpn page and no Headscale key; My labs shows each
  lab's private address, reachable from the course network.
- **AWS:** `AWS_CLIENT_CIDRS` is required and lists the internal ranges
  allowed in (same limits: no `0.0.0.0/0`, nothing broader than a `/8`);
  leave `AWS_ROUTER_INSTANCE_ID` empty. Everything in
  [Using another VPN](#using-another-vpn-aws-client-vpn-site-to-site) about
  routes, setup steps, IAM and isolation applies unchanged.
- **GCP:** point the `<site-id>-lab-tailnet` rule's source at the internal
  ranges, as above; leave `GCP_ROUTER_INSTANCE` empty.
- **Proxmox:** routing only. The internal network must route the lab VLAN
  ranges to the jumpbox.

## Router Tailscale flags

Each cloud router joins the same Headscale as the jumpbox, with
`tag:jumpbox`, and advertises its whole cloud base; the per-student policy
narrows what each student may use:

Join with a short-lived, single-use pre-auth key **created with
`--tags tag:jumpbox`**, for a user that `tagOwners` lets own `tag:jumpbox`.
Pipe it from Headscale into a root-only file on the router, so that it is
never printed, kept in shell history or put on a command line:

```bash
# On the operator workstation
ssh <headscale-host> "cd <headscale-dir> && docker compose exec -T headscale \
    headscale preauthkeys create --user <infrastructure-user-id> --expiration 1h --tags tag:jumpbox" \
  | ssh <router> "sudo sh -c 'umask 077; cat > /run/lab-router-authkey'"
```

Then join on the router, and delete the file whether or not it worked:

```bash
# AWS router: the routes are AWS_LAB_CIDR; GCP router: GCP_LAB_CIDR
sudo tailscale up --login-server=<headscale-url> \
  --auth-key=file:/run/lab-router-authkey --advertise-routes=<cloud-cidr> \
  --snat-subnet-routes=false --stateful-filtering=false --accept-dns=false
sudo rm -f /run/lab-router-authkey
```

If the join failed, the key is still valid until it expires: end it with
`headscale preauthkeys expire --id <key-id>` (`headscale preauthkeys list`
shows the ID).

The tag comes from the key. Do not add `--advertise-tags`: Headscale 0.29
refuses to register a node that sends it with a tagged key (`requested tags
[tag:jumpbox] are invalid or not permitted`).

Verify that the router's node ID has `tag:jumpbox` in `tags` in
`headscale nodes list -o json` on Headscale 0.29. The tagged router is not
a device of its enrolling user; it gets the tag's access rather than the
user's staff access. The jumpbox joins the same way (`docs/JUMPBOX.md`,
step 3). Then approve the route on the Headscale host:

```bash
headscale nodes list-routes
headscale nodes approve-routes --identifier <router-node-id> --routes <cloud-cidr>
```

or add `"autoApprovers": {"routes": {"<cloud-cidr>": ["tag:jumpbox"]}}` to
the base policy.

**Router host input filter (required before students use the cloud).** A
student may reach every `tag:jumpbox` node's own tailnet address while the
base policy grants `tag:jumpbox:*`, and a student with root on a lab machine
reaches the router from the lab subnet: on AWS the router security group must
admit all traffic from the lab CIDR, because the router forwards lab replies
and reverse shells, and a security group cannot tell traffic forwarded
through the router from traffic to it. On GCP the firewall rule's destination
range already keeps labs away from the router's address in the network, but
not from its tailnet address. So the router itself drops new
connections addressed to it from the tailnet and from the labs, and leaves
forwarding alone. Replace `<lab-cidr>` with `AWS_LAB_CIDR` or
`GCP_LAB_CIDR`:

```bash
sudo mkdir -p /etc/nftables.d
sudo tee /etc/nftables.d/lab-router-input.nft >/dev/null <<'EOF'
table inet lab_router_input
delete table inet lab_router_input
table inet lab_router_input {
    chain input {
        type filter hook input priority -10; policy accept;
        ct state established,related accept
        iifname "tailscale0" counter drop
        ip saddr <lab-cidr> counter drop
    }
}
EOF
sudo tee /etc/systemd/system/lab-router-input-filter.service >/dev/null <<'EOF'
[Unit]
Description=Drop new connections to the lab router itself (nftables)
DefaultDependencies=no
Before=network-pre.target tailscaled.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/nftables.d/lab-router-input.nft
ExecReload=/usr/sbin/nft -f /etc/nftables.d/lab-router-input.nft
ExecStop=-/usr/sbin/nft delete table inet lab_router_input

[Install]
WantedBy=multi-user.target
EOF
sudo nft -c -f /etc/nftables.d/lab-router-input.nft
sudo systemctl daemon-reload
sudo systemctl enable --now lab-router-input-filter.service
sudo nft list table inet lab_router_input
```

The input hook sees only traffic addressed to the router; traffic it
forwards between the tailnet and the labs takes the forward hook and is not
touched. Staff reach the router over SSH on its public address (the
security group's staff rule), never over the tailnet. After a `sudo reboot`,
check that the unit is active, `tailscale status` shows the router online,
and the route still serves.

`--snat-subnet-routes=false` lets lab machines see each student's tailnet
address, which reverse shells need. That only works because the reply to
`100.64.0.0/10` comes back through the router: the main route table entry
and the disabled source/destination check on AWS, the `canIpForward` flag
and the tagged route on GCP, and IP forwarding inside the router on both. If
any of them is missing, students can open a connection but never see a reply.

The router's public IP is ephemeral on both clouds and is released when the
portal stops it, so a stopped router costs only its disk. Tailscale only
dials out, so a new address on the next start needs no change.

## Capacity and quota checks

- **The caps are mandatory.** Set `AWS_MAX_VMS` / `GCP_MAX_VMS` to the number
  of lab machines the class may run at once on that cloud; a missing or
  non-positive cap refuses to start. A lab that would pass the cap is refused
  as a whole at admission, before its router start, slot network or launch.
- **Subnets per VPC.** Each owner with labs running uses up to two slots
  (entry and internal), and each slot is one subnet while it is in use. AWS's
  default limit of 200 subnets per VPC is therefore roughly 100 students and
  groups with labs running at once. Request an increase for larger classes.
- **Request quotas before the first class.** New accounts get a few vCPUs.
  On AWS request the regional On-Demand vCPU quota for the instance family
  you use (a `t3.medium` is 2 vCPUs, so 90 machines need 180 plus the
  router), and check running instances, subnets per VPC and network
  interfaces. On GCP check, in `GCP_REGION`, the CPU quota (and the E2 CPU
  quota for `e2-*` types), instances, in-use IP addresses, and per project the
  subnetwork, route and firewall rule quotas: the portal holds one
  subnetwork per slot in use and one firewall rule per live deployment.
- **An AWS Free plan account launches only free-tier-eligible types**
  (measured: `t3.micro`/`small`, `t4g.micro`/`small`, `t8i.micro`/`small`,
  `c7i-flex.large`, `m7i-flex.large`); any other `instance_type` in
  `templates.yaml`, `t3.medium` included, is refused at launch until the
  account moves to a paid plan.
- **Rehearse with one student.** Deploy one group as a test student, reach
  the machine over the VPN, destroy it, and confirm the inventory is empty
  (see [Configure and validate the portal](#configure-and-validate-the-portal))
  before the class starts.

## Cost model

On-demand US list prices, verified 2026-11-04 for IPv4 and NAT; the instance
prices are list prices. **Re-check every price for your region and date
before relying on them.**

| Item | While a session runs | Between sessions |
|---|---|---|
| VPC, subnets, security groups, firewall rules, routes | free | free |
| Router, AWS `t4g.nano` plus public IPv4 | about $0.009/h | 8 GB gp3 disk, about $0.64/month |
| Router, GCP `e2-micro` plus external IPv4 | about $0.013/h (e2-micro is free-tier eligible in some US regions) | 10 GB disk, about $0.40/month |
| NAT gateway | **not used** (AWS would be $0.045/h plus $0.045/GB, about $33/month standing) | none |
| Lab machine, e.g. AWS `t3.medium` | about $0.042/h each | none (deleted) |
| Lab machine, e.g. GCP `e2-medium` | about $0.034/h each | none (deleted) |
| Lab disk, 30 GB | about $0.003/h each | none (deleted with the instance) |

Worked example: 90 students with one `t3.medium` machine each, for a 4-hour
session, costs about 90 × 4 × ($0.042 + $0.003) ≈ **$16** on AWS, or about
**$13** on GCP with `e2-medium`, plus a few cents for the router. Windows images
on AWS add the Windows license to the hourly rate.

The router stops after `<BACKEND>_ROUTER_IDLE_MINUTES` (default 30) with no
live record and no unexpired admission on that backend, so between sessions
only the router disks bill, plus about $0.20/month for the private DNS zone that
closes lab DNS on GCP.

## Configure and validate the portal

1. **Migrate before the new code starts.** Back up the database and run
   every migration in "Redeploy an Existing Production Host"
   (`docs/PRODUCTION_DEPLOYMENT.md`), which includes
   `migrate_add_vm_backend.py`. It adds `backend`, `provider_id`,
   `deployment_id` and `network_slot` to `vm_records`; existing rows become
   `backend='proxmox'`.

2. **Fill the cloud section of `.env`** from `.env.example`:
   `ENABLED_BACKENDS` (for example `proxmox,aws`), `LAB_SITE_ID`, and the
   enabled cloud's `AWS_*` or `GCP_*` settings, including the cap. Choose
   `VPN_MODE` (`headscale`, the default, `external` or `none`); with
   `external` or `none`, set `AWS_CLIENT_CIDRS` and leave the router empty
   ([Using another VPN](#using-another-vpn-aws-client-vpn-site-to-site)).
   `docker-compose.prod.yml` passes each of these names into the container;
   an empty value means the code's default, exactly as if it were unset.
   `VLAN_BANDS` must equal the value in `scripts/site.env` (the jumpbox's);
   with a cloud enabled the portal refuses a band above slot 500.

3. **Credentials, never in a tracked file.** AWS uses boto3's standard chain
   and GCP uses Application Default Credentials. **A portal host that runs
   in the same cloud needs no override and no key entries:** an instance
   role (AWS; set the instance metadata hop limit to 2 so a container can
   reach it) or the attached service account (GCP metadata server) is found
   by the SDK on its own. Otherwise create an operator-owned override next to
   `docker-compose.prod.yml`, keep it out of git, and keep key values in
   `.env`. Use the snippet for the clouds you enabled: each `:?` entry stops
   Compose until that key is set, so never copy another cloud's entries.

   AWS only (keys in `.env`):

   ```yaml
   # docker-compose.cloud.yml (operator-owned, untracked) - AWS only
   services:
     vm-automation:
       environment:
         - AWS_ACCESS_KEY_ID=${AWS_ACCESS_KEY_ID:?Set AWS_ACCESS_KEY_ID in .env}
         - AWS_SECRET_ACCESS_KEY=${AWS_SECRET_ACCESS_KEY:?Set AWS_SECRET_ACCESS_KEY in .env}
   ```

   GCP only (a service account key file on the host, owner uid 1000, mode
   0400; nothing in `.env`):

   ```yaml
   # docker-compose.cloud.yml (operator-owned, untracked) - GCP only
   services:
     vm-automation:
       environment:
         - GOOGLE_APPLICATION_CREDENTIALS=/run/secrets/gcp-portal.json
       volumes:
         - type: bind
           source: /etc/lab-playground/gcp-portal.json
           target: /run/secrets/gcp-portal.json
           read_only: true
   ```

   AWS and GCP both enabled, neither through a role or metadata server:

   ```yaml
   # docker-compose.cloud.yml (operator-owned, untracked) - both AWS and GCP
   services:
     vm-automation:
       environment:
         - AWS_ACCESS_KEY_ID=${AWS_ACCESS_KEY_ID:?Set AWS_ACCESS_KEY_ID in .env}
         - AWS_SECRET_ACCESS_KEY=${AWS_SECRET_ACCESS_KEY:?Set AWS_SECRET_ACCESS_KEY in .env}
         - GOOGLE_APPLICATION_CREDENTIALS=/run/secrets/gcp-portal.json
       volumes:
         - type: bind
           source: /etc/lab-playground/gcp-portal.json
           target: /run/secrets/gcp-portal.json
           read_only: true
   ```

   If one cloud uses its role or metadata server and the other needs keys,
   use only the other cloud's snippet.

   Name the override in `.env`, the way "Running a released image"
   (`docs/PRODUCTION_DEPLOYMENT.md`) names its own, so a plain
   `docker compose` (no `-f`) uses it for every command:

   ```bash
   COMPOSE_FILE=docker-compose.prod.yml:docker-compose.cloud.yml
   # with a release image: docker-compose.prod.yml:docker-compose.release.yml:docker-compose.cloud.yml
   ```

   **Then never pass `-f docker-compose.prod.yml` alone to `up`**: an explicit
   `-f` replaces `COMPOSE_FILE`, and the app is recreated without
   credentials. Every cloud call then fails with `BackendError`; records are
   kept and cloud machines keep running (and billing) until the next `up`
   with the override. `exec` and `logs` never recreate a container and are
   safe.

4. **Add backend blocks to `templates.yaml`.** `templates.example.yaml`'s
   `multi-backend-example` group shows a machine with Proxmox, `aws:` and
   `gcp:` specs. Set `backend: aws` or `backend: gcp` on a group only after
   that backend is enabled; every machine of one group must resolve to the
   same backend, and `koth_mode` groups stay on Proxmox. On an AWS Free plan
   account, `instance_type` must be one of the eligible types (see
   [Capacity and quota checks](#capacity-and-quota-checks)).

5. **Preflight, then start.**

   ```bash
   python3 scripts/preflight_env.py --summary .env
   docker compose up -d --build                              # COMPOSE_FILE set (override)
   docker compose -f docker-compose.prod.yml up -d --build   # no override: instance role / metadata server
   ```

   Startup refuses missing settings of an enabled backend, a missing or
   invalid `LAB_SITE_ID`, a non-positive cap, an overlapping or undersized
   lab CIDR, an unknown `VPN_MODE`, `external` without instructions, and an
   invalid, too-broad or (outside `headscale`) missing `AWS_CLIENT_CIDRS`.
   With `--summary` the preflight first prints the active VPN mode and, per
   enabled backend, whether it uses a router and which client networks its
   labs admit; without it the output is only the problems. The
   admin template validation reports groups whose backend is
   not enabled or whose cloud block is incomplete. `preflight_env.py`
   applies the production rules: run against a local test instance's `.env`
   (the development compose's fixed MySQL passwords) it exits 1 on
   `MYSQL_ROOT_PASSWORD` and `MYSQL_PASSWORD` alone. Those two lines are
   expected there; every other line, the cloud ones included, still counts.

6. **Verify with one VM.** Turn on `ORPHAN_REAPER_DRY_RUN=true` for the first
   session. As a test student, deploy one cloud group: with a router, the
   first deployment of a session starts it first (allow roughly a minute).
   Check that **my labs** shows a private address inside the slot's `/26`, that
   you reach it over the VPN, and that the router (if any) is running.
   Destroy it, then check the inventory below is empty apart from the
   router, and that the router stops after the idle minutes. Read the
   reaper's `would delete` lines before you turn dry run off.

   To test a lab machine from the router itself, use the router's tailnet
   address as the source, for example
   `nc -s "$(tailscale ip -4)" -zv <lab-ip> 2222`. A connection from the
   router's own VPC address times out on every port: the deployment
   security group admits only its own members and `AWS_CLIENT_CIDRS` (the
   tailnet `100.64.0.0/10` by default), by design.

Two accepted limits:

- **A Proxmox node may not be named `aws` or `gcp`.** Cloud admission
  reservations use those names as their node key, so a Proxmox node of that
  name would share (and lose) capacity. Startup refuses such a `FIXED_NODE`,
  the admin template validation reports such a
  `load_balancing.fixed_node` or `template_locations`/`storage_locations`
  key, and admission never selects a cluster node of that name.
- **With Proxmox enabled, a Proxmox outage also blocks labs pinned to a cloud
  with `backend:`.** VMID allocation still reads the Proxmox inventory so that
  it never hands out a VMID someone occupied by hand (an accepted trade-off).
  A lab with a [`deploy_order`](#deploy-order) is not blocked: while Proxmox is
  down its VMIDs are allocated without that inventory. A cloud-only portal
  does not read Proxmox at all.

**Do not change a placement setting while the backend holds anything.** The
portal identifies its networks by placement as well as by tag, so changing
one strands what was created under the old value:

| Changed | Effect on what exists |
|---|---|
| `AWS_LAB_VPC_ID` | Old subnets, security groups and instances are still listed by site tag, but every delete is refused (wrong VPC), so their records cannot be destroyed, and a slot whose old subnet exists cannot be used. |
| `GCP_NETWORK` | Old subnetworks and firewall rules are no longer listed or deleted; old instances are refused (wrong network), so their records cannot be destroyed. |
| `GCP_REGION` | Old subnetworks are no longer released by the lifecycle, and the same slot cannot be created in the new region while its old range exists; the sweeper removes unused old ones after the grace period. |
| `AWS_REGION`, `GCP_PROJECT`, `LAB_SITE_ID` | Everything created before becomes invisible to the portal. |
| `AWS_AVAILABILITY_ZONE`, `AWS_LAB_CIDR`, `GCP_LAB_CIDR` | A slot whose old subnet exists cannot be used until that subnet is released; an AWS instance in such a slot cannot be destroyed (its slot subnet cannot be identified). |

Change them only after [teardown](#teardown-and-incident-response) has left
the backend with no records and an empty inventory. If you already changed
one, clean up by hand with the old value, as in that section: list by the
site tag (AWS) or the `lp-<site-id>-` name (GCP), check each resource's
VPC/network and region against the old value, and delete instances first,
then security groups or firewall rules, then subnets.

### Live contract runs

`tests/live/` drives the real backends against a real account
(`tests/live/README.md` has the full contract). Run it once per account and
after any provider change, from a checkout without a production `.env`:

```bash
export LIVE_AWS=1 ENABLED_BACKENDS=aws LAB_SITE_ID=live-contract AWS_MAX_VMS=1 \
       AWS_REGION=<aws-region> AWS_AVAILABILITY_ZONE=<aws-availability-zone> \
       AWS_LAB_VPC_ID=<aws-vpc-id> AWS_LAB_CIDR=172.20.0.0/16 \
       AWS_ROUTER_INSTANCE_ID=<live-router-instance-id> \
       LIVE_AWS_IMAGE_ID=<aws-ami-id> LIVE_AWS_INSTANCE_TYPE=<small-instance-type>
uv run python -m pytest tests/live/test_aws_contract.py -v -rs
# GCP: LIVE_GCP=1 ENABLED_BACKENDS=gcp GCP_MAX_VMS=1 plus the GCP_* settings,
#      LIVE_GCP_IMAGE and LIVE_GCP_MACHINE_TYPE; tests/live/test_gcp_contract.py
```

- **A dedicated live site.** `LAB_SITE_ID` must be `live-<name>` and used by
  no portal, with its own router tagged or labelled for that live site. The
  run refuses to start unless the site's inventory is empty, and caps itself
  at one machine with a 30-minute expiry.
- **What it verifies:** one full lifecycle per cloud (admission at a cap of
  one, router, slot network, launch, identity, status, private addresses
  inside the slot, expiry update, refusal at the cap, teardown and an empty
  inventory), plus the provider behaviours the unit fakes assume, such as
  `ClientToken` idempotency and `DependencyViolation` on AWS, and operation
  waits, aggregated-list warnings and `requestId` replay on GCP.
- **What a skip means.** Without its flag and every variable, a provider's
  tests are skipped before any client is built. A check whose race the run
  could not reproduce (for example the router already past `pending`) is
  reported SKIPPED with the reason; it is unproven, not passed.
- Teardown always runs and must leave the live site's inventory empty;
  otherwise it fails with the cleanup commands filled in.

## Deploy order

`deploy_order` in `templates.yaml` lists the backends a lab may land on, most
preferred first. Each new deployment goes to the first one that answers and is
below its threshold. The portal needs `VPN_MODE=headscale` for a cloud in the
list, because only the Headscale policy keeps students out of each other's
cloud labs.

Proxmox first, then AWS, then Google Cloud:

```yaml
deploy_order:
  - backend: proxmox
    max_memory_percent: 80
  - backend: aws
    max_vms: 30
  - backend: gcp
    max_vms: 30
on_unavailable: next     # the default; or: stop

deployment_groups:
  - display_name: "Linux Lab"
    # ... no backend: here, and every machine has a Proxmox, aws: and gcp: spec
```

AWS first, then Google Cloud, then Proxmox:

```yaml
deploy_order:
  - backend: aws
    max_vms: 30
  - backend: gcp
    max_vms: 30
  - backend: proxmox
    max_memory_percent: 80
```

A catalog without `deploy_order` behaves as before: each group runs on its
`backend:`, or on Proxmox.

### Which labs follow it

| Group | Where it runs |
|---|---|
| no `backend:` and no `deploy_order` of its own | the order at the top of the file |
| its own `deploy_order` | only that order; the one at the top, with its `on_unavailable`, does not apply |
| `backend:` on the group or on a machine | exactly that backend, no other |
| `koth_mode: true` | Proxmox |

A tier is used for a lab only if every machine has a spec for that backend and
the lab needs nothing the backend lacks. On a cloud that excludes `group_mode`
labs and the lab network keys (`address`, `dns`, `start_after`, `ready`). A
tier of the top-level order that does not fit is left out for that lab, and
administrators see why on the **settings** page, under "Where labs run" and "Lab
catalog", and as `config_notes` in `/templates`. In a group's own order it is an error, and the lab is not
deployed until the catalog is corrected.

### Thresholds

| Key | Backends | The tier is full when |
|---|---|---|
| `max_memory_percent` | `proxmox` | no node can take the machines without passing this share of its memory. Memory that is promised counts, not only memory in use: machines still starting, and deployments in progress |
| `max_vms` | all | the portal's live machines there, with those being deployed and launches nobody confirmed, would exceed it |

- **Thresholds count the whole backend**, not one lab: machines of pinned
  groups and KoTH games count too.
- **Without a threshold the other limits decide.** They always apply:
  `MEMORY_THRESHOLD`, `CPU_THRESHOLD` and a group's `load_balancing` on
  Proxmox, `AWS_MAX_VMS` and `GCP_MAX_VMS` on the clouds. A threshold above
  them has no effect, and staff see a warning.
- **The caps in `.env` remain the spending limit.** Every cloud in an order
  needs one, and the portal never creates more machines than it allows.
- **A lab lands as a whole on one backend.** Its machines are never split
  between backends. On Proxmox they may be spread over nodes that hold the
  template.
- **Nothing moves later.** A lab stays where it landed until it is destroyed.
  New labs use the first tier again as soon as it has room.

### When a tier cannot take a lab

| State | Examples | What happens |
|---|---|---|
| full | over a threshold or a cap | the next tier is tried |
| down | connection refused, timeout, no node online, an inventory that cannot be read, the jumpbox unreachable | `next`: the next tier is tried. `stop`: the student is asked to try again later |
| needs staff | rejected credentials, an untrusted certificate, a refused quota, a missing image or cap | nothing else is tried, and staff get an alert |
| failed while creating | any error after a create was sent | nothing else is tried; the usual cleanup removes or records what was created |
| undecided | a lab of many machines on nearly full nodes, for which the search for a fit ran out of time | nothing else is tried; the student is asked to try again, and staff get an alert |

If no tier is left, the student reads that all lab capacity is in use, or, when
no tier answered at all, that no lab can be started right now. "Where labs
run" on the **settings** page shows which tier refused and why.

**How down is decided.** The portal asks a backend for an answer with a
5-second timeout, twice. An answer that refuses the portal, or an untrusted
certificate, is not an outage. All workers share the result. A backend that is down
is asked again every 30 seconds while students deploy, and every minute
otherwise, so it is used again shortly after it returns. Staff get one alert
when it goes down and one when it is back. Proxmox also counts as down while
the Headscale peer watchdog reports that it cannot reach the jumpbox, because
students could not reach a lab there. That needs the watchdog's timer
(`docs/JUMPBOX.md`); without it only the API is checked.

**Costs.** With `next`, an outage of a site you own sends new labs to a cloud
you pay for, up to its `max_vms` and cap. Use `on_unavailable: stop` if they
should wait instead.

### A student's lab on a backend that is down

My labs shows that the lab cannot be reached. If the student launches it again,
the portal asks in a dialog whether to start a replacement on another backend,
and starts it only after that second click. The offer needs `on_unavailable: next` and another tier.

- The old lab stays on record and is marked as replaced. It is destroyed when
  its backend answers again, **with any work on it**. The student is told so
  before confirming. When only the jumpbox is down, that is within minutes.
- The confirmation is good for exactly the labs it named. If the student's labs
  change meanwhile, the portal asks again. If the backend returns before the
  replacement starts, the old lab is kept and no new one starts.
- **Only the machine that was replaced is deleted.** The portal writes the
  deployment into the notes of each Proxmox guest, with the guest's
  `vmgenid`, which Proxmox changes on every restore. If the notes are missing
  or differ, for example because the machine was created before this release or
  was restored from a backup, nothing is deleted and staff get an alert. A
  container has no `vmgenid`, so for it the deployment alone decides.
- A student has at most one replaced lab and one usable lab. Another
  replacement is possible once the first replaced lab has been removed.
- Backends that are down cannot destroy anything. Their machines may keep
  running, and billing on a cloud, until they answer.

### A launch nobody confirmed

The answer to a launch can get lost: a timeout, or a portal that stops at that
moment. The machine may then run without a record. The portal therefore notes
each launch before it sends it, on every backend and with or without a
`deploy_order`. Until the outcome is known, the machine **keeps everything it may
use**: its VMID, its memory, its place under `max_vms` and the cap, and its
networks. Its owner cannot start another lab, and its group or King of the Hill
game cannot give its networks away.

The owner's launch shows as **not confirmed** on My labs, and ends by itself as
done or failed once the portal knows. A restart of the portal ends the jobs it
had running in the same way, and the portal settles their launches from the next
minute on, without waiting for the 15 minutes a dead launch holds its numbers.

The portal looks at open launches every minute, at most 20 on each backend and for
about 30 seconds in all. The next minute goes on with the others. It settles a
launch only on evidence:

- **The machine is found.** It gets a cleanup record and is removed a minute
  later. Staff get an alert.
- **The launch was refused before it started.** On Proxmox that is an answer 400
  or 403, or "VMID already exists". An internal error (500) is not enough,
  because Proxmox can report one after the clone has begun.
- **The launch has ended and left nothing.** On Proxmox: its own task says that it
  failed, or no clone or create runs on the node any more, and the cluster does not
  list the VMID. Unless its own task says that it failed, this must hold twice, 15
  minutes apart. On a cloud: the inventory does not list the machine, twice, 15
  minutes apart. In a rare case Proxmox runs a clone that its task list does not
  show. If that machine appears after the launch was given up, the portal leaves it
  alone and staff get the alert "Nobody knows the Proxmox machine ...".

So a launch that Proxmox answered with an internal error usually keeps its owner
waiting for 15 to 30 minutes.

**Whose machine it is.** On Proxmox a name or a VMID alone proves nothing. A machine
that no finished launch recorded is removed only if it has the VMID and the type of
the noted launch, is no template, and names that launch's deployment in its notes. The
notes of a finished clone also hold its `vmgenid`, which Proxmox changes on every clone
and restore. If it differs, the machine is a later copy and stays. All of this is
checked again right before the stop and the delete.

Containers, and clones that were cut off early, have no `vmgenid` in their notes. So if
you restore a backup of such an abandoned lab machine by hand under the same VMID, the
portal takes it for that machine and removes it. Restore it under another VMID.

If the check shows that another machine has the VMID of a cleanup record now, the
abandoned one is gone: the portal ends the cleanup, leaves the other machine alone, and
staff get the alert "VM ... is another machine now".

**What the portal's Proxmox user needs.** Without these privileges nothing is deleted or
given up by mistake, but more is left to you:

- `VM.Audit` on the VMIDs of the labs, also after a machine is gone. Without it Proxmox
  leaves a machine out of its list instead of refusing, so the portal takes no machine
  for gone and keeps its record.
- `Sys.Audit` on every node that runs labs. Without it Proxmox shows a token only its own
  tasks. A clone that the portal sent before its token was changed would be missing, so
  the portal does not take "no clone runs" from such a list. Placing labs by memory needs
  this privilege anyway.

The **machines** page lists the open launches under **Not settled**, also on a
site without a `deploy_order`, with the owner, the lab, the place, the machine
numbers, the time since, and what the last look found. Staff get an alert about
one that is still open after an hour, and again after a restart of the portal. The
list and the alert give the reason:

- **Proxmox is still creating a machine.** The clone or create task has not ended.
  If it hangs, stop the task in Proxmox. The portal sees that it has ended. Without
  a task number in the message, the portal does not know which task it was, and
  waits for every clone that runs on that node.
- **Its creation is not finished or ended half-way.** If no task works on the
  machine any more, delete it in Proxmox.
- **It is not the machine of this launch**: other notes, another type, a template or a
  later copy. Look at the machine. If nobody needs it, delete it. Otherwise leave it.
  Then clear the launch as shown below.
- **The portal needs a privilege to tell.** Grant it. The portal settles the rest.
- **The backend is not enabled or never answers.** Look for the machine at the
  provider (on a cloud, `lab-playground-vmid` holds the VMID), remove it there, and
  clear the launch.

#### Clear a launch

Clearing makes the portal forget the launch. A machine that appears later is then
nobody's, and its VMID and networks may be used again. So first make sure of all three:

1. The portal no longer works on it. The launch is older than 30 minutes.
2. Nothing creates it any more. On the node, `pvenode task list --source active`
   shows no `qmclone` or `vzcreate` that could be it. After an internal error of
   Proxmox also look for the process: `ps ax | grep 'task UPID'`.
3. Nothing of it is there. `pvesh get /cluster/resources --type vm` does not list the
   VMID, or what it lists is certainly somebody else's. On a cloud, search the
   instances for `lab-playground-vmid`.

Then press **Clear** next to the launch on the **machines** page, and confirm. The
portal refuses (409) while the deployment is still in progress. Clearing ends the
launch's job as failed, lets the owner launch again, and writes an alert with your
login. An administrator can also send `POST /admin/unsettled/<deployment_id>/clear`.

A release without the button, and a purge while the portal is stopped, need the
database instead. Read the launch, and delete exactly that one:

```sql
SELECT vmid, deployment_id, backend, student_name, template_name, FROM_UNIXTIME(sent_at)
  FROM launch_claims WHERE vmid = <vmid>;
DELETE FROM launch_claims WHERE vmid = <vmid> AND deployment_id = '<deployment_id>';
```

### Access notes

`ACCESS_NOTE_PROXMOX`, `ACCESS_NOTE_AWS` and `ACCESS_NOTE_GCP` in `.env` each
show one line of plain text on each running lab of that backend on My labs. They are for
sites where students reach one backend differently. Nothing else tells students
which backend a lab with a `deploy_order` is on: names, networks and logins that
a nested `proxmox:` block changes are left out until the lab runs. Then its
owner sees the login of their own machines, even if it tells the backend. The
backend is not announced, but it is no secret worth a lab nobody can sign in to.

### Turn it on

1. Set up each cloud, its cap and its router as this document describes, and
   add it to `ENABLED_BACKENDS`.
2. [Apply the Headscale policy](#apply-the-headscale-policy) after every change
   of `ENABLED_BACKENDS`. Run the script again without `--apply`: it must
   report no difference. Until then students cannot reach the new backend.
3. Give every machine of the labs a spec for each backend, and deploy one lab
   pinned with `backend:` on each cloud first.
4. Add `deploy_order`, remove `backend:` from the groups that should follow it,
   and restart the portal.
5. Open **settings** as an administrator. "Where labs run" lists each order with
   live use against its thresholds, the state of each backend, catalog problems,
   and the labs that went past the first tier. It is there only when the catalog
   has a `deploy_order`, or something is left of one.

### Turn it off or roll back

Remove `deploy_order` and restart; labs already running are not affected. Keep
a cloud in `ENABLED_BACKENDS`, with its credentials, until it has no machines
left, as [Teardown](#teardown-and-incident-response) describes.

A release without `deploy_order` ignores the key, so its groups run on Proxmox
again. It also ignores that a lab was replaced: a student who extends the
replacement would extend the old lab with it, so both would keep running.
**Drain first, on the newer release:**

1. Give each group that should stay on a cloud its `backend:`, remove
   `deploy_order` and restart. No further replacement can start.
2. Block new deployments at your proxy and wait for the running ones to finish.
   `scripts/list_unsettled.py` shows what is still open
   (`docs/PRODUCTION_DEPLOYMENT.md`).
3. Run this query until it returns **no row**:

   ```sql
   SELECT 'replaced lab' AS blocks_rollback, vmid, vm_name, student_name, backend
   FROM vm_records WHERE destroyed = 0 AND replaced_at IS NOT NULL
   UNION ALL
   SELECT 'unsettled launch', vmid, template_name, student_name, backend
   FROM launch_claims;
   ```

   A replaced lab goes when its backend answers. Destroy one the portal could
   not prove to be the right machine on the **machines** page, after checking it. An
   unsettled launch goes once the portal has found out what became of it, usually
   after 15 to 30 minutes, or see [above](#a-launch-nobody-confirmed).
4. Stop the portal, run the query once more, and switch to the older release.

If a row cannot be removed because its backend stays down, do not open the
older release to students. Keep the database in any case: the older release
ignores the added columns and tables.

## Working while Proxmox is down

A second backend helps only if nothing on the way to it depends on the Proxmox
site. The portal and the cloud router do not:

- **The portal** starts, signs students in, lists labs and deploys to a cloud
  without any answer from Proxmox. While Proxmox is down, new cloud machines
  get their VMIDs without its inventory. The exception is a group pinned with
  `backend: aws` or `backend: gcp`, which still needs that inventory (see
  [the accepted limits](#configure-and-validate-the-portal)); give it a
  `deploy_order` with one entry to avoid this.
- **The cloud router** is started through the cloud's API and joins the tailnet
  on its own. Students reach cloud labs through it. The jumpbox is not on that
  path.

Your installation must provide the rest. Check each of these before you rely
on it:

| Must not run on, or route through, the Proxmox site | Why |
|---|---|
| the portal host, its database and its reverse proxy | nothing can be deployed without them |
| the Headscale server and its relay (DERP), if you run your own | the router cannot join and students cannot connect without them |
| the DNS server for the portal and Headscale names, and any DNS server Headscale gives to clients | names stop resolving |
| the portal's route to the cloud APIs | the portal cannot create machines or start the router |

Two things cannot be done during the outage, so do them before:

- **Apply the Headscale policy.** With Proxmox enabled, the script needs the
  jumpbox and refuses to apply without it. Students and backends covered by the
  last applied policy keep working; a student added during the outage cannot
  reach a lab until it is applied.
- **Approve the router's route**, and make sure its Tailscale state survives a
  stop and start.

To test it, block the portal's connection to the Proxmox API on a staging site
and follow "Deploy order" in `docs/STAGING.md`.

## Apply the Headscale policy

Adding a cloud widens nothing by itself: the Headscale policy grants each
student only their own networks on every backend. Applying it to the live
Headscale host is an operator step, not part of a deployment.

`scripts/apply_headscale_policy.sh` reads `scripts/site.env`
(`PORTAL_HOST`, `PORTAL_APP_CONTAINER`, `HEADSCALE_HOST`, `HEADSCALE_DIR`;
`JUMPBOX_SSH` for `--apply` with the proxmox backend; optional `HEADSCALE_BASE_POLICY`, default
`config/headscale-acl.json`, `HEADSCALE_POLICY_FILE`, default
`/etc/headscale/acl.json`, and `JUMPBOX_PEER_WAIT`, default 60 seconds):

```bash
scripts/apply_headscale_policy.sh            # dry run: prints a summary of the change, writes nothing
scripts/apply_headscale_policy.sh --verbose  # dry run with the full diff, which names roster logins
scripts/apply_headscale_policy.sh --apply
```

Both modes export the roster, groups, VLAN pairs, non-ended KOTH games,
enabled backends, lab CIDRs and `VLAN_BANDS` from the running portal
(`docker exec <PORTAL_APP_CONTAINER> python scripts/export_network_slots.py`),
render the policy locally (`scripts/headscale_policy.py`), and diff it
against `headscale policy get`. The export fails, and nothing is applied,
when a roster student or group lacks either VLAN tag or a group has a member
who is not on the roster. With the proxmox backend, both modes also refuse,
before contacting Headscale, while the exported `VLAN_BANDS` differs from the
jumpbox's (`VLAN_BANDS` in `scripts/site.env`, else the default): the policy
would grant networks the jumpbox does not route. The summary counts the ACL
rules added, removed and changed, gives their positions (`acls[N]`) and names
the other sections that differ, without naming any roster login, so it is
safe in a shared log; read the full diff with `--verbose`. Review it. `--apply` then checks the policy
inside the Headscale container (`headscale policy check`), backs up the
current file as `<policy-file>.<YYYYmmddTHHMMSSZ>` (mode 0600), installs the
new one atomically, signals Headscale (`SIGHUP`) to reload it, and reads it
back; only if the read-back differs does it restart the headscale service
once, and it fails if it still differs. Last, it checks the jumpbox over SSH
(`JUMPBOX_SSH`, `tailscale status --json`): every roster device Headscale
knows, and every node holding a `JUMPBOX_TAILNET_STAFF_IPS` address, must be
one of its peers, because a device that is not cannot reach any lab.
Headscale v0.27.1 has reloaded a policy and left the jumpbox with no peers at
all. The script waits up to `JUMPBOX_PEER_WAIT` seconds,
restarts Headscale once if a device is still missing, and fails if one is
missing after that. It reports how many devices are missing; `--verbose` names
them, and their logins. Without the proxmox backend there is no
jumpbox: the check is skipped, and says so (`Proxmox jumpbox peer check
skipped: proxmox backend not enabled`), and `JUMPBOX_SSH` is not needed.

**In file mode `headscale policy get` returns the policy file, not the
policy Headscale has loaded.** A match therefore proves only that the file
Headscale serves is the rendered one; the script says exactly that and never
claims the policy is enforced. When the file already matches, the dry run
reports `nothing to do` and changes nothing, but `--apply` still runs
`headscale policy check` on it and then signals `SIGHUP`, without
reinstalling. That covers an earlier `--apply` that installed
the file and then failed to signal: Headscale would otherwise keep enforcing
the old policy, possibly still with the blanket member rule that gives every
student every lab.

What the policy grants:

- Each roster login `<login>@` reaches its own entry and internal slots, its
  groups' entry slots, and the entry block of **every KOTH game whose status
  is not `ended`** (Proxmox only, since KOTH runs only there). On a cloud
  backend it also reaches its groups' internal slots (below). Only slots
  inside `VLAN_BANDS` are granted. The login's own and groups' blocks may
  connect back to that login's own devices only. KOTH blocks may not connect
  back at all: a box any player has rooted must not reach every player's
  devices.
- **On Proxmox, a group's or KOTH game's internal network is never granted,
  in either direction.** Players reach it only by pivoting through a host
  they hold on the entry network; the jumpbox also drops tailnet traffic to
  and from it (`docs/JUMPBOX.md`, "Lab egress"). **This is not yet enforced
  on the cloud backends or through another VPN:** a group's AWS or GCP
  internal slot is granted to its members as before, each cloud router
  still advertises its whole base, and a VPN outside Headscale (below)
  reaches every slot its routes and security groups admit.
- **The render keeps every section and every `acls` rule of the base file,
  except the blanket rule whose `src` is exactly `["autogroup:member"]`,
  which it cuts down to its `autogroup:self` destinations.** Students keep
  reaching their own other devices; everything else that rule granted is
  removed: `tag:jumpbox`, and any host or range it listed. Keep what must
  stay reachable as explicit rules in `config/headscale-acl.json`: the staff
  rule, and rules for infrastructure nodes, for example one letting the
  portal host's tailnet identity probe KOTH services.
- **Any other base rule whose `src` includes `autogroup:member` or `*` must
  grant only `autogroup:self`** (for example
  `["autogroup:member", "group:x"]`, or `["*"]`, with any other
  destination). Otherwise the render refuses, names the rule, and installs
  nothing: kept, such a rule would give every student the blanket access the
  per-student rules replace.
- **Strict JSON only.** The base file and the live policy are parsed as JSON;
  a HuJSON policy (comments, trailing commas) makes the run fail closed
  before anything is installed.
- **The policy is a snapshot.** Re-run it after every roster import, group
  create, delete or membership change, VLAN reassignment, and KOTH game
  creation or ending, and at term changeover (`scripts/term_changeover.sh`
  runs it as its last stage). Until it is re-run, a new student or group
  member is refused, never let in. `term_changeover.sh`'s dry run renders
  the roster the portal holds before the reseed; its `--apply` renders again
  after it.

The export starts no background work: no KOTH boot recovery and no scorer
beside the live server.

**Roll back** on the Headscale host, from the backup the apply printed. The
backup is mode 0600, so only its contents are restored: they go into a copy
of the live file, which keeps the live file's owner and mode, and that copy
replaces the live file in one rename:

```bash
cd <headscale-dir>
cp -p <host-policy-file> <host-policy-file>.restore
cat <host-policy-file>.<stamp> > <host-policy-file>.restore
docker compose exec -T headscale headscale policy check --file /dev/stdin < <host-policy-file>.restore
mv -f <host-policy-file>.restore <host-policy-file>
docker compose kill -s HUP headscale          # or: docker compose restart headscale
docker compose exec -T headscale headscale policy get
```

The last command must show the restored policy; a single-file bind mount can
need the restart before it does.

## Apply jumpbox VLAN isolation

The policy controls what a student's laptop reaches. Lab machines reaching
other students' labs through the Proxmox jumpbox is a separate path, closed
by `jumpbox_configure.sh --isolate-vlans` (`docs/JUMPBOX.md`, "VLAN
isolation"). It is an operator step on the live jumpbox.

1. **Have console or recovery access** to the jumpbox first.
2. Copy the current `scripts/jumpbox_configure.sh`, `jumpbox_netgen.py`,
   `site_env.sh` and `site.env` to it, then dry-run and apply:

   ```bash
   sudo jumpbox/jumpbox_configure.sh --isolate-vlans                    # dry run
   sudo jumpbox/jumpbox_configure.sh --apply --no-try --isolate-vlans
   ```

   `--no-try` uses `netplan apply` for a netplan change instead of the
   interactive `netplan try`; on a converged jumpbox the run changes only the
   isolation table.
3. **Verify:** from a student device, the student's own lab still answers;
   from a lab VM, a lab VM on another VLAN does not, and
   `sudo nft list table inet jumpbox_vlan_isolation` shows the drop counter
   rising.

`--allow-vlans <list|range>` (for example `--allow-vlans 300-305`) exempts the
listed VLAN tags from the inter-VLAN drop in both directions: an exempt VLAN
may exchange traffic with every lab VLAN. Players reach KOTH boxes over the
tailnet, which isolation never touches, so set it to the KOTH VLAN range only
if KOTH boxes must reach each other across VLANs, or team VLANs must reach
the KOTH VLANs. Re-run with the new range when the KOTH tags change.

**Roll back:**

```bash
sudo systemctl disable --now jumpbox-vlan-isolation.service   # ExecStop deletes the table
sudo rm /etc/nftables.d/jumpbox-vlan-isolation.nft /etc/systemd/system/jumpbox-vlan-isolation.service
sudo systemctl daemon-reload
sudo nft list table inet jumpbox_vlan_isolation               # must fail: no such table
```

## Teardown and incident response

1. **Stop new creates.** Set `enabled: false` on the cloud groups in
   `templates.yaml` and restart. **Keep the backend in `ENABLED_BACKENDS`**
   until its inventory is empty: a record on a disabled backend is kept for
   retry but never destroyed, and the sweeper skips disabled backends, so its
   machines would run and bill unattended.
2. **Let expiry and the reaper run,** or destroy the machines from the admin
   page. Records are retired only on positive absence; deployment networks
   and slot subnets follow their last record.
3. **Query the site inventory** (instances by tag or label; GCP networks by
   the `lp-<site-id>-` name):

   ```bash
   # AWS
   aws ec2 describe-instances --region <aws-region> \
     --filters Name=tag:lab-playground-site,Values=<site-id> \
               Name=tag:lab-playground-kind,Values=instance \
               Name=instance-state-name,Values=pending,running,stopping,stopped
   aws ec2 describe-security-groups --region <aws-region> \
     --filters Name=tag:lab-playground-site,Values=<site-id>
   aws ec2 describe-subnets --region <aws-region> \
     --filters Name=tag:lab-playground-site,Values=<site-id>
   aws ec2 describe-volumes --region <aws-region> \
     --filters Name=tag:lab-playground-site,Values=<site-id>

   # GCP
   gcloud compute instances list --project <gcp-project> \
     --filter='labels.lab-playground-site=<site-id> AND labels.lab-playground-kind=instance'
   gcloud compute firewall-rules list --project <gcp-project> --filter='name ~ ^lp-<site-id>-d-'
   gcloud compute networks subnets list --project <gcp-project> --filter='name ~ ^lp-<site-id>-s-'
   ```

4. **Never delete a resource whose site does not match** `LAB_SITE_ID`, or
   that the portal refused to delete, without finding out why. A mismatched
   tag means another portal, a live run or a person owns it.
5. **Manual cleanup**, only for this site's leftovers and in this order:
   instances (`aws ec2 terminate-instances`, `gcloud compute instances
   delete`), then security groups or firewall rules (`aws ec2
   delete-security-group`, `gcloud compute firewall-rules delete`), then
   subnets (`aws ec2 delete-subnet`, `gcloud compute networks subnets
   delete`). EC2 frees a terminated instance's interface asynchronously, so
   a security group or subnet delete can fail with `DependencyViolation` for
   a few minutes; retry. Leave the router, the router subnet and the
   operator rules in place.
6. **Stop the router** if it is still running (`aws ec2 stop-instances
   --instance-ids <router-instance-id>`, `gcloud compute instances stop
   <gcp-router-name> --zone <gcp-zone>`); the portal stops it by itself
   after the idle minutes.
7. **Prove zero.** Re-run the queries in step 3: every list must be empty
   except the router, and `SELECT backend, COUNT(*) FROM vm_records WHERE
   destroyed = 0 GROUP BY backend` must show no cloud rows. Only then remove
   the backend from `ENABLED_BACKENDS`, change a placement setting, or roll
   the portal back to v1.0.0 (whose code ignores the new columns but cannot
   destroy cloud records).
