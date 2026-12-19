Personal General Productivity Manager Which helps users follow their goals
Run on Windows

I uh am gonna use this and configure it to my liking

`start_stillnote.bat` starts the local server and opens it in your browser. To stop it, return to the console and press `Ctrl+C`. Python 3 is required; the app uses only the standard library.

The server listens only on this computer at `http://127.0.0.1:4173`. Its database is `%LOCALAPPDATA%\Stillnote\stillnote.sqlite3`. To keep access to older browser data, use the same host and port where the earlier app was used: for example, set `STILLNOTE_URL_HOST=localhost` if its address was `http://localhost:4173`, or set `STILLNOTE_URL_HOST` and `STILLNOTE_PORT` to match another exact origin. Set `STILLNOTE_DATA_DIR` to use another database directory.

## Import older browser data and back up

Use **Data & backup** to preview and explicitly import browser notes, collection ranks, daily checks, cover images, and money data from the displayed origin and browser profile. Import is allowed only while SQLite has no app data, so scan and import before creating new notes or transactions. Import never deletes or changes the old localStorage or IndexedDB records; those remain in the browser as a safety copy.

Download a versioned JSON backup regularly and keep it somewhere separate from the app database. Restore validates the file, asks for confirmation, and saves an automatic pre-restore SQLite copy under `%LOCALAPPDATA%\Stillnote\backups` before replacing app data. Covers are limited to 20 MiB each and data transfers to 512 MiB.

Features:
Store Notes
Checklist for daily tasks
Money Saving Progression Tracker
