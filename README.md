<p align="center"><img src="docs/banner.png" alt="Bakery: a SQL Server desktop client for Debian family Linux" width="100%"></p>

# Bakery

A desktop app for Debian, Ubuntu, Mint and similar Linux distributions that connects to
SQL Server, runs T-SQL, pages through tables and restores a database from a `.bak` file.
It knows about SQL Server running in a Docker container, which is where the backup has
to be before the server can read it, and copies it in for you.

Licence: GPL-3.0-or-later | Platform: Debian family Linux | Python 3, PyQt6

![The Bakery query window: databases and tables in a tree, a SELECT in the editor, its result grid and the activity log underneath](docs/screenshots/query.png)

![The query designer: three tables joined by lines, ticked columns, a date condition, the SQL it wrote and the rows it returned](docs/screenshots/designer.png)

The screenshots use made up data.

## Install

For Debian 12, Ubuntu 24.04, Linux Mint 22 or newer. Download `bakery_<version>_all.deb` from the
[latest release](https://github.com/Sigma-Group-CI/Bakery/releases/latest), then install it from the folder it was saved in. If an older download is
there too, give the new file's full name instead of the `*`:

```bash
sudo apt install ./bakery_*_all.deb
```

It brings in the packages it needs, adds Bakery to the application menu and offers new
versions as they come out. See [Updates](#updates). `sudo apt remove bakery` takes it off
again and leaves your connections where they are. The package is not signed.

### From a clone

Everything comes from the distro packages. No virtual environment and no pip.

```bash
sudo apt install git python3-pyqt6 python3-pymssql
git clone https://github.com/Sigma-Group-CI/Bakery.git
cd Bakery
bash install.sh
```

- `python3-pyqt6`: the GUI toolkit
- `python3-pymssql`: the SQL Server driver (FreeTDS underneath, no Microsoft ODBC install needed)
- Docker: optional, only for finding containers and restoring a local `.bak` into one. The
  distro package is `docker.io`; Docker's own packages work too. Your user needs access to
  Docker, usually by being in the `docker` group.

`install.sh` needs no root. It writes a launcher into `~/.local/bin`, the icon into your
icon theme and a menu entry. The launcher points at this folder, so keep the folder and
re-run the script if it moves. To run Bakery without installing it:

```bash
sh bakery
```

## First run

1. Start **Bakery** from the menu. The welcome panel offers **Find servers** and
   **New connection**.
2. Pick a server that was found, or type in its host and port, then give a login name and
   password. Bakery uses SQL Server logins; it has no Windows sign in option.
3. For a server in Docker, fill in the container name if you want to restore local `.bak`
   files.
4. Press **Connect**. The tree fills with the databases and the query designer opens.

## Where things are kept

Settings and the saved connections live in one file, `bakery.json`, created on first save;
`bakery.example.json` shows the shape. The installed package keeps it in `~/.config/bakery/`.
A copy run from a folder keeps it in that folder, beside the app. It never holds a password.
A connection with **Remember password** ticked keeps its password in
`~/.config/bakery/passwords.json`, owner only; one without is asked for on connect and
kept in memory until the app closes. `bakery.json` is ignored by git.

To move from a copy run from a folder to the installed package, close Bakery and copy that
folder's `bakery.json` to `~/.config/bakery/`. If you ran `install.sh`, its launcher
(`~/.local/bin/bakery`) and menu entry (`~/.local/share/applications/bakery.desktop`) come
before the package's own, so move those two away or the old copy will keep starting.

## Updates

The installed package asks GitHub once a day whether there is a newer release. If there is,
it says so in **Help, About** and the Help menu, and where the desktop has a system tray, in a
notification and the tray menu. Nothing is
installed until you press **Update now**, which downloads the new package, checks it against
the release's SHA-256 checksum, asks for your password and installs it. It waits for a
running query or restore, and asks before restarting when tabs are open, because SQL typed in
them is not saved. Installing needs `pkexec`, which desktops normally have; without it, use
the release page. **Not this version** stops it offering that release, and the daily look can
be switched off in the same place.

A copy run from a release zip is told about new versions but does not install them. A clone
does not look by itself; update it with `git pull`.

## Security notes

- The remembered passwords file is plain JSON protected by its file mode (600), the same
  protection an SSH key without a passphrase has. Leave **Remember password** unticked to
  be asked each time.
- Bakery sets no encryption option and does not check the server's certificate itself;
  what happens on the wire is up to FreeTDS and the server. Use a VPN or an SSH tunnel to
  reach a server over a network you do not trust.
- The query editor, the browser's filter and order boxes and the designer's join text run
  the T-SQL you type with the rights of the login. Use a login with only the rights the
  job needs.
- **Find servers** lists the running Docker containers, checks port 1433 on this machine and
  sends a SQL Server Browser broadcast (UDP 1434) on the local network. It does this only
  when you ask for it.

- The daily look for a new version is one request to GitHub, carrying the program's name and
  version and nothing about your servers or connections. As with any web request, GitHub sees
  your IP address. Updates are fetched over HTTPS from this project's GitHub releases. The checksum shows the file arrived whole; releases are not
  signed.

## How it works

- With no tab open, Bakery shows a **welcome panel**: the logo, the version, and buttons for
  Connect, New connection and Find servers, with a line saying what to do next. Opening any
  tab replaces it and closing the last tab brings it back.
- **Server** picks a saved connection; **Connect** opens it and fills the tree with the
  databases, then tables and views on expand, with approximate row counts.
- **New query** opens an editor in the database selected in the tree. **Run** (F5) runs
  the selection or the whole text; `GO` on its own line separates batches. Every result
  set gets its own grid; the Messages tab carries row counts, errors and timing. Ctrl+C
  copies selected cells as tab separated text; **Export result as CSV** writes the grid.
- **Browse table** (or double click a table) pages through it with a filter box and an
  order box that take raw T-SQL. The order defaults to the primary key. **Columns** lists
  the table's columns, types and key membership.
- **Query designer** (Ctrl+D, or from a table's right click menu) is a diagram: each table
  is a box listing its columns, and joins are lines between the joined columns with the
  join kind written on them. Add tables and the join is filled in from the database's
  foreign keys, or from a column pair you pick when there is no key; double click a line to
  change the kind or edit the ON text by hand. Drag a table straight from the tree onto the
  diagram to add it. Tick the columns to output in the boxes, add WHERE rows (column,
  operator, value, AND/OR) and ORDER BY rows, set a TOP, and the SQL updates as you go. The
  value box fits the column: a calendar for dates, a calendar and clock for datetimes, a
  clock for times, true or false for bit, a number box for numbers, text otherwise, and a
  comma list for IN. Text is quoted for you and dates go to the server as ISO. **Run** fills
  the grid; **Open in query tab** hands the SQL to an editor for anything the grids cannot
  say.
- **Restore backup** takes a local `.bak`, copies it into the connection's Docker
  container (`docker cp`), reads the header and file list, shows what the backup is, and
  builds the `MOVE` clauses the restore needs because the backup records Windows paths.
  The target name and every path can be edited before pressing Restore. A backup from a
  newer SQL Server, an encrypted one, or a log backup is refused with the reason. Replacing
  an existing database needs the tick box and, by default, a confirmation.
- For a server that is not in Docker, Restore takes a path the server can already read.
- When the desktop has a **system tray**, Bakery sits in it: closing the window hides it
  rather than quitting, a click on the tray icon or its **Show Bakery** entry brings it back,
  and **Quit** (tray menu, File menu or Ctrl+Q) ends the process. A query or restore that is
  still running carries on while the window is hidden. Without a tray, closing quits.

Dates in grids are shown as DD/MM/YYYY; the CSV export writes ISO dates.

## Theme

Settings has a Theme choice: **System** keeps the desktop's own style and colours, **Dark**
and **Light** switch the whole window to a fixed palette, which is the answer when the
desktop theme leaves the editors and grids light. It applies at once and is kept in
`bakery.json`.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

No server, Docker or display is needed; the packaging tests need `dpkg-deb` and `rsync`. `build-zip.sh` is the author's own release
packaging. It relies on local files that are not part of this repository, so it stops with
a message in a clone; nothing in it is needed to install or run Bakery.

## Layout

```
bakery                     launcher for running from this folder
bakery.json                settings and connections, created at runtime (see bakery.example.json)
bakery_app/                the package: model, sql, docker, finder, db, updaterules, updater, gui
docs/                      the README banner and screenshots
icons/                     the SVG icon and its rendered PNG sizes
install.sh                 per user install (launcher, icon and menu entry)
tests/                     unit tests, no server or display needed
tools/                     the .deb builder, packaging checks, the icon renderer and the banner renderer
build-zip.sh               the author's release packaging
```

## Changes

See [CHANGELOG.md](CHANGELOG.md).

## Licence

Copyright 2026 Rob Ford. Bakery is free software, released under the GNU General Public
License, version 3 or any later version. See [LICENSE](LICENSE) for the full text.

Bakery is not affiliated with or endorsed by Microsoft. SQL Server is a trademark of
Microsoft Corporation.
