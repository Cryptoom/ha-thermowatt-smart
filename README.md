# Thermowatt Smart for Home Assistant

Control and monitor Wi-Fi water heaters built on Thermowatt's smart
electronics, such as the **Thermann Smart Electric** sold in Australia, from
Home Assistant. The integration uses the same cloud service as the MyThermowatt /
Thermann Control app, so nothing else needs installing: no add-on, no MQTT
broker.

- Set up from the UI (Settings -> Devices & Services); no YAML.
- Your password signs in once and is **never stored**. Home Assistant keeps
  only the session tokens, in `.storage/core.config_entries`, which is plain
  JSON, so treat Home Assistant backups as sensitive.
- Polls gently and backs off when the cloud says no, so it doesn't use up
  the account's daily request quota (see [Polling and rate limits](#polling-and-rate-limits)).
- All requests go over verified HTTPS.

## Installation

### HACS (as a custom repository)
1. In HACS, open the ⋮ menu -> **Custom repositories**
2. Add `https://github.com/m4dm4xcy/ha-thermowatt-smart`, category **Integration**
3. Search for "Thermowatt Smart", install, restart Home Assistant. HACS installs the latest [release](https://github.com/m4dm4xcy/ha-thermowatt-smart/releases) and notifies you of new ones.

### By hand
Copy `custom_components/thermowatt_smart/` into your `config/custom_components/` directory and restart Home Assistant.

## Upgrading from "Thermann Smart" (0.9.x)

Version 0.10.0 renamed the integration to **Thermowatt Smart** (domain
`thermowatt_smart`, repository `ha-thermowatt-smart`), because it works with
any heater on Thermowatt's cloud, not just Thermann's. Home Assistant sees it
as a new integration, so move over once:

1. Settings -> Devices & Services -> Thermann Smart -> the three dots ->
   **Delete**.
2. Remove the old repository from HACS (or delete
   `config/custom_components/thermann/`) and restart Home Assistant.
3. Install Thermowatt Smart as above and set it up again.

The entities normally come back with the same IDs (they follow the heater's
name), so dashboards, automations and the Energy dashboard's history should
carry on. The energy sensor's own total starts again from zero, and settings
under **Configure** go back to their defaults.

## Setup

Go to Settings -> Devices & Services -> Add Integration, pick "Thermowatt
Smart", and sign in with the email and password you use in the app.

The form also has an "App version" field. Leave it alone unless sign-in
fails: the cloud can refuse logins that claim an outdated app, so then set it
to the version shown in your app's settings.

### A separate account for Home Assistant (recommended)

The app can share a heater with another account. Giving Home Assistant its
own account keeps a lockout or rate limit caused by Home Assistant away from
the account you use in the app, and probably gives Home Assistant its own
daily request quota.

1. Create a second account in the app and share the heater with it. Sign in
   with it once and check it can change the mode and temperature.
2. In Home Assistant: Settings -> Devices & Services -> Thermowatt Smart ->
   the three dots -> **Reconfigure**, then sign in with the new account.

Reconfigure keeps everything: entities, names, areas, settings and the
energy total. It refuses an account that doesn't have the heater. You can
also use it to enter a new password for the same account.

If you reconfigure to a different account, the 24 hour request count of the old one stays in the log until it ages out. That is conservative (it can only lock earlier, never later).

## What you get

One device per heater on your account, with:

**Water heater**
- Current and target temperature, with the allowed range read from the heater itself (20-70 °C on a Thermann Smart Electric)
- Operation modes: Off, Eco, Manual, Auto, Holiday (`off`, `eco`, `manual`, `auto`, `holiday` in automations). "Off" is recognised whichever mode the heater was turned off from.
- Target temperature shows what the heater is aiming for **right now**: your setpoint in manual; in auto, the schedule temperature during scheduled hours and the "T comfort auto" temperature outside them
- The temperature control is only offered in **manual** mode. The Thermowatt API sets the temperature through manual mode, so changing it in any other mode would also switch the heater to manual and off its schedule. To change it, switch to manual first. The auto schedule and its temperatures are changed in the app.
- Switching to manual uses the manual setpoint the heater itself reports. If it hasn't reported one, the switch is refused rather than sending a guessed temperature; switch in the app instead or try again after the next update.
- Optional cap under Configure, "Highest manual temperature": Home Assistant then never sends a higher manual setpoint (a cap below the heater's own minimum counts as that minimum). Setting a temperature above it is refused, and switching to manual sends the cap if the heater's own manual setpoint is higher. Leave the field empty for no cap. It only limits what Home Assistant sends: the app and the auto schedule can still use higher temperatures.
- Mode and temperature changes show in Home Assistant as soon as the heater's cloud accepts them; the next poll then shows what the heater actually reports. In eco, auto and holiday the target temperature updates at that poll, because it comes from the heater.
- Attributes: `desired_temperature` (current target), `manual_setpoint`, `scheduled_temperature` (auto, during scheduled hours; called `schedule_comfort_temperature` before 0.9.10), `boost_temperature`, `time_remaining`, `frost_protection_temperature`, `demand_response_status`

**Sensors**
- `Temperature` - current water temperature
- `Energy` - estimated kWh, from heating time x element power (set the element's kW under Configure). Only time between successful polls counts, so after an outage it can under-count but never over-count.
- `Ambient temperature` (diagnostic)
- `Wi-Fi signal` in dBm (diagnostic, disabled by default; enable it in the entity settings)
- `API requests (24 h)` (diagnostic) - requests this integration sent to the Thermowatt cloud in the last 24 hours, split into status polls, token renewals, logins, commands and device-list fetches. Counted locally (costs nothing); the log is kept across restarts (`counting_since`, `full_day`). Compare it with the app's daily-limit warnings.
- `Time remaining` in minutes (diagnostic) - appears to be the heater's estimate of time left to reach the target while heating; 0 when idle

**Binary sensors**
- `Online` (diagnostic, connectivity) - the heater is connected to the Thermowatt cloud; off when the cloud reports it can't find the heater (Wi-Fi down)
- `Heating` - the element is on right now; raw device flags in the `status_flags` attribute
- `Fault` (diagnostic) - on when the heater reports an error code; codes in the attributes
- `Anti-legionella cycle` (diagnostic) - on while the heater runs its sanitation cycle (inferred from another project's observations)
- `High ambient pause` (diagnostic) - heating is paused because it's too hot around the heater; it resumes by itself, so this isn't counted as a fault
- `Boost` - boost is running (the same status bit the app uses)

On Home Assistant 2026.3 and later the integration shows the Thermowatt logo, with a light version for dark themes. The device page also shows the heater and Wi-Fi module firmware versions, and offers **Download diagnostics** for bug reports (email, tokens, serial numbers and names are removed).

Everything comes from one `/status` request per heater per poll; extra entities don't add requests.

## Polling and rate limits

Thermowatt's cloud has an undocumented **daily request quota**, shared with the phone app. Whether it is counted per account or per device is not known (two accounts can see the same heater), so the numbers below are conservative and account-wide. Other projects measured a "Daily request limit exceeded" rejection after about **470 requests in a day**, and repeated rejections at 60 s polling (~1,500 requests a day). This integration:

- Polls `/status` once per heater every **300 s (5 min)** by default: with one heater that is 288 status reads plus about 48 token renewals, roughly **336 requests a day**, which leaves about 64 of the 400 for the app, commands and confirm polls. That is little headroom: if you use the app a lot, raise the interval. Configurable under Configure, **240-3600 s**; a value saved by an older version below 240 s is raised to 240 s, and the Configure form starts at 240 s. Recommended: 300 s or more. If the form shows old text such as "30-3600", refresh the browser page.
- Recognises quota exhaustion however the API reports it: HTTP 429, or the more common HTTP 200 reply `{"success": false, "error": "Daily request limit exceeded"}`. Any other `success: false` reply counts as a failure too, never as a reading or a successful command.
- After the daily quota runs out, checks **once an hour** until it resets (the reset time is unknown), logs a warning and shows a notice under **Settings → Repairs**, which clears itself when readings resume. Other errors back off by doubling up to 15 min, honouring `Retry-After`. Polling returns to normal after the next good reading.
- Doesn't poll right after a command: the cloud still reports the old state for a while, so a poll would show stale values. The change is shown straight away and confirmed by one status read about 20 seconds later (see below).
- Refuses commands while the account is rate limited (nothing is queued or retried later), so they don't spend more of the quota.
- Guards the quota in three steps (see below), counted from the `API requests (24 h)` sensor. The request log is kept across Home Assistant restarts, so a restart does not reset the count. It still doesn't include what the app spends, so this is a guard against runaway automations, not a guarantee.
- If Home Assistant restarts while the account is rate limited, the integration still starts (using the heater list from the last successful start), shows the entities as unavailable and waits for the backoff. It doesn't ask for your password again.
- Never retries a password login on its own. If the session can't be refreshed, polling stops and Home Assistant asks you to re-authenticate. A server error (HTTP 5xx) while refreshing counts as a passing fault instead: polling backs off and tries again, for up to 8 failed refreshes in a row (roughly an hour), and only then asks you to re-authenticate. Until the first successful status poll after a restart there is no such patience, so a dead session can't keep setup retrying.
- Saves the session tokens, so restarting Home Assistant doesn't send a new login.
- Renews the session token shortly **before** it expires (it lasts about 30 minutes), instead of waiting for a request to be rejected. At 300 s polling that's about 340 requests a day instead of about 385. If the token's expiry can't be read, it falls back to renewing after a rejection.
- Does not store your password. If the session can't be refreshed (for example after a long outage), Home Assistant shows a **Re-authenticate** prompt and you enter it again.

### Request quota steps

The count is every request this integration sent in the last 24 hours (status polls, token renewals, logins, commands). Three limits act on it. All three are set under **Configure** (defaults 370, 390, 400; the warning must be below the soft lock, the soft lock must not be above the hard lock, and the hard lock must be at least 100). The three numbers are the same for any number of heaters: they are not multiplied, because it is not known whether the cloud counts per account or per device. Every heater adds its own status polls, so plan the poll interval for them: status polls and token renewals alone should stay below the warning, which means about **600 s or more with two heaters** and **900 s or more with three**. The 24 hour window is rolling (conservative): the cloud may reset its own count at a fixed time instead, so while the count is **at the hard limit** (or the cloud itself refuses requests), one status read of one heater still goes out per hour (never a command) and the log notes if the cloud answers it. A probe costs about **2 requests**, because the token has expired during the hour of pause (token renewal plus the status read; 3 if the renewal only follows a rejection). While locked that adds up to about 48 requests a day, and they count like any other. Below the hard limit, in the last request or two of reserve, nothing is probed, so `off` and `auto` can still go out.

| Level | From (default) | What happens |
|---|---|---|
| warn | 370 | A notice under **Settings → Repairs** and `quota_level: warn` on the `API requests (24 h)` sensor. Nothing is refused. |
| soft lock | 390 | Only the commands `auto` and `off` are still sent. Eco, manual, holiday and temperature changes are refused with a clear error. |
| hard lock | 400 | All commands are refused and status polls pause (the last readings stay visible) until the oldest requests age out of the 24 hour window, then polling resumes by itself. A poll only goes ahead if its status reads (one per heater) plus one possible token renewal still fit under the limit, so the count may overshoot it by 1 to 2 requests, not by a heater's worth. |

The sensor also shows `warn_at`, `soft_lock_at` and `hard_lock_at`. If the defaults don't fit your setup (for example a shorter poll interval), raise them under **Configure**, but keep them below the vendor's limit of roughly 400 to 470 requests a day.

Known gaps: the sign-in requests of the setup dialog (login and heater list, 2 requests) are not counted for a new account, and the app's own requests are not visible. Reconfigure and re-authentication count them when the entry is loaded; an entry that failed to load has no running log to add them to. The requests of a setup that fails and is retried by Home Assistant are saved to the log, so they count too. A redirect, if the cloud ever sent one, would be counted once.

### Mode changes are confirmed later

The heater reports a command with a delay: a few seconds after switching mode, `/status` can still show the previous mode. After a mode or temperature change the new state is shown straight away and held for about **20 seconds**, when the integration reads the status once more (one extra request). Only that reading, and every one after it, is believed. A reading that arrives earlier and still shows the old mode does not flip the display back.

### Heater offline

If the heater loses its Wi-Fi, the cloud answers `/status` with "Water heater not found, check the Wi-Fi connection". The integration treats that as the heater being offline, not as a cloud error: the **Online** binary sensor (diagnostic, connectivity) turns off, the other entities keep their last reading, and polling continues at the normal interval (no backoff). The sensor turns on again with the next reading.

If your account was locked, wait until you can sign in to the app again before re-authenticating. If you see the app's daily-limit warning, raise the poll interval and keep the app closed when you're not using it: it refreshes about every 20 s while open.

## Known limitations

- It needs the internet: when Thermowatt's cloud or your connection is down, Home Assistant can't reach the heater, just like the app.
- Thermowatt doesn't publish this API; the integration does what the app does. If Thermowatt changes it, things can stop working without warning. If sign-in starts failing after an app update, first set the new app version under **Reconfigure**.
- An independent project: not made, supported or endorsed by Thermowatt, Thermann, Rheem or Ariston.

## Credits

This project builds on:

- [waterheater-dev/ha-thermowatt-heater](https://github.com/waterheater-dev/ha-thermowatt-heater) - the original Home Assistant add-on that reverse-engineered the Thermowatt cloud API.
- [MitchellSaunders/ha-thermann](https://github.com/MitchellSaunders/ha-thermann) - the port of that add-on to a native integration, which this repository was forked from.

Since then it has been rewritten from the ground up (version 0.9.11), with rate-limit-safe polling and login handling, no stored password, re-authentication, device-reported limits, fault and diagnostic sensors, and Home Assistant 2026.11 support. Report problems in [this repository's issues](https://github.com/m4dm4xcy/ha-thermowatt-smart/issues), not upstream.

Thermowatt and its logo are trademarks of Thermowatt S.p.A., used only to identify the heaters this integration works with. This is an independent project, not made or endorsed by Thermowatt.

## License

[MIT](LICENSE), for the code and documentation in this repository, which were rewritten for version 0.9.11. The Thermowatt logo in `custom_components/thermowatt_smart/brand/` is Thermowatt's trademark and is not covered by the licence.
