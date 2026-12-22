# How to set up

From a download to a screen in the shop that shows every machine – step by step. No programming needed.
Count on about an hour for the PC part, plus the time to check the options on your machines.

[← Back to the overview](../README.md) · [User manual](MANUAL.md) · [Technical reference](TECHNICAL.md)

**On this page**
1. [What you need](#1-what-you-need)
2. [Check your machines](#2-check-your-machines)
3. [Install on a Windows PC](#3-install-on-a-windows-pc)
4. [Try the demo](#4-try-the-demo)
5. [Start the monitor and set an admin password](#5-start-the-monitor-and-set-an-admin-password)
6. [Add your machines](#6-add-your-machines)
7. [Check that everything works](#7-check-that-everything-works)
8. [Show it on a screen in the shop](#8-show-it-on-a-screen-in-the-shop)
9. [Keep it running: start with Windows, or a Raspberry Pi](#9-keep-it-running)
10. [E-mail when a machine needs someone](#10-e-mail-when-a-machine-needs-someone)
11. [Updates](#11-updates)
12. [When something doesn't work](#12-when-something-doesnt-work)

---

## 1. What you need

- [ ] **A computer that is always on** in the shop network. To start: any Windows PC. For good: a
      Raspberry Pi 4 (see [step 9](#9-keep-it-running)).
- [ ] **Machines on the network**, each with a fixed IP address. Write the addresses down – the machine's
      network screen or your IT person knows them.
- [ ] **The right option on each control** – see the next step. Most machines from the last 15 years have it,
      sometimes it has to be switched on.
- [ ] **Admin rights on the PC** for the installation (only once).

The monitor needs no internet connection to run. Only the installation downloads Python and a few packages.

## 2. Check your machines

The monitor talks to the control over the network, in the control's own language. Check per machine:

| Control | What to check on the machine | Ask your machine builder for |
|---|---|---|
| **FANUC** | A network cable in the control's Ethernet port (embedded Ethernet), FOCAS2 on port 8193. | "FOCAS2 over Ethernet" – usually standard. |
| **SIEMENS SINUMERIK** | The **OPC UA** option, switched on, and a user with read rights. | The OPC UA licence (*Access MyMachine / OPC UA*). |
| **HEIDENHAIN** | The **DNC option (#18)**. The LSV2 port 19000 must be reachable. | Option 18, "HEIDENHAIN DNC". |
| **DMG MORI** (CELOS, IoTconnector) | The **Machine Data Connector (MDC)**. | The MDC / IoTconnector. |
| **Haas NGC** (from about 2017) | *Settings > Network > MTConnect* on. | Nothing – it's built in. |
| **Haas classic** (before NGC) | Setting 143 (Machine Data Collection) on. | Nothing, but a serial to Ethernet converter if it has no network. |
| **Other** (Okuma, Mazak, …) | An MTConnect agent. | MTConnect. |

**FANUC and Windows:** on Windows the monitor needs FANUC's FOCAS2 library (*Fwlib32.dll* and friends, FANUC
part number A02B-0207-K737), from FANUC or your machine builder. Put the files in the `FOCAS` folder. On a
Raspberry Pi nothing is needed: FANUC's Linux library for the Pi is included.

> **Safety.** The monitor only reads. Still: connect a new kind of control for the first time while the machine
> is idle and someone is at it.

## 3. Install on a Windows PC

1. **Download.** Go to [Releases](https://github.com/LAUWIJ/CNC-Monitoring/releases), click *Source code (zip)* under the newest version and
   unzip it to a folder that stays, for example `C:\CNC-Monitoring`.
   *Using Git or GitHub Desktop? Clone the repository instead – then updates are one click.*
2. **Double-click `install.bat`.** It checks for Python (and offers to install it), sets up everything the
   monitor needs in its own folder (`.venv`), runs a check, and asks:
   - *Start the monitor automatically when you log on?* – say **No** for now; you can add it later.
   - *Start the monitor now?* – say **No** for now as well.

   Running `install.bat` again is always safe – for example after an update.

The main folder now holds the six scripts you'll use:

| Script | What it does |
|---|---|
| `install.bat` | Installs or repairs the monitor on this PC. |
| `demo.bat` | Shows the dashboard with simulated machines – to try it out. |
| `start.bat` | Starts the monitor. Close its window to stop it. |
| `doctor.bat` | Checks the installation and whether every machine answers. Changes nothing. |
| `setup_pi.bat` | Installs the monitor on a Raspberry Pi (once). |
| `deploy.bat` | Sends the current version and settings to the Raspberry Pi. |

Everything else is in [`tools`](../tools/README.md) – you only need those when something has to be checked.

## 4. Try the demo

See what you'll get, before connecting anything:

Double-click **`demo.bat`**. After a few seconds the dashboard opens in your browser
(http://localhost:8080), with simulated machines and two days of history. Click around – the [User manual](MANUAL.md) explains
everything on the screen. Close the black window to stop the demo.

## 5. Start the monitor and set an admin password

1. Double-click **`start.bat`**. A black window opens; leave it open (minimise it).
   If Windows asks whether Python may use the network, choose **Allow** for private networks – otherwise
   other PCs and screens can't open the dashboard.
2. Open **http://localhost:8080** and click **⚙ Settings** at the top right.
3. Choose an **admin password**. Everyone who adds or changes machines needs it; just looking at the dashboard
   needs no password.

<img src="images/settings-password.png" alt="Choosing the admin password" width="600">

Forgot it later? Run `tools\reset_admin_pi.bat` (Raspberry Pi), or `python run.py --set-admin-password` on the
monitor itself.

## 6. Add your machines

In **⚙ Settings** → **Machines** click **+ Add machine** and fill in:

| Field | What to enter |
|---|---|
| **ID** | A short, fixed code, for example `m1` or `lathe1`. The history is stored under it, so never change it later. |
| **Control** | The kind of control (FANUC, SINUMERIK, HEIDENHAIN, MTConnect, DMG MORI MDC, Haas). |
| **Name** | What everybody calls the machine. You can change it any time. |
| **IP address** | The machine's address from step 1. |
| **Port** | Leave empty: the control's usual port is used. |

<img src="images/add-machine.png" alt="The Add machine form" width="700">

Below that are options per control. You can leave them as they are and come back later – for example to mark
a robot loading program as *waiting for robot* (see the [User manual](MANUAL.md#waiting-for-a-robot-or-an-operator)).

Click **Test connection**: the monitor tries to reach the machine with these values and tells you whether it worked. Then
click **Save**. Only this machine (re)connects; the others keep running. Repeat for every machine.

**Save** stores all your changes in Settings at once, so you can also fill in several machines or pages first. An orange dot
shows what isn't saved yet. **Cancel** closes Settings without saving.

<img src="images/settings.png" alt="The list of machines in Settings" width="700">

The settings are saved in `config.toml` in the monitor's folder (a previous version is kept in
`data\config_backup`). That file holds your IP addresses and logins: keep it to yourself.

## 7. Check that everything works

Double-click **`doctor.bat`**. It checks the installation, the settings and whether every machine answers –
and tells you what to fix. It changes nothing.

On the dashboard each machine now shows its status. A machine that stays grey (*Offline*):

- Is the machine switched on, and is the IP address right? Try `ping 192.168.1.21` in a command window.
- Is the option from step 2 present and switched on?
- `tools\probe.bat m1` tests one machine and shows every value it gets, or the error. The result is also in
  `data\monitor.log`.

## 8. Show it on a screen in the shop

Any device with a browser in the shop network can show the dashboard – a TV with a small PC or Chromebox,
an office PC, a tablet, a phone:

1. Find the address of the computer that runs the monitor: in a command window type `ipconfig` and look for
   *IPv4 Address*, for example `192.168.1.100`.
2. On the screen, open **http://192.168.1.100:8080** (your address) and press **F11** for full screen.

Useful addresses to bookmark:

| Address | Shows |
|---|---|
| `http://192.168.1.100:8080` | All machines, today. |
| `…:8080/?machine=m1` | One machine, with its programs and details. |
| `…:8080/?period=last-7d` | The last 7 days (every period you pick in the dashboard is in the address). |
| `…:8080/?q=PART123` | Everything ever made with *PART123* in the program name. |

The dashboard follows the light or dark setting of the device.

## 9. Keep it running

The monitor only records while it runs. Choose one of these:

### Option A – start with Windows (simple)

Run `install.bat` again and answer **Yes** to *Start the monitor automatically when you log on*. The PC must
stay on and logged in. (Remove it again with `install.bat --remove-autostart`.)

### Option B – a Raspberry Pi (recommended)

A Raspberry Pi is small, quiet, uses about 5 watts and starts the monitor by itself after a power cut. The PC
stays the place where you change things; the Pi runs them.

**What to buy:** a Raspberry Pi 4 (2 GB is plenty), its official power supply, a case, and a USB SSD or a good
microSD card (32 GB or more), plus a network cable.

1. **Prepare the card** with [Raspberry Pi Imager](https://www.raspberrypi.com/software/):
   - Device: *Raspberry Pi 4*. Operating system: *Raspberry Pi OS (other)* → **Raspberry Pi OS Lite (32-bit)**.
     It has to be **32-bit**: FANUC's library for the Pi only exists in 32-bit.
   - In the settings (*Edit settings*): a host name, a user name and password, and **SSH on**.
2. **Connect the Pi** to the network with the cable and switch it on. Find its IP address (in your router, or
   ask IT) and preferably give it a fixed address.
3. **Tell the PC where the Pi is.** In the `pi` folder, create a text file **`pi_settings.local.bat`** with:
   ```
   @echo off
   set PI=your-user@192.168.1.100
   ```
   (your user name and the Pi's address). This file is yours only; it is never shared.
4. **Double-click `setup_pi.bat`.** It asks the Pi's password once (after that it uses a key), copies the
   monitor, installs it as a service that starts on boot, and sets up a nightly backup of the history. If the
   PC already has history, it offers to take it along.
5. **Stop the monitor on the PC** (close `start.bat`, remove the autostart). Only one monitor may talk to the
   machines at a time.
6. Open **http://(the Pi's address):8080**.

From now on: change machines in the dashboard as before. After an update of the software, run
**`deploy.bat`** – it sends the new version to the Pi and restarts it, and keeps settings you changed in the
dashboard. Went something wrong? `tools\rollback_pi.bat` goes back to the previous version.

Handy for the Pi (all in [`tools`](../tools/README.md)): `logs_pi.bat` (is it running?), `backup_pi.bat`
(copy the newest backup to the PC), `mount_share_pi.bat` (make the program folder on your server readable).

## 10. E-mail when a machine needs someone

In **⚙ Settings** → **E-mail notifications**:

<img src="images/email-settings.png" alt="E-mail notification settings" width="700">

1. Tick **E-mail on**, fill in the sender (an address in your own domain) and the recipients.
2. Choose **when**: always, only outside working hours (for example the night shift and weekend) or only
   during them.
3. Leave the rest as it is to start: every new alarm is mailed (except door open), and waiting longer than
   10 minutes or being offline longer than 30 minutes.
4. Click **Send test e-mail**, then **Save**.

The **mail server** is set for Microsoft 365 *direct send* by default: no account needed, it works from your
building's own internet connection and delivers to addresses in your own domain. Another mail server (with a
login) can be filled in under *Mail server*. What each option does: [User manual](MANUAL.md#e-mail-notifications).

## 11. Updates

1. Download the new version from [Releases](https://github.com/LAUWIJ/CNC-Monitoring/releases) and unzip it **over** your folder (or *Pull* in
   GitHub Desktop). Your `config.toml`, history (`data`) and FOCAS files are not in the download, so they are
   never overwritten.
2. Run `install.bat` (it updates the packages when needed).
3. Restart `start.bat` – or, with a Raspberry Pi, run `deploy.bat`.

Read the release notes: sometimes they ask for a one-time step, such as a repair script from `tools`.

## 12. When something doesn't work

| What you see | What to do |
|---|---|
| The page doesn't open on another PC or screen | Is `start.bat` running? Allow Python in the Windows firewall (private network). Check the address and `:8080`. |
| A machine stays *Offline* | Check the IP address, `ping` it, check the option from [step 2](#2-check-your-machines). Run `tools\probe.bat <id>`. |
| FANUC on Windows: *no FANUC library* | Put FANUC's FOCAS2 DLLs in the `FOCAS` folder (see `FOCAS\README.txt`). |
| SINUMERIK: login refused or no values | The OPC UA user needs read rights; check with `tools\opcua_rights_pi.bat <id>`. |
| HEIDENHAIN connects but shows little | The DNC option (#18) is missing or not switched on. |
| The numbers of the parts don't add up | FANUC counts on the part counter (macro #3901) – it must count on M30 (parameters 6700/6710). See the [Technical reference](TECHNICAL.md#how-startend-is-detected-sub-programs-and-m-code-macros). |
| Port 8080 is already used | Change `port` under `[server]` in `config.toml`, then restart. |
| Anything else | Run `doctor.bat`, then open an [issue](https://github.com/LAUWIJ/CNC-Monitoring/issues) with what it says. |
