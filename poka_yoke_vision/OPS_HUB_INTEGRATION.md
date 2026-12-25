# Launch from Ops Hub or Production Controls

Both open the station on the same PC with the job filled in, and both get the result back.

```text
Ops Hub checklist step ──┐                              ┌─ result page > Back to Ops Hub / Production Controls
Production Controls card ┴─ pokayoke://launch?… ─▶ station ┤
                                                        └─ pokayoke-ingest (Ops Hub) ─▶ step result, photo, Box
```

## The link

`pokayoke://launch?order=W234566&model=CC4-CSA39-SW&operator=JM&return=<page address>`
If the station is already running, `http://127.0.0.1:8080/launch?…` does the same.

| Field | |
|---|---|
| `order` | Required. `W` or `S` and 4 to 10 digits |
| `model` | Assembly item. Taught: goes straight to checking. Placeholders such as "No WO entered" are ignored |
| `operator`, `step`, `checklist` | Shown on the station and kept with the result |
| `launch_id` | Ops Hub only. Puts the result on the right checklist step without a key |
| `return` | Only used for addresses in `launch_origins` (`settings.json`). Comes back with `py_result` (PASS, FAIL, NO_RESULT, QC_CONFIRMED), `py_order` and `py_record` |

Any other screen can use the same link: add its address to `launch_origins`.

## What Ops Hub receives

`POST` to `pokayoke-ingest`: `record` (JSON) and `image` (JPG). Events: `started`, `completed`, `qc_confirmed`. Kept on the station and retried until delivered.

- With `launch_id`: no key needed, for 12 hours after the button was pressed.
- Started on the station, from Production Controls or a phone: needs the key. Ops Hub > Cloud > Secrets > `POKAYOKE_INGEST_KEY`, then type the same value on the station's Setup page.
- `reasons` lists what, why and do for every result that isn't a pass.

## Production Controls (NetSuite)

A **Kit check** button on Canopy, Lid and GF Lid Final Assembly cards. It shows **Kit checked** or **Kit failed · recheck** from the latest result, for everyone. It is never needed to build. The change is in the NetSuite repo (KIT-CHECK-1), not here.

## Checks

Go-live steps with SQL: [OPS_HUB_VERIFICATION.md](OPS_HUB_VERIFICATION.md).
