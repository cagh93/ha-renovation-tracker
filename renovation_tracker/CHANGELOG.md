# Changelog

## 1.2.0
- Dark mode. By default the tracker follows Home Assistant; the button at the top switches by hand, and Settings → Appearance has all three choices.

## 1.1.0
- Invoices & quotes: a contractor can have several quotes, a quote several invoices, and either can stand alone.
- Each invoice is paid with ING money or own money, and both pots are tracked.
- An unpaid invoice adds a task to pay it. Finishing one finishes the other.
- Refunds are worked out from a quote's rate and follow its invoices.
- People have a status (active, deactivated, archived); the page opens on the active ones.
- Money is one page of graphs. Overview is one to-do list. Tasks, Fixtures and Settings are simpler.
- Done tasks no longer clutter the dependency picker.
- Version 1 data is upgraded on first start; the old version is kept as an undo point. Part payments become one invoice each.

## 1.0.0
- First version as a Home Assistant App, moved over from the Google Sheets tracker.
- Data is kept in the App's own folder and included in Home Assistant backups.
- New: history of every change, undo points, Excel export, backup download and load, editable lists.
- New: read a screenshot, PDF or CSV with Claude (needs an Anthropic API key).
