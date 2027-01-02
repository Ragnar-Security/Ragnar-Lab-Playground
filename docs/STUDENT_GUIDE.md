# Student Guide: Lab Playground

This guide explains how to access and manage virtual machines in a Lab Playground deployment.

## Table of Contents
1. [Getting Started: the portal and your VPN](#getting-started-the-portal-and-your-vpn)
2. [Accessing the Jumpbox via SSH](#accessing-the-jumpbox-via-ssh)
3. [Using the Web Portal](#using-the-web-portal)
4. [Creating and Managing VMs](#creating-and-managing-vms)
5. [Troubleshooting](#troubleshooting)

---

## Getting Started: the portal and your VPN

Open the web portal first (see "Using the Web Portal" below for the account).
Its dashboard shows how your site connects students to the labs, and that
decides whether you need anything installed:

- **Tailscale/Headscale** (the common case): the dashboard shows a command
  with your personal pre-auth key. Install Tailscale from
  https://tailscale.com/download (Windows and macOS installers, or
  `curl -fsSL https://tailscale.com/install.sh | sh` on Linux), then run the
  command exactly as shown. It looks like
  `sudo tailscale up --login-server=https://vpn.example.edu --auth-key=<your key> --accept-routes`;
  the login server is your site's, and the flag is omitted when the site uses
  Tailscale's own sign-in. Verify that Tailscale reports `Connected`.
- **Your instructor's own VPN** (AWS Client VPN, a campus VPN, a site-to-site
  link): the dashboard names it and links the instructions. Follow those; do
  not install Tailscale.
- **No VPN**: if you are already on a network your instructor says reaches the
  labs, the dashboard shows no VPN section.

### Verify the connection

Once connected, your computer can reach your lab networks. Labs on the
course's own servers use `10.x.x.x` addresses, and the lab jumpbox routes that
traffic. Labs your instructor runs in a cloud (AWS or Google Cloud) use other
private addresses (by default `172.20.x.x` or `172.21.x.x`). Use the address
the portal shows for your lab.

---

## Accessing the Jumpbox via SSH

Skip this section unless your instructor gave you a jumpbox account. Most
courses do not use jumpbox accounts: connect straight to your VM's IP from
your own computer while Tailscale is connected.

### Your Credentials

- **Username:** The login ID provided by your instructor
- **Initial password:** `<provided-by-instructor>`
- **You may be forced to change this password on first login**

### Step 1: Connect via SSH

**Windows (using PowerShell or Windows Terminal):**
```powershell
ssh <your-username>@jumpbox-name
# Or use the Tailscale IP directly:
ssh <your-username>@100.x.x.x
```

**macOS/Linux (using Terminal):**
```bash
ssh <your-username>@jumpbox-name
# Or use the Tailscale IP directly:
ssh <your-username>@100.x.x.x
```


### Step 2: Change Your Password

On first login, you may be prompted:
```
You are required to change your password immediately (administrator enforced)
Current password: <provided-by-instructor>
New password: [enter your new password]
Retype new password: [enter again]
```

**Password Requirements:**
- At least 8 characters
- Mix of letters, numbers, and symbols recommended
- **Remember this password!**

### Step 3: Verify Access

After logging in, you should see a command prompt:
```
<your-username>@jumpbox:~$
```

---

## Using the Web Portal

The web portal allows you to create and manage VMs through a browser interface.

### Step 1: Access the Portal

1. Open your web browser
2. Navigate to the portal address your instructor gave you (a production portal uses `https://`). If your instructor says the portal is only reachable over the VPN, connect to it first

### Step 2: Create an Account

**First-time users:**
1. Click "Register" on the login page
2. Fill in the registration form:
   - **Login ID:** Your Canvas login ID (the same ID as your jumpbox username, if you have one)
   - **Nine Digit UID:** Your university ID, as in the course roster
   - **Password:** Choose a secure password, at least 8 characters (it can differ from any SSH password)
3. Click "Register"
4. There is no approval step: if your login ID and UID match the roster, the account exists at once and you can log in. If registration says your login ID is not found or the UID does not match, ask your instructor to check the roster entry.

### Step 3: Log In

1. Enter your username
2. Enter your password
3. Click "Login"

You should now see the VM management dashboard.

---

## Creating and Managing VMs

All VM operations happen in the **My Labs** tab, which combines creation, monitoring, extending, and destruction into a single view.

### Creating a New Lab

1. **Open the My Labs tab** on the dashboard.
2. **Select a deployment group** from the dropdown (e.g., "Homework 2 - Active Recon"). You will only see labs your instructor has made available to you.
3. **Click "Create"** to deploy all VMs in that group at once. The portal provisions them in parallel, typically taking 2-5 minutes. A progress indicator will appear.
4. Once complete, your new deployment group appears in the My Labs list with its entry-point IP address.

### Viewing Your Labs

The **My Labs** tab shows all your active deployment groups:
- **Group name** and description
- **Entry-point IP** (the address you use to connect)
- **Time remaining** before automatic expiration
- **Extend** and **Destroy** buttons for each group

Use the entry-point address to connect. Internal VMs within a deployment group communicate with each other automatically; the dashboard can also list their addresses.

### Group labs

If your instructor put you in a student group, the group labs your instructor has made available to you appear in the dropdown: one deployment is shared by the whole group, any member can extend or destroy it, and a group runs one at a time. Students who are in no group do not see group labs.

### Extending Lab Lifetime

If your lab has less than 60 minutes remaining:

1. Find the deployment group in **My Labs**.
2. Click **Extend**.
3. The expiration is pushed forward by the time configured for that lab (shown in the group details).

### Connecting to Your Lab

**Directly over the VPN** (with Tailscale connected):
```bash
ssh <vm-username>@<entry-point-ip>
```

**Via SSH from the Jumpbox** (only if you have a jumpbox account):
```bash
# SSH to jumpbox first
ssh <your-username>@jumpbox-name

# Then SSH to your entry-point VM using the IP shown in My Labs
ssh <vm-username>@<entry-point-ip>
```

**Default VM Credentials:**
- Check the template/lab description for default usernames and passwords.
- Common defaults:
  - Ubuntu: `ubuntu` / password provided in template details
  - Kali: `kali` / password provided in template details
  - Windows: credentials provided in template details

**Example:**
```bash
# Directly, or from the jumpbox
ssh ubuntu@<entry-point-ip>
```

### Connecting with Remote Desktop

When a lab's template is set up for Remote Desktop and the VM has an address, the
Connect column offers an `.rdp` link; use it with the credentials in that lab's
description. Otherwise connect with the address in My Labs, as for any other VM. Save work
outside the VM before it expires; destroying or expiring the lab deletes its
local data.

### Destroying a Lab

**Warning:** This action is permanent and cannot be undone!

1. Make sure you have saved any important data.
2. Find the deployment group in **My Labs**.
3. Click **Destroy**.
4. Confirm the deletion.
5. All VMs in the group and their data will be permanently removed.

---

## Important Notes

### Lab Expiration
- All labs have an expiration countdown shown in the **My Labs** tab
- Labs are **automatically deleted** after expiration
- Check time remaining regularly and use **Extend** if needed
- **Save your work frequently** and back up important data

### Resource Limits
- You can only deploy labs your instructor has assigned to you
- Delete unused labs to free up resources for yourself and others

### Network Access
- VMs are placed on your personal VLAN (in a cloud lab, your personal private subnet). On a site that uses the per-student Headscale policy, other students' VPN devices are not granted a route to it; sites that use another VPN or no VPN rely on that network's own rules, so ask your instructor what protects your lab
- Instructors can reach your VMs for support
- VMs in the same deployment group can communicate with each other
- On a correctly configured site labs have no internet access: the course's own lab router only forwards lab traffic back to the VPN, and cloud-hosted labs have no route out. Everything the lab needs is already installed, and nothing can be downloaded inside it
- In a group lab (see below) your teammates share the lab's networks; on a Proxmox site that uses the Headscale policy, a King of the Hill game's or group's internal network is reachable only from a machine you already hold on its entry network (not enforced on every site)

### Best Practices
1. **Monitor expiration times:** Check the My Labs tab regularly so you don't lose work to automatic deletion
2. **Extend before it is too late:** You can only extend when less than 60 minutes remain
3. **Keep SSH keys secure:** Never share your private keys
4. **Change default passwords:** Always change VM default passwords after first login
5. **Back up important work:** Use git, scp, or other backup methods before your lab expires

---

## Troubleshooting

### Can't Connect to Tailscale

**Problem:** Tailscale won't connect or shows "No coordinator"

**Solution:**
1. Copy the command from the portal's dashboard exactly, including `--login-server` when it is shown.
2. The pre-auth key in it can be revoked or replaced by your instructor (for example at a term changeover); reload the dashboard for the current one.
3. If the dashboard shows another VPN or none, Tailscale is not what your site uses; follow the instructions it gives.

### Can't SSH to Jumpbox

**Problem:** "Connection refused" or "Permission denied"

**Solution:**
1. Verify Tailscale is connected (green checkmark)
2. Check that you are using the correct username.
3. Use the initial password provided by the instructor on first login.
4. Try using the provided VPN address instead of the hostname.
5. Check for typos in username

### Forgot Your Portal Password

**Problem:** You cannot log in to the web portal

**Solution:**
1. Make sure Caps Lock is off
2. Ask your instructor for a one-time reset link; it works once, expires (60 minutes by default) and signs you out everywhere when used. Some sites also allow a self-service reset with your login ID and UID on the login page
3. A reset link replaces the password only; it does not change a jumpbox password

### Can't Access Web Portal

**Problem:** Browser can't reach the portal

**Solution:**
1. Verify Tailscale is connected
2. Use exactly the address your instructor gave you, with its `http://` or `https://`
3. Try the IP address instead of the hostname, if you were given one
4. Clear browser cache and cookies
5. Try a different browser

### Lab Won't Start

**Problem:** Lab creation seems stuck or never completes

**Solution:**
1. Wait 2-5 minutes (multi-VM labs take time to provision). The first cloud lab of a session can take about a minute longer while the cloud router starts
2. Refresh the My Labs tab
3. If the lab appears but entry-point IP shows "N/A", wait another minute for the VM to boot and acquire an IP
4. Contact instructor if the problem persists

### My Labs Says My Lab Cannot Be Reached

**Problem:** A lab card says that its backend is down

**Solution:**
1. Wait if you can. The lab is still there and comes back with its backend
2. If you cannot wait, select the lab under Create New Lab again. If another backend is available, the portal offers a replacement
3. **A replacement is a new, empty lab.** The old lab and any work on it are deleted as soon as its backend is back
4. If the portal asks again although you confirmed, your labs changed in the meantime. Read which lab it names before you confirm
5. You can start one replacement. Another is possible once the replaced lab has been removed

### Can't Connect to Lab VM via SSH

**Problem:** SSH to the entry-point IP address fails

**Solution:**
1. Verify the lab is listed in the My Labs tab with a valid IP
2. Make sure Tailscale (or your instructor's VPN) is connected; you only need the jumpbox if you were given an account on it
3. Use the IP address shown in the My Labs tab
4. Some VMs take 1-2 minutes after creation to accept SSH connections
5. Verify you are using the correct default credentials for that lab

### Lab Accidentally Deleted

**Problem:** I deleted my lab by mistake

**Solution:**
- Unfortunately, deletions are permanent
- Recreate the lab from the My Labs tab (select the same deployment group)
- Restore your work from backups (if you have any)
- **This is why backing up your work is critical!**

### Can't See a Lab

**Problem:** A lab that should be available is not in the dropdown

**Solution:**
1. Your instructor may not have assigned that lab to you yet
2. The lab may be disabled
3. Contact your instructor to check your lab assignments

---

## Getting Help

### Self-Help Resources
1. Re-read this guide carefully
2. Check the troubleshooting section above
3. Ask a classmate if they've experienced similar issues

### Contact Instructor
If you still need help:
1. Include your username
2. Describe what you were trying to do
3. Describe what happened (error messages, screenshots)
4. List what you've already tried

### Office Hours
- Check course syllabus for instructor office hours
- Come prepared with specific questions
- Bring screenshots of errors if applicable

---

## Quick Reference

### Tailscale Login Server

Use the command in the portal's dashboard. A private deployment may use a URL
such as `https://vpn.example.edu`; the flag is omitted when no custom server is
configured.

### SSH to Jumpbox
```bash
ssh <your-username>@<jumpbox-host>
```

### Initial Jumpbox Password

Use the password supplied by your instructor and change it on first login
when prompted.

### Web Portal
```
<portal-address>   (provided by your instructor, https:// on a production portal)
```

### VM Connection (from jumpbox)
```bash
ssh <vm-user>@<vm-ip>
```

---

## Security Reminders

- **Never share your credentials** with other students
- **Never share your SSH keys**
- **Change default VM passwords** immediately
- **Log out** when you're done working
- **Don't run malicious code** or attempt unauthorized access
- **Report security issues** to instructor immediately

Violations of security policies may result in:
- Loss of lab access
- Academic penalties
- Reporting to university administration

---

**Questions?** Contact your course instructor.

Good luck with your labs! 🚀
