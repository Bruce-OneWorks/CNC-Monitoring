# Tools

Helper scripts for checking, testing and maintaining the monitor. You don't need them for daily use: that
is `install.bat`, `demo.bat`, `start.bat`, `doctor.bat`, `setup_pi.bat` and `deploy.bat` in the main folder.

Double-click a script, or run it from a command window in the main folder, e.g. `tools\probe_pi.bat m3`.
Scripts ending in `_pi` work on the Raspberry Pi from this PC (over SSH, with the address in
`pi\pi_settings.local.bat`). The others work on this PC.

## Checking machines (read-only)

| Script | What it does |
|---|---|
| `probe.bat m3` | Tests one machine from your config on this PC: login, and every value it reads. |
| `probe_pi.bat m3` | The same, run on the Pi. The result is also copied to `data\monitor_pi.log`. |
| `probe_ip.bat 192.168.1.45 siemens` | Tests an address that is not in your config yet (control and port optional). |
| `probe_ip_pi.bat 192.168.1.45 siemens` | The same, run on the Pi. |
| `probe_files_pi.bat m3` | Lists the drives and folders the control offers for program transfer. Nothing is sent. |
| `probe_tools_pi.bat m3` | Shows which tool data (tool in the spindle, tool life) the control offers. |
| `probe_alarms_pi.bat m3` | SINUMERIK: finds out where the control sends its alarms over OPC UA. |
| `browse_opcua_pi.bat 192.168.1.45` | Lists everything an OPC UA server offers, for a control whose layout is unknown. |
| `python tools\haas_record.py 192.168.1.60` | Haas NGC: logs Setting 143 and MTConnect side by side while someone works at the control, with what the dashboard would show for each. Log in `data\haas-tests\`. Put a marker in the log by writing a line to `data\haas-tests\mark.txt`; stop it with an empty file `data\haas-tests\stop`. Stop the monitor for this machine first: Setting 143 takes one client at a time. |
| `python tools\haas_scan_macros.py 192.168.1.60 label` | Haas: reads macro variables #1000-#9999 with Q600 into `data\haas-tests\scan-label.json`; `--diff a b` compares two scans (e.g. without and with an alarm). Skips the variables that make the control drop the connection. |

## Raspberry Pi maintenance

| Script | What it does |
|---|---|
| `logs_pi.bat` | Is the monitor running? Shows the last lines of its log and copies the log to `data\`. |
| `rollback_pi.bat` | Goes back to the version from before the last `deploy.bat`. |
| `backup_pi.bat` | Copies the newest nightly database backup from the Pi to `backups\` on this PC. |
| `reset_admin_pi.bat` | Sets a new admin password for the Settings page (when it was forgotten). |
| `mount_share_pi.bat` | Makes a network drive with NC programs (e.g. N:) readable for the monitor on the Pi. |
| `db_stats_pi.bat` | How big the database is and how fast it grows. Also in the dashboard: ⚙ Settings → Storage. |

## Machine-specific setup

| Script | What it does |
|---|---|
| `opcua_rights_pi.bat m3` | SINUMERIK: shows (or adds) the rights of the OPC UA user. |
| `get_plc_files_pi.bat m3` | Copies the HEIDENHAIN PLC message files the dashboard fetched to this PC. |
| `get_plc_map_pi.bat m3` | Copies the HEIDENHAIN PLC compiler map, to find where the PLC keeps a value. |

## History repairs (only when asked for in the release notes or by someone helping you)

| Script | What it does |
|---|---|
| `fix_history_pi.bat` | Merges parts that were split in two by an old version. Safe to run more than once. |
| `clear_alarms_pi.bat m3` | Deletes one machine's alarm history (e.g. after alarms were logged wrongly). |
| `fix_reset_aborts_pi.bat m3` | Marks old cycles of one machine that ended with RESET as aborted. |
