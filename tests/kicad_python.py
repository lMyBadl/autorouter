"""Import pcbnew safely (tests only).

pcbnew.LoadBoard can block forever, using no CPU. KiCad reports warnings such
as "Font 'Ubuntu Sans' not found; substituting 'DejaVu Sans Bold'" through
wxWidgets' log, and after other boards have been loaded in the same process
that log shows each warning as a modal message box that waits for someone to
click OK (measured on KiCad 10.0.8 with the Feather demo, which uses Ubuntu
Sans: a "Message" dialog owned by the blocked process, its main thread waiting
in the dialog's message loop). Loaded first, the same board does not block.
Sending the log to stderr prints the warning instead, whatever the order.
"""

import warnings


def import_pcbnew():
    """pcbnew with wxWidgets' log sent to stderr; raises ImportError without KiCad's Python."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import pcbnew  # type: ignore
    try:
        import wx  # type: ignore  # KiCad's Python ships wxPython on the same wxWidgets
        wx.Log.SetActiveTarget(wx.LogStderr())
    except ImportError:  # pragma: no cover
        pass
    return pcbnew
