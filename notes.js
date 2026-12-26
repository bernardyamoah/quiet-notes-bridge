// Reads the Apple Notes folder "Quiet". It never changes anything in Notes.
//   osascript -l JavaScript notes.js list
//   osascript -l JavaScript notes.js export <noteId> <outDir>

// Subfolders do not count. A folder whose place cannot be read is an error, not
// a yes: a wrong yes would copy notes nobody asked to share.
function quietFolders(app) {
  const found = [];
  for (const account of app.accounts()) {
    for (const folder of account.folders()) {
      if (folder.name() === "Quiet" && folder.container.id() === account.id()) found.push(folder);
    }
  }
  return found;
}

// The shortcut finds notes in any folder named Quiet, also a subfolder. Only the
// titles are read there, to know when it could mix two notes up.
function otherTitles(app, known) {
  const seen = {};
  const titles = [];
  const visit = (folder) => {
    const id = folder.id();
    if (seen[id]) return;
    seen[id] = true;
    if (folder.name() === "Quiet" && !known.includes(id)) titles.push(...folder.notes.name());
    folder.folders().forEach(visit);
  };
  app.accounts().forEach((account) => account.folders().forEach(visit));
  return titles;
}

function list(app) {
  const folders = quietFolders(app);
  if (!folders.length) return { folder: false };
  let others = null;
  try {
    others = otherTitles(app, folders.map((folder) => folder.id()));
  } catch (e) {
    // unknown: the shortcut is not used, the notes are still copied
  }
  const notes = {};
  let failed = 0;
  for (const folder of folders) {
    for (const note of folder.notes()) {
      try {
        const id = note.id();
        notes[id] = {
          id,
          name: note.name(),
          modified: note.modificationDate().toISOString(),
          locked: note.passwordProtected(),
        };
      } catch (e) {
        failed += 1;
      }
    }
  }
  return { folder: true, notes: Object.values(notes), failed, others };
}

function exportNote(app, id, outDir) {
  // It may have been moved out since it was listed: then its text is not ours to read.
  if (!quietFolders(app).some((folder) => folder.notes.id().includes(id))) return { moved: true };
  const note = app.notes.byId(id);
  if (note.passwordProtected()) return { locked: true };
  const attachments = [];
  const seen = {};
  for (const attachment of note.attachments()) {
    const attachmentId = attachment.id();
    if (seen[attachmentId]) continue; // Notes can list one attachment twice
    seen[attachmentId] = true;
    let name = "unnamed";
    try {
      name = attachment.name();
      if (name === null) { // a table, or something Notes cannot hand over: bridge.py tells which
        attachments.push({ name });
        continue;
      }
      // The number makes the name unique; the rest only keeps the extension.
      const file = `${attachments.length}-${name.replace(/[^A-Za-z0-9._-]+/g, "_").slice(-80)}`;
      app.save(attachment, { in: Path(`${outDir}/${file}`) });
      attachments.push({ name, file });
    } catch (e) {
      attachments.push({ name, error: String(e.message || e) });
    }
  }
  // Notes lists no PDFs, but its plain text has one U+FFFC for every table, picture and file.
  const objects = (note.plaintext().match(/\uFFFC/g) || []).length;
  return { locked: false, name: note.name(), body: note.body(), attachments, objects };
}

function run(argv) {
  const app = Application("Notes");
  if (argv[0] === "list" && argv.length === 1) return JSON.stringify(list(app));
  if (argv[0] === "export" && argv.length === 3) return JSON.stringify(exportNote(app, argv[1], argv[2]));
  throw new Error("usage: notes.js list | export <noteId> <outDir>");
}
