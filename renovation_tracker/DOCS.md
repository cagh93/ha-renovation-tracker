# Renovation Tracker

Tasks, fixtures, contractors, correspondence and money for the renovation, in the Home Assistant sidebar.

## Where the data lives
Everything is kept inside this App's own folder on your Home Assistant. Nothing is stored in GitHub or anywhere else.
Home Assistant's backups include it, so restoring a backup brings the tracker back as it was.

## Who can use it
Everyone with a user on this Home Assistant, admin or not. The History screen shows who changed what.
From outside your home it works through your normal Home Assistant address and the Companion app.

## First start
The tracker starts empty. Open **Settings → Backup & Excel → Load a backup** and choose
`tracker-import.json` (made from the Google Sheet), or start with a task.

## Backups and export
**Settings → Backup & Excel**
- *Download .xlsx*: every list as a sheet, for Excel, Numbers or Google Sheets.
- *Download backup*: one file with everything, which can be loaded back in.

**Settings → History & undo** shows every change, and undo points you can go back to.

## Reading files with Claude (optional)
Paste an Anthropic API key under **Configuration**, save, and restart the App.
Then **+ Add → Read a screenshot or file** reads quotes, invoices, product pages or CSVs and
shows what it found for you to check before anything is added. Files go to Anthropic's API only when you press *Read*.

## Money
Enter the ING money and your own money under **Settings → Money available**, and category budgets under
**Settings → Categories & budgets**. Quotes and invoices go in **Invoices & quotes**. The Money page only shows.

## Light and dark

The tracker follows Home Assistant: if Home Assistant is dark, so is the tracker. The button next to **+ Add** switches by hand (on a phone: **More → Light or dark**). To go back to following Home Assistant, choose **Settings → Appearance → Same as Home Assistant**. Each device keeps its own choice.
