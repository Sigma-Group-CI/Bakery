# Changelog

Newest first. One line per change.

## 1.0.10 (16th December 2026)

- A Debian package. It keeps settings and connections in `~/.config/bakery/`.
- Updates: the installed package looks on GitHub once a day and offers a newer version in a
  notification, the Help and tray menus and About. Update now installs it after asking for
  your password. The daily look can be switched off in About.

## 1.0.9 (16th December 2026)

- The activity log can be read on the dark theme: ordinary lines were drawn black and now
  take the theme's text colour.
- README: install steps that work from a fresh clone, first run, security notes, licence
  and screenshots.

## 1.0.8 (16th December 2026)

- Restoring a local `.bak` works when the container's backup folder is mounted read only:
  the copy goes to `/var/opt/mssql/bakery-restore` instead.
- A failed login shows the server's own message.

## 1.0.7 (16th December 2026)

- Restore refuses differential, partial and file backups instead of treating them as full ones.
- Results for a tab closed mid query, or a tree item rebuilt by a refresh, are dropped
  instead of raising an error.
- Two tables added quickly in the designer no longer share an alias, and a table another
  join uses cannot be removed.
- The password store forces its temporary file to mode 600.
- A welcome panel shows when no tab is open.

## 1.0.6 (9th November 2026)

- Dark is the default theme.
- Find servers looks in Docker, on the local network and on this machine.
- The query designer opens on connect.

## 1.0.5 (8th November 2026)

- System tray icon: closing the window hides it, Quit ends the app.
- A tab opened to run at once always runs, and the browser reports a disconnect clearly.

## 1.0.4 (5th November 2026)

- WHERE values in the designer get an editor that fits the column type.
- Tables can be dragged from the tree onto the diagram.
- Theme setting: system, dark or light.

## 1.0.3 (5th November 2026)

- The query designer is a diagram with draggable tables and join lines.

## 1.0.2 (5th November 2026)

- Query designer: tables, joins from foreign keys, conditions, order and the generated SQL.

## 1.0.1 (5th November 2026)

- First version: saved connections, query editor, table browser and restore from `.bak`.
