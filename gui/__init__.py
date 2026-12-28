"""The AmigoCloud panel and its dialogs.

    from .gui.dock import AmigoDock
    dock = AmigoDock(controller, iface.mainWindow())

The GUI talks only to the controller: its signals, state and actions. Beyond
the names in the build contract it uses:

* ``controller.cancel(ds)``: stop the running operation (the Cancel button is
  hidden when the controller has no such method).
* ``operationFinished(ds, kind, result)`` where ``kind`` is the name of the
  controller action that ran: "check_out", "get_updates", "check_in",
  "resolve", "discard", "push_column"...
* ``projects()`` returns the projects known so far (it never blocks);
  ``connectionChanged`` is emitted when that list arrives. The picker is shown
  while projects are known and ``project_name`` is empty.
* ``pending(ds)`` and ``conflicts(ds)`` read the local copy and return at once.

The dialogs are not modal, so the map stays usable while reviewing.
"""
