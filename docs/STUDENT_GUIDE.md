# Student Guide: Lab Playground

How to use the lab portal: sign in, connect to the labs, launch a lab, work in
it, and remove it.

Your instructor may have turned some things off. If a page in this guide is not
on your screen, your site does not use it.

## Contents

1. [Your account](#your-account)
2. [Finding your way around](#finding-your-way-around)
3. [Connect to the labs](#connect-to-the-labs)
4. [Launch a lab](#launch-a-lab)
5. [Watch your lab start](#watch-your-lab-start)
6. [Use your lab](#use-your-lab)
7. [Keep it, or remove it](#keep-it-or-remove-it)
8. [Group labs](#group-labs)
9. [King of the Hill](#king-of-the-hill)
10. [The jumpbox (only if you have an account on it)](#the-jumpbox-only-if-you-have-an-account-on-it)
11. [When something is wrong](#when-something-is-wrong)
12. [Getting help and staying safe](#getting-help-and-staying-safe)

---

## Your account

Use the portal address that your instructor gave you. A production portal uses
`https://`. If your instructor says the portal is only reachable over the VPN,
connect to the VPN first.

### Create an account (first time only)

1. Press **Create an account**.
2. Enter your **login id**, exactly as it is on the course roster.
3. Enter your **SIS user ID**: your nine digits on the roster.
4. Choose a **password** of at least 8 characters, and type it twice.
5. Press **Create account**. You are signed in.

There is no approval step. If the portal refuses:

- Check your login id and your number.
- Try to sign in. You may already have an account.
- After several wrong tries, wait some minutes.
- If it still refuses, ask your instructor to check the roster entry.

Some sites show a line that starts with **Help:** on these pages. It says whom
to ask.

### Sign in

Enter your login id and password, then press **Sign in**.

### Forgot your password

- Ask your instructor for a reset link. It works once and expires, usually
  after 60 minutes. Using it signs you out everywhere.
- Some sites also show **Forgot password** on the sign-in form. There you reset
  your password yourself with your login id and SIS user ID.

A reset link changes your portal password only. It does not change a jumpbox
password.

---

## Finding your way around

The pages are numbered. A computer shows them at the top, and a phone shows
them at the bottom.

| Page | What it is for |
|---|---|
| **1 launch** | choose a lab and start it |
| **2 my labs** | what is running, and what the portal is doing |
| **3 vpn** | how to connect to your labs |
| **4 koth** | King of the Hill, when your instructor runs a game |

A site without a VPN has no page 3. The other numbers stay the same.

- On a computer, the bar at the bottom shows your login, how many labs run, and
  when the next one ends. It also has **? keys** and **sign out**.
- On a phone, press **menu** for **keys** and **sign out**.

### Keys

You never need the keys. Everything also works with a click or a tap.

| Key | Does |
|---|---|
| `1` to `4` | opens that page |
| `/` | puts the cursor into the filter |
| `Enter` | does the main action of the page |
| `?` | shows the keys |

The keys do nothing while you type in a field. Press `?` and clear **Use these
keys** to switch them off.

---

## Connect to the labs

Your labs have private addresses. Open the **vpn** page before you use them.

**If the page shows Tailscale steps** (the usual case):

1. Install Tailscale on the machine you work with. The page shows the command
   for Linux. For Windows and macOS, download the installer from
   https://tailscale.com/download.
2. Run the command under **Join the network of the labs**. It holds your own
   key. Press **show** to read the key, or **copy** to copy the command with
   the key in it.
3. Check with `tailscale status`. Your machine is in the list.

Your key works like a password. Do not give it to anyone. If the page says your
account has no key, ask your instructor.

**If the page names another VPN** (AWS Client VPN, a campus VPN, a site-to-site
link), follow its instructions. Do not install Tailscale.

**If there is no vpn page**, you are already on a network that reaches the labs.

Labs on the course's own servers use `10.x.x.x` addresses. Labs in a cloud use
other private addresses, by default `172.20.x.x` or `172.21.x.x`. Always use the
address that the portal shows.

---

## Launch a lab

1. Open **launch** (`1`).
2. Pick a lab in the list. Type in **filter labs** to find one.
3. Read the lab: where it runs, how long it lasts, how to log in, and the
   **network** path with its machines.
4. Press **Launch**.

You only see labs that your instructor has made available to you. If a lab has
a Windows desktop, press **how to connect to a desktop** to learn how.

The portal takes you to **my labs**, where you see it start.

If the portal will not launch, it says why above the button. For example,
launches can be paused while a King of the Hill game runs.

---

## Watch your lab start

On **my labs**, each lab has one panel. It shows the **network** path with its
machines, and below it a **terminal** with everything the portal does:

```
11:22  student01 $ launch Pivot Lab
00:02  [ .. ]  create web01 and start it
01:28  [ ok ]  create web01 and start it
```

The line with `$` says who asked for what, and the time of day. The lines below
say what came of it, with the time since then:

| Mark | Meaning |
|---|---|
| `[ .. ]` | The portal has begun with this |
| `[ ok ]` | Done |
| `[fail]` | It did not work; the line says why |
| `[ ?? ]` | The portal does not know yet, or cannot know |
| `[info]` | Something you should know |
| `[wait]` | Your browser has lost the portal; the page tries again by itself |

- New lines are added at the end. Nothing in the terminal changes or disappears,
  so you can always read what has happened. Extending and destroying the lab adds
  to the same terminal.
- The box follows the last line. Scroll up to read, and press **to the end** to go
  back. **copy** copies the whole text.
- You may close the page, reload it, or switch to your phone. The lab keeps
  starting, and the terminal shows the same text there.
- The lab's time begins when the lab is saved. A machine may still be starting
  then.
- Starting takes a few minutes for a lab with several machines. The first cloud
  lab of a session can take about a minute longer.

When the lab is ready, its machines appear below the terminal.

### If it did not start

The panel says **did not start**, and the last lines of the terminal say why.

- **Try again** launches the same lab again, in a new panel.
- **copy report** copies the text of the terminal. Send it to your instructor if
  it fails again.
- **Hide** removes the panel.

### If it says "not confirmed"

The portal does not know yet whether machines were made. This happens when an
answer was lost, or when the portal restarted.

Wait. The portal finds out by itself, and removes what it created. This usually
takes up to 30 minutes, and longer while the lab server does not answer. When
the page knows the earliest time, it shows it. Until then you cannot launch
another lab.

---

## Use your lab

The panel of a running lab on **my labs** shows:

- Its state: **up**, **partly up**, **off** or **unknown**.
- The time left. **ends soon** means less than an hour.
- The **network** path from you to the machines.
- The **terminal** with everything that has happened to the lab.
- A table of machines: **host**, **address** and **start here**.

Some lines tell you more. A lab that says **managed by staff** was started for
you by your instructor. You can use it, but only staff can extend or destroy it.

### Start here

Under **start here**, the portal shows a first command for the machine, if it
has one. Press **copy** and paste it into a terminal. Typical examples:

```bash
ssh <user>@<address>
xfreerdp3 /v:<address> /u:<user>
```

A command can also be a scan that your lab starts with. A web machine has an
**open** button.

`from <host>` under a command means: log in to that host first, because this one
is on the inner network.

When there is no command, the words under **start here** say why:

| Words | Meaning |
|---|---|
| `The address is hidden in this lab.` | Finding the machine is part of the exercise |
| `No login known.` | Read the lab description |
| `No login.` | This machine has no login |

The passwords are never in the portal. Your instructor gives them to you.

### Windows desktops

A desktop machine offers three buttons:

- **open .rdp** downloads a small file. Open it. The address and user name are
  already in it.
- **copy address** copies the address for your Remote Desktop program.
- **how to connect** explains it for Windows, macOS and Linux.

If the connection fails, check the VPN first, then the address.

### Save your work

**Everything in a lab is deleted when its time is up.** Copy your notes and
files to your own computer while it runs. With the .rdp file, the drives of your
computer appear in the Windows desktop under `\\tsclient\`.

Labs have no internet access on a correctly configured site. Everything you need
is already installed. Nothing can be downloaded inside a lab.

---

## Keep it, or remove it

### Extend

In the last hour, **Extend** becomes possible. It adds the time set for that lab.
The lab page said how much before you launched it.

### Destroy

1. Save your work.
2. Press **Destroy** on the lab.
3. Read the question and confirm.

The machines and everything on them are deleted. This cannot be undone. The
terminal shows each step while the portal removes them. Afterwards the panel says
**destroyed** and stays for a day, or until you press **Hide** or launch again.

If a step says the portal could not confirm that the lab is gone, it is still
listed. Try **Destroy** again later, or tell your instructor.

Destroy labs you no longer need. That frees capacity for others.

---

## Group labs

If your instructor put you in a group, group labs show on **launch**. One lab is
shared by the whole group:

- Any member can launch, extend or destroy it. A group lab marked **managed by
  staff** is different: you can use it, but only staff can change it.
- A group runs one such lab at a time.
- Everyone in the group can reach it.
- In a group lab on a Proxmox site with the Headscale policy, the inner network
  is reachable only from a machine you already hold on the outer network.

If you are in no group, you do not see group labs.

---

## King of the Hill

A King of the Hill game is a contest: teams take and keep machines. Open **koth**
(`4`).

- The map shows the networks from the outside to the inside, and which team
  holds each host.
- **Your team** has your token, and the command that claims a host with it.
  Keep the token secret.
- Enter a flag under **submit a flag**.
- The page says **live** while it gets news. If it says **reconnecting**, wait
  a moment.

Your instructor decides what you see. The scoreboard or the hosts may be hidden
until the end.

---

## The jumpbox (only if you have an account on it)

Most courses do not use jumpbox accounts. Connect straight to your lab from your
own computer. Use this section only if your instructor gave you an account.

1. Connect to the VPN.
2. Sign in to the jumpbox:
   ```bash
   ssh <your-username>@<jumpbox-host>
   ```
   Your instructor gives you the host name and the first password. You may be
   asked to change the password at once. Use at least 8 characters.
3. From the jumpbox, connect to your lab with the address from **my labs**:
   ```bash
   ssh <vm-user>@<vm-address>
   ```

---

## When something is wrong

### What the colored words mean

The portal is careful to say what it knows:

| Word | Color | Meaning | What to do |
|---|---|---|---|
| `error` | red | The portal refused, or something failed | Read the sentence |
| `connection` | amber | No answer came. What you asked for may still have happened | Wait. The page keeps checking. It does not send it again |
| `note` | amber | The portal answers again but cannot show what happened | Read what it suggests |

When the portal does not answer, the page keeps the last list and shows when it
was last seen. Nothing is lost. Nothing is sent twice.

### "The portal has just started"

Right after a restart, launching and destroying are refused for a short moment.
Try again in a minute. You can sign in and read pages meanwhile.

### Tailscale will not connect

1. Copy the command from the **vpn** page exactly, including `--login-server`.
2. Your instructor can replace your key, for example between terms. Reload the
   page for the current one.
3. If the page names another VPN or no VPN page exists, Tailscale is not what
   your site uses.

### I cannot reach my lab

1. Check on **my labs** that the lab is **up** and shows an address.
2. Check that the VPN is connected. You only need the jumpbox if you have an
   account on it.
3. Use the address the page shows, not one from earlier. A lab you launch again
   can have a new one.
4. A machine may need a minute or two after it starts before it accepts logins.
5. Check the user name and password for that lab.

### The lab card says its place cannot be reached

The lab is still there and comes back with its place. If you cannot wait,
launch the same lab again. If another place is available, the portal offers a
replacement.

**A replacement is a new, empty lab.** The old one and your work in it are
deleted when its place is back. You can start one replacement. If the portal
asks again, your labs changed in between. Read which lab it names.

### I destroyed my lab by mistake

It cannot be restored. Launch it again and use your backups.

### A lab is not in the list

Your instructor may not have assigned it to you yet, or it is turned off.

### I cannot open the portal

1. Check the VPN.
2. Use the exact address your instructor gave you, with `http://` or `https://`.
3. Reload, or try another browser. The pages need JavaScript.

---

## Getting help and staying safe

Ask your instructor. Say:

1. your login id,
2. what you tried to do,
3. what happened, and the report from **copy report** if there is one.

Security rules:

- Never share your password, your VPN key, your team token or your SSH keys.
- Change default passwords on your lab machines.
- Sign out when you are done.
- Only attack the machines that your exercise gives you.
- Report security problems to your instructor.

Breaking these rules can cost you your lab access.
