# Skill: chronicle_trial

Kit for the Chronicle Online trial, an alternative to Jibble with per-site geofences. It reads Chronicle,
sets up activities and cost centres, and maps clocked time to Asana tasks as a local report. It never
writes to Asana.

**Read first:** `TRIAL_PLAN.md`. It covers what the API can and cannot do, the comparison with Jibble, the
mapping, the trial steps and the open questions for Chronicle.

## Commands (run from `skills/chronicle_trial`)

```bash
python -m chronicle_trial check                       # token + two small reads
python -m chronicle_trial probe                       # shape of every endpoint -> local/probe_*.json
python -m chronicle_trial setup --sites <jibble_plan.json>            # dry run: what would be created
python -m chronicle_trial setup --sites <jibble_plan.json> --apply    # create (slow: 10 writes per 10 min)
python -m chronicle_trial setup --parts discover --machining          # every open part and machining line
python -m chronicle_trial timesheet --from 2026-12-01 --to 2026-12-05 # -> local/timesheet_*.csv
python -m pytest tests
```

## Secrets (Doppler)

- `openclaw/prd`: `CHRONICLE_CLIENT_ID` and `CHRONICLE_CLIENT_SECRET`, both issued by Chronicle.
- `vps_hermes/prd`: `ASANA_SERVICE_KEY`, used for reads only. `ASANA_TOKEN` in the environment overrides it.

Without the Chronicle pair, every command stops with a message (exit code 2).

## Rules

- **Run it locally only.** The repo is public and Chronicle allows 10 requests per endpoint every 10 minutes.
- **What may be printed or committed:**
  - The console shows counts, codes and IDs only.
  - Files with emails go to `local/`, which is gitignored.
  - The site plan, with client addresses, stays in `data/` and is gitignored.
- **What setup may touch:**
  - It changes only cost centres carrying `Custom1 = asana:<gid>`.
  - It never deletes. It archives only with `--archive`.
- **Shared code:** the HTTP helper, Doppler loader, Asana client and activity matcher come from
  `skills/jibble_sync` (`chronicle_trial/shared.py`), so both trials stay consistent.
