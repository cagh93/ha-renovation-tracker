# Köpengarten 11 — Home Assistant Apps

**Renovation Tracker**: tasks, fixtures, contractors, correspondence and money for the renovation,
in the Home Assistant sidebar. Your data lives only on your Home Assistant; this repository holds code.

## Install

1. In Home Assistant: **Settings → Apps → App store → ⋮ → Repositories**, add
   `https://github.com/cagh93/ha-renovation-tracker` and close the dialog.
2. Refresh the store, open **Renovation Tracker**, click **Install**, then **Start**, and turn on **Show in sidebar**.
3. Open **Renovation** in the sidebar → **Load a backup or import file** → choose `tracker-import.json`.

If the repository is made private again, add it as
`https://cagh93:TOKEN@github.com/cagh93/ha-renovation-tracker` with a fine-grained token
(this repository only, Contents: Read-only) in place of `TOKEN`.

## Trying the test version
Add `https://github.com/cagh93/ha-renovation-tracker#test` as a second repository. It installs as
**Renovation Tracker (test)** next to the normal App, with its own separate data.

## Updating
Change the code, raise `version` in `renovation_tracker/config.yaml`, push. Home Assistant offers the update.
