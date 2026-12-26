# Quiet Notes Bridge

Copies one Apple Notes folder into [Quiet](https://quiet.md), so you can read those notes on a computer that has no Apple Notes, such as a Windows PC.

A small background job on your Mac looks at the folder every minute and copies what is new or changed, with pictures and PDFs. Quiet's own sync takes the copies to your other computers.

This is a beta. I made it for myself in December 2026 and run it on one Mac. It is not made by, or connected to, Apple or Quiet.

![A trip note in Apple Notes on the left, and the same note in Quiet on the right](docs/notes-to-quiet.jpg)

## What you need

- A Mac with Apple Notes. It was tested on macOS 27.3 only.
- Quiet, opened at least once. It was tested with Quiet 0.2.17.
- Apple's developer tools, which include Python and Git. If you don't have them, run:

  ```bash
  xcode-select --install
  ```

Install it on one Mac only. Two Macs can make second copies of the same note.

## Install

```bash
git clone https://github.com/bernardyamoah/quiet-notes-bridge.git
```

```bash
cd quiet-notes-bridge && ./install.sh
```

1. The installer makes a folder called **Quiet** in Apple Notes. If you already have one with notes in it, in any account, it asks before it copies them.
2. It opens the shortcut **Quiet Bridge Files**, which copies PDFs. Click **Add Shortcut**. You need to be signed in to iCloud for this.
3. macOS asks whether Terminal, and then the background job, may control Notes and open your Documents folder. Allow each one. When it asks whether the shortcut may use your notes and files, click **Always Allow**.
4. Put a note in the folder Quiet. In about a minute it is in Quiet, in a folder called **Apple Notes**.

## What it does with your notes

- **One way.** It never changes or deletes anything in your notes.
- **Only the folder Quiet.** It never copies notes from other folders, or from folders inside this one. Quiet syncs to its own cloud, so what you put in this folder goes there too.
- **You edited the copy in Quiet:** your edit is kept. The next change in Notes makes a new copy with the date in its title.
- **You put the copy in Quiet's trash:** it stays there.
- **You deleted the note, or moved it out of the folder:** the copy stays in Quiet.
- **Locked notes** are skipped. If you lock a note after it was copied, the copy stays.
- **Pictures** are copied. Some can appear twice.
- **PDFs** are linked at the end of the copy. Scans have not been tested.
- **A file that could not be copied** leaves a line in the copy saying so. The job tries again when you change the note, and for most files also once an hour.
- **Two notes with the same title:** their PDFs are not copied, because the shortcut finds notes by title.

These don't come across: whether a checklist item is ticked, underlining, and folders inside the folder Quiet.

The bridge itself sends nothing over the internet. Its log has note ids, but no titles or text. Its records, in `~/Library/Application Support/quiet-notes-bridge`, do have the titles.

## Everyday use

Run the last two inside the `quiet-notes-bridge` folder.

| To | Run |
| --- | --- |
| See the last run | `/usr/bin/python3 ~/Library/Application\ Support/quiet-notes-bridge/bridge.py status` |
| See what it would do | `/usr/bin/python3 ~/Library/Application\ Support/quiet-notes-bridge/bridge.py run --dry-run` |
| Read the log | `open ~/Library/Logs/quiet-notes-bridge.log` |
| Update | `git pull && ./install.sh` |
| Remove | `./install.sh --uninstall` |

Removing it keeps your notes, the copies in Quiet, and the bridge's records. The records stop a later install from copying everything twice.

If nothing arrives, open System Settings, Privacy & Security, Automation, and check that the job may control Notes.

If you have more than one top folder in Quiet, the copies go into the default one. To choose another for new copies, save its name in `~/Library/Application Support/quiet-notes-bridge/config.json`:

```json
{ "folder": "My folder" }
```

## Tests

```bash
/usr/bin/python3 -m unittest test_bridge
```

These use neither your notes nor your Quiet library. To also test with the real Quiet program, on a new empty library, name an existing folder for it:

```bash
mkdir -p /tmp/bridge-test && NOTES_BRIDGE_LIVE=/tmp/bridge-test /usr/bin/python3 -m unittest test_bridge
```

## Licence

[MIT](LICENSE)
