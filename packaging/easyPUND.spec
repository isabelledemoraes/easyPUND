# PyInstaller spec: two single-file executables.
#
#   easyPUND        the GUI (no console window on Windows)
#   easyPUND-tools  console tools: "easyPUND-tools smoke ..." / "easyPUND-tools scpi ..."
#
# Build (from the repository root):  uv run pyinstaller packaging/easyPUND.spec --noconfirm
# Output: dist/easyPUND[.exe], dist/easyPUND-tools[.exe]
#
# The VISA library itself is NOT bundled: on the lab PC install NI-VISA or Keysight IO
# Libraries (needed for GPIB anyway). pyvisa-py is bundled as a fallback for TCPIP.

from PyInstaller.utils.hooks import collect_submodules, copy_metadata

ROOT = SPECPATH + "/.."

hidden = (
    collect_submodules("pyvisa_py")
    + collect_submodules("pymeasure.adapters")
    + ["pyvisa_py", "h5py.defs", "h5py.utils", "h5py.h5ac", "h5py._proxy"]
)
datas = copy_metadata("easypund") + copy_metadata("pyvisa") + copy_metadata("pyvisa-py") + copy_metadata("pymeasure")

# Not used anywhere; keeps the executables smaller.
common_excludes = ["tkinter", "matplotlib", "IPython", "jupyter", "pytest", "PyQt5", "PyQt6"]

gui = Analysis(
    [ROOT + "/src/easypund/__main__.py"],
    pathex=[ROOT + "/src"],
    hiddenimports=hidden,
    datas=datas,
    excludes=common_excludes,
)
tools = Analysis(
    [ROOT + "/packaging/tools_entry.py"],
    pathex=[ROOT + "/src"],
    hiddenimports=hidden,
    datas=datas,
    excludes=common_excludes + ["PySide6", "pyqtgraph", "shiboken6"],
)

gui_exe = EXE(
    PYZ(gui.pure),
    gui.scripts,
    gui.binaries,
    gui.datas,
    name="easyPUND",
    console=False,
    upx=False,
)
tools_exe = EXE(
    PYZ(tools.pure),
    tools.scripts,
    tools.binaries,
    tools.datas,
    name="easyPUND-tools",
    console=True,
    upx=False,
)
