# Poka-Yoke Station

An overhead USB camera checks a kitting board against its taught reference and says what is missing, short or wrong, why, and what to do. It runs on one Windows PC, no cloud and no GPU. Results go to the order log on the PC, to Ops Hub and, through Ops Hub, to Box.

| | |
|---|---|
| Phase 1 | Fixed camera above the board. This is the one to run production on. |
| Phase 2 | Phone photo, video or live view, any angle. Same boards, same reasons. |
| Starts from | Its own screen, an Ops Hub checklist step, or a Production Controls job card. |
| Tier | **Widely used.** It becomes **Business critical** the day a kit can't leave without it. See [Standards](#standards). |

## Install (one PC, about 5 minutes, no admin)

Paste into **Windows PowerShell**:
```powershell
irm https://raw.githubusercontent.com/joshmcintyre-sudo/Josh-Working/ccr-22c8396c-o54ml4/poka_yoke_vision/tools/get.ps1 | iex
```
Or unzip the station folder and double-click **INSTALL**. Then on the Setup page:
1. Name the station, e.g. `CANOPY-1`.
2. **Find cameras**, click the picture of the board, **Lock focus**.
3. **Start checking**.

| File | Use |
|---|---|
| `INSTALL.bat` | Install, update or repair. Boards, results and settings are kept. If the new version fails its self-check, the old one is put back. |
| `ALLOW_PHONE.bat` | Lets paired phones reach this PC (firewall port 8443, needs an admin). |
| `RESTORE.bat` | Drag a backup zip onto it. What was there before is moved aside, not deleted. |
| `UNINSTALL.bat` | Removes the program. The data folder stays. |

Everything lives in `C:\ProgramData\UtemasterPokaYoke`: `app` (program), `data` (boards, results, settings, logs), `python`, `venv`.

## Run a check

| Step | Do | The station |
|---|---|---|
| 1 | Scan the order (`W234566`, `S98993`) with a hand scanner or under the camera, enter initials | Checks the format, shows earlier checks on that order |
| 2 | Scan the model, or pick it | Taught: starts checking. Not taught: learn mode |
| 3 | Load the board | Lists each part as OK, missing, short or wrong, live |
| 4 | All parts right for 2 s | **PASS. Now ready to bag and package kit** |
| 5 | Not right: press Confirm | **FAIL** with a numbered list: what, why, what to do. Fix and re-check, or a second person confirms it by eye (Secondary QC) |

A check that can't be judged (dark, glare, no camera, wrong board, board moving) is never a pass. It says so and why.

## Teach a board (once, about 5 minutes)

1. Scan an order, then a model the station doesn't know.
2. Empty board under the camera, **Capture**.
3. Add one part, **Capture**, name it, set the quantity. Repeat for each part.
4. Lift and re-place the parts, **Capture** again (twice). This teaches normal movement.
5. **Save board**.

- Loose fasteners: one type per pocket, set the quantity, they are counted.
- Matrix, e.g. 24 x M6 nylocs: choose Grid, 4 x 6. Empty cells are named (`R2C5`).
- Left and right brackets: the mirror-image part is called out as the wrong hand.
- Bags: draw the box round the whole pocket.
- Colour: steel, black, white, bag or a colour. A second allowed colour covers the odd white bracket.
- Engineer page (`/teach`): adjust boxes, strictness, test, print the board's label, look up past photos in Box, restore an older version.

## Several stations

Set the same **shared folder** on each station's Setup page (network share or Box Drive).
- Teach once, every station has it within a minute. The newest teaching wins, older ones stay in the board's history.
- Each station has its own camera, name, order log and queue, so one going down doesn't stop another.
- Several screens can watch one station. Only one runs a check at a time, the others see who has it.

## Phone (phase 2)

Setup > **Check with a phone** > scan the pairing code. Take a photo, a 5 to 10 s video, or use live view.

| Measured on 28 past QC photos, taken freehand by different people | Result |
|---|---|
| One part removed, was it named? | 125 of 127, never passed |
| A different board | 16 of 16 refused |
| Same model, board found | 10 of 11 |
| Complete board, passes first time | 5 of 11. The other 6 each gave a reason (3 had a part outside the picture) |

So a phone fail needs a second look or a better photo. A phone pass is dependable so far on a small sample. Limits:
- Same network as the PC. The PC does the work, any phone from about 2018 is enough.
- First visit shows a certificate warning, because the PC signs its own. Live view needs that accepted.
- Whole board in the picture, from above, no shadow of the phone.

## Where results go

- `data\results\<date>\<order>_<board>_<time>.json` and `.jpg`
- Order log page (`/log`): search, filter, CSV
- Ops Hub: `started`, `completed`, `qc_confirmed`, queued and retried until delivered. See [OPS_HUB_INTEGRATION.md](OPS_HUB_INTEGRATION.md)

Each result that isn't a pass carries `reasons`:
```json
{"code": "MISSING", "what": "Door seal 450mm is missing", "why": "The pocket looks like the empty board.", "do": "Add 1 x Door seal 450mm (SEAL-EPDM-450)."}
```

## Hardware

- **Camera:** 1080p USB with autofocus that can be locked, e.g. Logitech C920/C922 or Brio (JB Hi-Fi, PB Tech, Officeworks, Best Buy).
- **Mount:** square above the board, 1 to 1.5 m for 1200 x 800 mm, fixed. If it can move, results will drift.
- **Light:** two diffused LED panels at 45 degrees. No direct sun. This matters more than the camera.
- **Board:** matt, and a different colour to the parts. Dark parts on dark backing are the main cause of false fails: paint those backers yellow or light blue.
- **PC:** any office PC with Windows 10 or 11. One 1080p check takes about 0.2 s on one processor core.

## Standards

Built to Utemaster's app build standards.

| # | Standard | Here |
|---|---|---|
| 1 | Supported runtimes | Python 3.13 (security fixes to October 2029), OpenCV 5.1, Flask 3.1 |
| 2 | Versions recorded, patch plan | `.python-version` and `requirements.txt` (exact versions with hashes). Dependabot proposes updates monthly, CI proves them on Windows, then run INSTALL on each station. High severity: within a week |
| 3 | Secrets | The Ops Hub key is typed on Setup and encrypted by Windows (DPAPI). Never in the repo, settings, logs or screens |
| 4 | Audit log | `data\results\audit.jsonl`: teaching, settings, key, PIN, phones, Secondary QC, with who and when. Setup > Who changed what |
| 5 | Backup, recovery | Daily zip per station to the shared folder, 7 days kept, `RESTORE.bat`. Boards also live on every station. New PC to running: about 15 minutes |
| 6 | Code and deployment | GitHub, tests on every push, the installer run on a clean Windows PC. No hand edits in `app`: INSTALL replaces it |
| 7 | Tier | **Widely used.** Moves to **Business critical** when a line can't ship without it. Then add: a spare PC and camera, a tested restore each quarter, a named owner on call |

If the station is down: check the board by eye against the despatch list and record it in Ops Hub (Override, with a reason).

## For developers

```bash
uv venv --python 3.13.18 .venv && uv pip sync requirements-dev.txt --require-hashes
uv run --no-project pytest -q -n 4
uv run --no-project python -m pokayoke.demo          # makes a demo board and pictures
uv run --no-project python -m pokayoke.app --image demo_images/missing_parts.png
tools/lock.sh                                        # after editing requirements*.in
```

| File | Job |
|---|---|
| `inspector.py`, `lighting.py`, `colour.py`, `identify.py` | Vision: find the board, correct the light, judge each part |
| `reasons.py` | Turns every result into what, why and do. One place, used everywhere |
| `station.py`, `camera.py`, `scanner.py` | Camera, start and stop, voting, barcodes |
| `learn.py`, `board.py` | Teaching and board files |
| `app.py`, `phone.py`, `archive.py`, `templates/`, `static/` | Screens |
| `export.py`, `shared.py`, `orderlog.py`, `audit.py`, `health.py`, `config.py` | Ops Hub queue, shared boards and backup, logs, settings |

`settings.json` holds the defaults. A station's own changes are in `data\station.json`, written by the Setup page.
