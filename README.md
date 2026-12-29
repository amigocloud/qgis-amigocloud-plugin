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
- **Related records.** When datasets are linked on AmigoCloud, the form of a row lists the rows
  linked to it, and you choose a linked row by its name.
- **Photos.** The form of a row shows the photos of its AmigoCloud galleries. Add, replace and
  delete them like rows, also without internet, and check them in with your other changes.

Checking out does not lock a dataset: other people can keep editing it.

## Requirements

QGIS 3.40 or newer, including QGIS 4. So far it has been tested with QGIS 3.40, 3.44 and 4.4 on
Linux. Older versions cannot save yes/no fields from the form. The AmigoCloud GDAL driver is not needed.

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
3. Click **Check out** on a dataset. It is added to the map. To get many at once, click **Select
   several** above the list and tick them.
4. Edit the layer and save the edits in QGIS as usual. The panel, and a badge next to the layer,
   count the changes that are not on AmigoCloud yet.
5. Click **Check in**, review the changes, and send them.

While the panel is open it looks for updates every 30 seconds. It only tells you about them; your
copy changes when you click **Get updates**.

### Related records

Links between datasets are made on AmigoCloud, and the plugin turns them into QGIS relations. Both
datasets have to be checked out: the menu of a dataset offers to check out the ones linked with it.
If one of the two layers is not in the project, the form shows the id of the linked row instead of
its name.

- Rows you add can be linked right away. Check in the dataset they link *to* first; AmigoCloud
  does not accept a link to a row it does not have.
- Deleting a row does not change the rows linked to it in QGIS. AmigoCloud does that when you check
  in: it empties their link, or deletes them if the link is required. The review tells you when
  rows will be deleted. Then click **Get updates** on the other dataset.

### Photos

A dataset with a photo gallery gets a second layer: the list of its photos, named after the gallery.
Open the form of a row of the dataset to see the photos of that row.

- **Add a photo:** in the photo section of the form, click the pencil to start editing, then **Add
  child feature**. Choose the file with the **…** button. Save the edits of both layers.
- **Replace a photo:** choose another file for it. The new photo gets the date and place stored in
  the new file; those of the old photo are not kept. A photo cannot be moved to another row; delete
  it there and add it again.
- **Delete a photo:** remove it from the photo section, or from the photo layer.
- **See it in full size:** right-click the photo in the list next to it, or in the attribute table
  of the photo layer, and choose *Open photo in full size*.

Photos are sent when you click **Check in**, with the time and place stored in the picture. The file
you chose is copied, so you may move or delete the original. Pictures of photos on AmigoCloud are
downloaded in a small size when you first look at them, and can be seen without internet after that.

A photo of a row you added needs that row on AmigoCloud: check in both, or the row first. New
galleries are made on AmigoCloud, and appear here after **Get updates**. When you check out only the
area in the map, the list still has the photos of the whole dataset.

### Dates and empty values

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
