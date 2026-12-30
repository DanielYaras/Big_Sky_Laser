# -*- coding: utf-8 -*-
"""
launch_bsl.pyw - entry point used by the desktop shortcut (also works by double-click).

The .pyw extension / pythonw.exe means no black console window opens.  Because there is
no console, any start-up error is shown in a message box and written to launch_error.log.
"""
import os  # paths and environment variables
import sys  # interpreter path and module search path
import traceback  # format errors for the error log

HERE = os.path.dirname(os.path.abspath(__file__))  # folder that contains this file
os.chdir(HERE)  # shortcuts may start with another working directory
if HERE not in sys.path:  # make sure bsl_gui / bsl_driver can be imported
    sys.path.insert(0, HERE)  # look in this folder first


def show_error(title, text):
    """Write the error to launch_error.log and show it in a Windows message box.
    A console-less program has no other way to tell the user what went wrong.
    """
    try:  # logging must never raise
        with open(os.path.join(HERE, "launch_error.log"), "a", encoding="utf-8") as f:  # append to the log
            f.write(text + "\n")  # store the message
    except OSError:  # folder not writable
        pass  # nothing else to do
    if os.name == "nt":  # message boxes are Windows-only here
        import ctypes  # call the Windows API
        ctypes.windll.user32.MessageBoxW(0, text[:1500], title, 0x10)  # 0x10 = error icon


def add_conda_dll_paths():
    """Add the conda environment's DLL folders to PATH (Windows only).
    Starting pythonw.exe directly skips 'conda activate', and some Qt/DLL files live there.
    """
    if os.name != "nt":  # only needed on Windows
        return  # nothing to do
    root = os.path.dirname(sys.executable)  # environment folder containing python(w).exe
    for sub in ("Library\\mingw-w64\\bin", "Library\\usr\\bin", "Library\\bin", "Scripts"):  # usual DLL folders
        path = os.path.join(root, sub)  # full folder path
        if os.path.isdir(path):  # exists in this environment
            os.environ["PATH"] = path + os.pathsep + os.environ.get("PATH", "")  # for child lookups
            try:  # Python 3.8+ needs this for DLL loading
                os.add_dll_directory(path)  # allow DLLs from here
            except (AttributeError, OSError):  # old Python or bad path
                pass  # PATH change is enough then


def main():
    """Check that PySide6 is importable, then start the control panel.
    Any failure is reported to the user instead of disappearing silently.
    """
    add_conda_dll_paths()  # make the environment's DLLs visible
    try:  # import problems are the most likely failure
        import PySide6  # noqa: F401 - only checking that it exists
    except ImportError:  # wrong Python environment
        show_error("BSL Laser Control",  # window title
                   "PySide6 was not found in this Python:\n" + sys.executable +  # which Python was used
                   "\n\nRe-run create_desktop_shortcut.py from Spyder to point the "  # how to fix
                   "shortcut at Spyder's Python.")  # second half of the hint
        return 1  # failure exit code
    try:  # anything else going wrong at start-up
        import bsl_gui  # the control panel module
        bsl_gui.main()  # run until the window is closed
    except Exception:  # noqa: BLE001 - reported to the user
        show_error("BSL Laser Control - error", traceback.format_exc())  # show the traceback
        return 1  # failure exit code
    return 0  # normal exit


if __name__ == "__main__":  # only when started as a program
    sys.exit(main())  # exit with main()'s return code
