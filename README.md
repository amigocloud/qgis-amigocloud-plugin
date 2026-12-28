# AmigoCloud plugin for QGIS

Check out datasets from an [AmigoCloud](https://www.amigocloud.com) project, edit them with the
normal QGIS tools, and check your changes back in.

- **A panel with your project's datasets.** Each one shows its state and the next thing to do.
- **Local copies.** A checked-out dataset is a GeoPackage on your computer: fast, and it works
  without internet. Large datasets can be checked out only for the area in the map.
- **Review before sending.** See every added, edited and deleted row, before and after, and choose
  what to check in.
- **Conflicts are yours to decide.** Changes by other people are merged with yours, column by
  column. When both changed the same value, you choose.
- **Columns stay in step.** Columns added, changed or removed on AmigoCloud are followed, and your
  layer keeps its style. Project administrators can also add a column made in QGIS to AmigoCloud.

Checking out does not lock a dataset: other people can keep editing it.

## Requirements

QGIS 3.28 or newer, including QGIS 4. So far it has been tested with QGIS 3.40, 3.44 and 4.4 on
Linux. The AmigoCloud GDAL driver is not needed.

## Install

Download or build `amigocloud.zip`, then in QGIS choose *Plugins > Manage and Install Plugins >
Install from ZIP*. The plugin is marked experimental.

QGIS 4 starts with a copy of your QGIS 3 profile, but without plugins: install the plugin again
there. Your checked-out datasets come along, with the changes you have not checked in. Check them
in from one of the two and continue there; the copies do not follow each other.

## Use

1. Click the AmigoCloud button in the toolbar, or choose *Web > AmigoCloud*.
2. Log in with your AmigoCloud email and password, and choose a project. Or click **Use a token
   instead** and paste an access token and the link to your project
   (`https://app.amigocloud.com/dashboard/#/project-dashboard/<number>/datasets`). A login can do
   everything your account can; a project token only gives access to one project, which is better
   on a shared computer.
3. Click **Check out** on a dataset. It is added to the map.
4. Edit the layer and save the edits in QGIS as usual. The panel, and a badge next to the layer,
   count the changes that are not on AmigoCloud yet.
5. Click **Check in**, review the changes, and send them.

While the panel is open it looks for updates every 30 seconds. It only tells you about them; your
copy changes when you click **Get updates**.

Dates with a time are stored in UTC, and the form shows the time zone of each value. A time typed
into an empty field is in the time zone of your computer, and is converted when you save it.

QGIS forms cannot store the text `NULL`: they save it as an empty value.

### Your login or token

Your password is sent to AmigoCloud once, to log in, and is never saved. What QGIS keeps is a login
that renews itself until you choose **Log out**, which also ends it on AmigoCloud.

The login or token is kept in the QGIS authentication database, protected by your QGIS master
password. If you do not set a master password, it is only kept until QGIS closes. A token saved by
version 0.x of this plugin is moved there, and its unprotected copy is deleted. Without a master
password it cannot be moved: the panel then tells you that it is not protected, and lets you remove
it.

Do not share a log of the QGIS network logger that was recorded while the panel was open: it can
contain your token, your login or the password you typed.

### Your files

Local copies are in the folder `amigocloud` of your QGIS profile (*Settings > User Profiles > Open
Active Profile Folder*). Do not delete one that has changes you have not checked in, and do not
work on the same copy in two QGIS windows.

## Development

    core/      the engine: AmigoCloud API, local copy, merging. Only the Python standard library.
    bridge/    QGIS: network, token storage, layers, background tasks, the controller.
    gui/       the panel and its dialogs. Talks only to the controller.
    tests/     run with `make test`

`make package` builds `amigocloud.zip`; `make install` installs it into your QGIS profile.

The tests need QGIS. Those that talk to a server use a local test server
(`python3 -m tests.server`) that needs docker, and are skipped without it. No test uses the
network or your QGIS profile.

## License

GNU General Public License. See [LICENSE](LICENSE).
