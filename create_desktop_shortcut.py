# -*- coding: utf-8 -*-
"""
create_desktop_shortcut.py - run this ONCE from Spyder (open it and press F5).

Because it runs inside Spyder's Python, it knows exactly which Python (and therefore which
PySide6) Spyder uses.  It prints that information, checks the libraries, and creates a
desktop shortcut "BSL Laser Control" that starts the program with the SAME Python.
"""
import os  # paths
import subprocess  # run PowerShell to create the .lnk file
import sys  # sys.executable = the Python Spyder is running

HERE = os.path.dirname(os.path.abspath(__file__))  # folder with the program files
LAUNCHER = os.path.join(HERE, "launch_bsl.pyw")  # file the shortcut will start
ICON = os.path.join(HERE, "bsl.ico")  # Big Sky Laser icon shown on the shortcut
NAME = "BSL Laser Control"  # shortcut name on the desktop


def check_libraries():
    """Print which Python is running and whether PySide6 / pyserial can be imported.
    Returns True only if PySide6 (required) is available.
    """
    print("Python used by Spyder :", sys.executable)  # the interpreter
    ok = True  # overall result
    for module in ("PySide6", "serial"):  # required and optional libraries
        try:  # try to import
            mod = __import__(module)  # import by name
            print(f"  {module:8s} OK   {getattr(mod, '__version__', '')}  {getattr(mod, '__file__', '')}")  # show where it lives
        except ImportError:  # missing
            print(f"  {module:8s} MISSING in this Python")  # report it
            ok = ok and module != "PySide6"  # only PySide6 is mandatory
    return ok  # result


def ps_quote(text):
    """Escape a string for use inside single quotes in PowerShell."""
    return text.replace("'", "''")  # a single quote is doubled


def main():
    """Verify the environment, then create the desktop shortcut (Windows only)."""
    if not check_libraries():  # PySide6 not available here
        print("\nPySide6 is not available in this Python - shortcut NOT created.")  # explain
        return  # stop
    if os.name != "nt":  # .lnk files are a Windows feature
        print("\nThis script creates Windows shortcuts only.")  # explain
        return  # stop
    exe = sys.executable  # Spyder's python
    pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")  # same environment, no console window
    if not os.path.exists(pythonw):  # unusual installation
        pythonw = exe  # fall back to python.exe (a console window will appear)
    icon = ICON if os.path.exists(ICON) else exe  # fall back to the Python icon if bsl.ico is missing
    script = (  # PowerShell code that builds the shortcut
        "$desktop=[Environment]::GetFolderPath('Desktop');"  # real Desktop folder (works with OneDrive)
        f"$lnk=Join-Path $desktop '{NAME}.lnk';"  # shortcut path
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($lnk);"  # create the shortcut object
        f"$s.TargetPath='{ps_quote(pythonw)}';"  # program to run
        f"$s.Arguments='\"{ps_quote(LAUNCHER)}\"';"  # script to run, quoted for spaces
        f"$s.WorkingDirectory='{ps_quote(HERE)}';"  # start in the program folder
        f"$s.IconLocation='{ps_quote(icon)},0';"  # use bsl.ico (or the Python icon)
        f"$s.Description='{NAME}';"  # tooltip
        "$s.Save();"  # write the file
        "Write-Output $lnk"  # print where it was saved
    )
    result = subprocess.run(["powershell", "-NoProfile", "-Command", script],  # run PowerShell
                            capture_output=True, text=True)  # capture its output
    if result.returncode == 0:  # success
        print("\nShortcut created:", result.stdout.strip())  # where it is
        print("Target:", pythonw, f'"{LAUNCHER}"')  # what it runs
    else:  # failure
        print("\nCould not create the shortcut:", result.stderr.strip())  # show the error


main()  # run when executed (F5 in Spyder)
