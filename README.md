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
- The temperature control is only offered in **manual** mode. The Thermowatt API sets the temperature through manual mode, so changing it in any other mode would also switch the heater to manual and off its schedule. To change it, switch to manual first. The weekly plan is changed with the `thermowatt_smart.set_schedule` service (see below) or in the app.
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
- `Schedule` - the heating windows of today (for example `06:00-10:00, 18:00-24:00`), with every weekday as an attribute (`monday` to `sunday`), the hold temperature (`base_temperature`), the comfort temperature, `read_at`, `stale` and `confirmed`. It stays unavailable until the plan has been read once.
- `Time remaining` in minutes (diagnostic) - appears to be the heater's estimate of time left to reach the target while heating; 0 when idle

**Binary sensors**
- `Online` (diagnostic, connectivity) - the heater is connected to the Thermowatt cloud; off when the cloud reports it can't find the heater (Wi-Fi down)
- `Heating` - the element is on right now; raw device flags in the `status_flags` attribute
- `Fault` (diagnostic) - on when the heater reports an error code; codes in the attributes
- `Anti-legionella cycle` (diagnostic) - on while the heater runs its sanitation cycle (inferred from another project's observations)
- `High ambient pause` (diagnostic) - heating is paused because it's too hot around the heater; it resumes by itself, so this isn't counted as a fault
- `Boost` - boost is running (the same status bit the app uses)

On Home Assistant 2026.3 and later the integration shows the Thermowatt logo, with a light version for dark themes. The device page also shows the heater and Wi-Fi module firmware versions, and offers **Download diagnostics** for bug reports (email, tokens, serial numbers and names are removed).

Everything but the weekly plan comes from one `/status` request per heater per poll; extra entities don't add requests. The weekly plan is read once at start, again after every change and then every 6 hours (every 30 minutes while it could not be read; a plan the heater keeps returning in an invalid form is asked for after 30 minutes, 1 h, 2 h and so on, at most every 6 h), about 4 requests a day, all counted in the `API requests (24 h)` sensor.

## Weekly schedule and holiday

The heater's weekly plan has one temperature for every full hour of every weekday, so windows are whole hours (`06:00-10:00`, not `06:30-10:00`). Hours outside every window hold the plan's base temperature ("T comfort"). The plan's days are `DayPrg_0` to `DayPrg_6`; **assumption, not yet verified in the app: `DayPrg_0` is Monday and `DayPrg_6` is Sunday** (the order the cloud uses for Time_prg). Until that is checked against the app, compare the `Schedule` sensor's weekdays with the app once before relying on a window.

**`thermowatt_smart.set_schedule`** - give the weekdays to change (`monday` to `sunday`) as windows, for example `06:00-10:00, 18:00-24:00` or a list of such strings. `none` clears a weekday. Weekdays you leave out keep what the heater has. Optional `window_temperature` (whole degrees, 20-70, default: the highest temperature already in the plan) and `tcomfort` (the base temperature, whole degrees, 20-70; 55.5 is refused, not cut to 55). The service reads the plan first, changes only what you gave, checks the whole plan and writes it, then reads it back about 20 seconds later. `confirmed` on the `Schedule` sensor is **false from the write until a read returns the written plan** (the cloud may still show the old plan a few seconds after a write). The written plan is saved with the request log; after a Home Assistant restart or reload the first plan read at start is compared with it and sets `confirmed`, and it is forgotten once a read has shown it. It costs 2 requests (3 with `tcomfort`) plus the read-back. Safety:

- A plan is only written if all 7 days are exactly 24 whole hours (48 digits). A plan that reads back empty or incomplete is never written over, and nothing is sent if your input is invalid.
- It counts as a command: refused at the soft and the hard request lock, and also when there isn't room left below the soft lock to finish all its requests. It is also a write command for the command spacing (see "Command spacing" below): inside the spacing it is **held back** like the other write commands and written when the spacing ends (see "Command spacing" below). Everything that can be checked at the call is checked at the call: invalid input, the quota guard and the rate limit, and the plan rules (for example `tcomfort` at or above the heating level, a `window_temperature` that would not be used, or a plan with frost hours), the latter against the plan last read; the error names it ("checked against the plan read at 14:48", local time). If no plan has been read yet, the plan rules are only checked when the held plan is sent, and a refusal then drops it with a notice under **Settings → Repairs**.
- `tcomfort` is changed the way the app does it: first the new value, then the plan is rewritten with the hours that held the old value moved to the new one. The plan is built and checked before the first request, so an invalid plan never leaves a changed `tcomfort` behind. If the plan write fails after `tcomfort` went out, the `Schedule` sensor is marked stale and the plan is read again after 3 minutes. That read only clears the flag if the plan shows the new hold; if it still shows the old one, the sensor stays stale with the hint "Hold temperature set to 45 °C, plan still at 30 °C, run the change again".
- `tcomfort` must stay below the heating level of the windows: a hold at or above them would turn the plan upside down and is refused, unless the same call gives a higher `window_temperature` (the windows then move up to it).
- A plan with frost hours (an hour below the heater's minimum temperature from its status, 20 °C if unknown) is read and shown but never written: the service stops right after reading it and asks you to change the plan in the Thermowatt app first, because the hold temperature would otherwise be taken from the frost hours and written over the whole plan. The `Schedule` sensor shows `editable: false` and an `edit_note` for such a plan and its hold temperature ignores the frost hours.
- `window_temperature` is refused when the call would not use it (no weekdays and no `tcomfort` that reaches the heating level of the plan).
- Changes and plan reads of one heater run one after the other, so two service calls at the same time both take effect.
- Not supported: half hours, a window that crosses midnight (write two days instead), several different temperatures within one service call (change `window_temperature` per call).

**`thermowatt_smart.set_holiday`** - holiday mode until an end date (`end`, after today and at most 60 days ahead; a date and time with a time zone is converted to Home Assistant's time zone before the date is taken). The heater returns to its schedule by itself; choosing Auto ends it early. While it lasts, the water heater has a `holiday_until` attribute. Choosing the Holiday mode in the mode picker uses a default length (14 days, **Configure**, "Holiday length", 1-60 days). Refused at the soft and the hard request lock.

## Polling and rate limits

Thermowatt's cloud has an undocumented **daily request quota**, shared with the phone app. Thermowatt support indicated the limit is per device (serial), so it is shared with the vendor's own phone apps, whose requests this integration cannot see. Other projects measured a "Daily request limit exceeded" rejection after about **470 requests in a day**, and repeated rejections at 60 s polling (~1,500 requests a day). This integration:

- Polls `/status` once per heater every **600 s (10 min)** by default, and never faster: Thermowatt support (11.12.2026) wrote that reading more often than every 10 minutes is not justified and that excessive requests may be restricted. With one heater that is 144 status reads a day plus token renewals and the plan reads, roughly **150 to 160 requests a day** (estimate). Configurable under Configure, **600-3600 s**. A value saved by an older version below 600 s is raised to 600 s when the entry loads (one line at info level in the log, no warning) and the Configure form starts at 600 s. If the form shows old text, refresh the browser page.
- Recognises quota exhaustion however the API reports it: HTTP 429, or the more common HTTP 200 reply `{"success": false, "error": "Daily request limit exceeded"}`. Any other `success: false` reply counts as a failure too, never as a reading or a successful command.
- After the daily quota runs out, checks **once an hour** until it resets (the reset time is unknown), logs a warning and shows a notice under **Settings → Repairs**, which clears itself when readings resume. Other errors back off by doubling up to 15 min, honouring `Retry-After`. Polling returns to normal after the next good reading.
- Doesn't poll right after a command: the cloud still reports the old state for a while, so a poll would show stale values. The change is shown straight away and confirmed by one status read about 20 seconds later (see below).
- Refuses commands while the account is rate limited (nothing is queued or retried later), so they don't spend more of the quota.
- Guards the quota in three steps (see below), counted from the `API requests (24 h)` sensor. The request log is kept across Home Assistant restarts, so a restart does not reset the count. It still doesn't include what the app spends, so this is a guard against runaway automations, not a guarantee.
- If Home Assistant restarts while the account is rate limited, the integration still starts (using the heater list from the last successful start), shows the entities as unavailable and waits for the backoff. It doesn't ask for your password again.
- Never retries a password login on its own. If the session can't be refreshed, polling stops and Home Assistant asks you to re-authenticate. A server error (HTTP 5xx) while refreshing counts as a passing fault instead: polling backs off and tries again, for up to 8 failed refreshes in a row (roughly an hour), and only then asks you to re-authenticate. Until the first successful status poll after a restart there is no such patience, so a dead session can't keep setup retrying.
- Saves the session tokens, so restarting Home Assistant doesn't send a new login.
- Renews the session token shortly **before** it expires (it lasts about 30 minutes), instead of waiting for a request to be rejected. If the token's expiry can't be read, it falls back to renewing after a rejection.
- Does not store your password. If the session can't be refreshed (for example after a long outage), Home Assistant shows a **Re-authenticate** prompt and you enter it again.

### No fast polling (the adaptive polling option is gone)

Earlier versions had an "Adaptive polling" option that polled every 180 s inside a comfort window and every 60 s for five minutes after a command. That is against what Thermowatt asked for (no status read more often than every 10 minutes), so **no scheduled poll is ever faster than the configured interval, and no command speeds it up**. Exceptions are the reads that follow an explicit action: setting up or reloading the integration (after saving the options or signing in again) reads the heaters once, and `homeassistant.update_entity` triggers a read on request. The option key `adaptive_poll` may still be stored in an old entry; it is ignored (the switch is removed from the form and the next save drops it). After a command or a schedule write there is still exactly one confirm read about 20 seconds later; it does not start any faster polling.

### Command spacing (switching events)

Thermowatt support also asked that the heating element is not switched more than once every 30 minutes. Per heater (serial), write commands (operation mode, temperature, holiday mode and `set_holiday`, `set_schedule`) are therefore grouped into **switching events**:

- The first write command, when no event is open, goes out at once and opens an event.
- Further write commands **within 2 minutes** of the event's start belong to the same event and also go out at once. An automation that sets mode "manual" and temperature 65 two seconds apart, or temperature and mode "auto" two seconds apart, works as before.
- A write command after those 2 minutes but before the spacing (default **30 minutes** since the event started) has passed is **not refused but held**, and sent by itself when the spacing ends. Held commands are latest-wins per kind (a later mode request replaces an earlier held mode request; kinds are mode, setpoint, holiday and schedule; `set_schedule` calls are merged instead, see below), and they all go out together as one new event. The water heater shows the requested state meanwhile and has the attributes `deferred_commands` (the kinds held, a list) and `deferred_until` (ISO time, or none).
- Held commands pass the quota guard again when they are sent. **A held command that cannot be sent is dropped, not retried:** the quota guard may refuse it, the cloud may refuse it or be locked, the request may fail, or the integration is unloaded or reloaded first. The display is then put back to what the heater last reported (also the manual setpoint that was remembered), a warning naming the dropped kinds is logged (also on unload) and a notice under **Settings → Repairs** appears. The heater itself was not changed, so check it and set it again if you still want the change. One exception: if part of a command may have reached the heater (a hold temperature went out and then writing the plan failed, or the cloud did not answer clearly), the notice says that the heater may have been changed, and the spacing stays in force.
- A command that arrives while a held batch is being sent waits behind it and goes out right after it, in the same event and in request order, so the last request of the user is the last one the heater sees.
- **Held commands are not saved: unloading the integration, reloading it (for example after saving the options) or restarting Home Assistant drops them.** The start of the last event is saved with the request log, so a restart does not reset the spacing.
- `set_schedule` is held too (kind `schedule`, shown in `deferred_commands`). Several calls held in the same spacing are **merged into one plan write** when it ends: the calls are applied one after another in the order they were made to the plan read at that moment, so a weekday given again replaces the windows given for it earlier and weekdays no call gave stay as the heater has them (also what was changed in the app meanwhile). `window_temperature` belongs to the weekdays of its own call and is not carried to the others, but a later call without one uses the plan's highest level as it is by then, so a level raised by an earlier call (say Monday with 65 in a plan that tops out at 60) is the level of the later calls too, and the last `tcomfort` given is the hold temperature that is sent, once. The plan is read once and written once, then confirmed by the usual read about 20 seconds later (`confirmed` on the `Schedule` sensor). While a plan is held, the `Schedule` sensor shows `confirmed: false` and `pending: true` (otherwise `pending` is false): what it shows is the plan the heater still has, and the held change is not on it yet. Both are updated when the plan is held and again when it was sent or dropped. The same limits apply as for the other held commands: it is dropped, with a warning and a notice under **Settings → Repairs**, if it cannot be sent when the spacing ends (quota guard, rate limit, cloud error, or the plan read then refuses it), and it is lost on unload, reload or restart. If the plan already shows what the held calls ask for, nothing is written.

The spacing is an option under **Configure**, "Spacing between switching events (minutes)": 10 to 60, default 30 (entries without the option use 30). A change applies to the next command.

### Request quota steps

The count is every request this integration sent in the last 24 hours (status polls, token renewals, logins, commands). Three limits act on it. All three are set under **Configure** (defaults 200, 230, 250; the warning must be below the soft lock, the soft lock must not be above the hard lock, and the hard lock must be at least 100). The three numbers are the same for any number of heaters: they are not multiplied, because it is not known whether the cloud counts per account or per device. Every heater adds its own status polls, so plan the poll interval for them: status polls and token renewals alone should stay below the warning, which means about **600 s or more with two heaters** and **900 s or more with three**. The 24 hour window is rolling (conservative): the cloud may reset its own count at a fixed time instead, so while the count is **at the hard limit** (or the cloud itself refuses requests), one status read still goes out per hour (of one heater while the count is at the hard limit, of every heater after a refusal by the cloud) (never a command) and the log notes if the cloud answers it. A probe costs about **2 requests**, because the token has expired during the hour of pause (token renewal plus the status read; 3 if the renewal only follows a rejection). While locked that adds up to about 48 requests a day, and they count like any other. Below the hard limit, in the last request or two of reserve, nothing is probed, so `off` and `auto` can still go out.

| Level | From (default) | What happens |
|---|---|---|
| warn | 200 | A notice under **Settings → Repairs** and `quota_level: warn` on the `API requests (24 h)` sensor. Nothing is refused. |
| soft lock | 230 | Only the commands `auto` and `off` are still sent. Eco, manual, holiday and temperature changes are refused with a clear error. |
| hard lock | 250 | All commands are refused and status polls pause (the last readings stay visible) until the oldest requests age out of the 24 hour window, then polling resumes by itself. A poll only goes ahead if its status reads (one per heater) plus one possible token renewal still fit under the limit, so the count may overshoot it by 1 to 2 requests, not by a heater's worth. |

The sensor also shows `warn_at`, `soft_lock_at` and `hard_lock_at`. If the defaults don't fit your setup (for example a shorter poll interval), raise them under **Configure**, but keep them below the vendor's limit of roughly 400 to 470 requests a day minus what the apps spend.

**New defaults in 0.11.0 (app reserve).** The defaults for **new entries** dropped from 370 / 390 / 400 to **200 / 230 / 250** to leave room for the phone apps on the same device: at 600 s polling Home Assistant itself needs about 150 to 160 requests a day. **Existing entries keep what they ran on:** saved numbers are untouched, and an entry that never saved its numbers stays on 370 / 390 / 400 (it is not moved to a hard lock by the update). Open **Configure**, where the form shows the numbers in force, and set 200 / 230 / 250 to get the new reserve.

**The cloud's own lock comes first.** Once the cloud has refused a request (HTTP 429 or the "Daily request limit exceeded" reply), whatever kind of request it was (a poll, a command, a held command, a plan read or write), nothing goes out, however low this integration's own count is: no poll, no confirm read, no command, no plan read, until the one scheduled probe poll. The rest of a held batch is not sent after such a reply. This state is not saved: after a restart or reload the first reads (the heater list and one status read per heater, about 2 to 3 requests) discover it again. The own count only adds a lock on top of that.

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
