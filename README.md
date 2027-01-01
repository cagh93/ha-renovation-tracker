# Köpengarten 11 — Home Assistant Apps

**Renovation Tracker**: tasks, fixtures, contractors, correspondence and money for the renovation,
in the Home Assistant sidebar. Your data lives only on your Home Assistant; this repository holds code.

## Install (private repository)

1. On GitHub, create a fine-grained token: *Settings → Developer settings → Fine-grained tokens → Generate*.
   Repository access: only `ha-renovation-tracker`. Permissions: **Contents: Read-only**. Copy the token.
2. In Home Assistant: **Settings → Apps → App store → ⋮ → Repositories**, and add
   `https://cagh93:TOKEN@github.com/cagh93/ha-renovation-tracker` with your token in place of `TOKEN`.
3. Refresh the store, open **Renovation Tracker**, click **Install**, then **Start**, and turn on **Show in sidebar**.
4. Open **Renovation** in the sidebar → **Load a backup or import file** → choose `tracker-import.json`.

## Updating
Change the code, raise `version` in `renovation_tracker/config.yaml`, push. Home Assistant offers the update.
