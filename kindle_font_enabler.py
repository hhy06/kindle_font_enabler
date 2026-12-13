#!/usr/bin/env python3
"""Kindle Font Enabler 1.2.0

Description
-----------
Scans a Kindle device mounted on a Linux or Windows computer, lists its books,
flags the ones that are limited to the device's four built-in fonts (old
MOBI7 / PalmDOC files), and converts selected books to AZW3/KF8 with calibre's
ebook-convert so custom fonts become selectable.

Converted files are written next to the originals. The postfix is appended to
both the filename and the title shown in the Kindle library, and a matching
.sdr sidecar folder is created when possible.

This tool runs on the computer the Kindle is connected to, not on the Kindle
itself. On Windows the default Kindle drive is auto-detected (e.g. K:\\) and
the converter can be a path such as C:\\software\\calibre\\ebook-convert.exe.

Version notes
-------------
1.2.0  Windows support, platform-aware Kindle/calibre defaults, About dialog.
1.1.0  Sortable columns, optional original removal, .sdr sidecar creation.
1.0.0  Initial release: scan Kindle, detect MOBI7, convert to AZW3.
"""

import os
import shlex
import shutil
import struct
import subprocess
import sys
import time

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

__version__ = "1.2.0"

DESCRIPTION = (
    "Scans a Kindle connected to a Linux or Windows computer, flags books "
    "that only support the device's built-in fonts (MOBI7/PalmDOC), and "
    "converts selected books to AZW3/KF8 with calibre's ebook-convert. "
    "Output is written next to the original; the postfix is added to the "
    "filename and the library title, and a matching .sdr sidecar folder is "
    "created when possible."
)

VERSION_NOTES = (
    "1.2.0 - Windows support, automatic Kindle drive/calibre detection, "
    "About dialog.\n"
    "1.1.0 - Sortable columns, optional original removal, .sdr creation.\n"
    "1.0.0 - Initial release: scan, detect MOBI7, convert to AZW3."
)

IS_WINDOWS = os.name == "nt"

LINUX_DEFAULT_DEVICE_PATH = "/media/hhy06/KPW/"
WINDOWS_FALLBACK_DEVICE_PATH = "K:\\"
DEFAULT_POSTFIX = "-fontmod"

SKIP_DIR_NAMES = {
    "$recycle.bin",
    "system volume information",
    "recycler",
    "config.msi",
    "found.000",
    "$winreagent",
}

BOOK_EXTENSIONS = {
    ".mobi",
    ".azw",
    ".azw3",
    ".azw4",
    ".prc",
    ".pdb",
    ".kfx",
    ".pdf",
    ".txt",
    ".epub",
}
MOBI_EXTENSIONS = {".mobi", ".azw", ".prc", ".pdb"}

STATUS_COLORS = {
    "ok": QColor(0x2E, 0x7D, 0x32),
    "limited": QColor(0xC6, 0x28, 0x28),
    "na": QColor(0x75, 0x75, 0x75),
    "unknown": QColor(0xB2, 0x6A, 0x00),
}


def windows_kindle_drive():
    """Return the best removable drive on Windows, preferring a Kindle label."""
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        kernel32 = windll.kernel32
        kernel32.GetLogicalDrives.restype = ctypes.c_ulong
        kernel32.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
        kernel32.GetDriveTypeW.restype = ctypes.c_uint
        kernel32.GetVolumeInformationW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_wchar),
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
            ctypes.c_wchar_p,
            ctypes.c_uint,
        ]
        kernel32.GetVolumeInformationW.restype = ctypes.c_int
        mask = kernel32.GetLogicalDrives()
    except Exception:
        return None

    drives = []
    for index in range(26):
        if not mask & (1 << index):
            continue
        root = f"{chr(ord('A') + index)}:\\"
        try:
            if kernel32.GetDriveTypeW(root) != 2:
                continue
            volume_name = ctypes.create_unicode_buffer(261)
            kernel32.GetVolumeInformationW(
                root, volume_name, len(volume_name), None, None, None, None, 0
            )
            drives.append((root, volume_name.value))
        except Exception:
            continue

    for root, label in drives:
        if "kindle" in label.lower():
            return root
    if drives:
        return drives[0][0]
    return None


def default_device_path():
    if IS_WINDOWS:
        return windows_kindle_drive() or WINDOWS_FALLBACK_DEVICE_PATH
    return LINUX_DEFAULT_DEVICE_PATH


def default_converter_path():
    found = shutil.which("ebook-convert")
    if found:
        return found
    if IS_WINDOWS:
        candidates = []
        for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env_name)
            if not base:
                continue
            candidates.extend(
                [
                    os.path.join(base, "Calibre2", "ebook-convert.exe"),
                    os.path.join(base, "Calibre", "ebook-convert.exe"),
                ]
            )
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate
        return "C:\\Program Files\\Calibre2\\ebook-convert.exe"
    return "/usr/bin/ebook-convert"


class CheckTableWidgetItem(QTableWidgetItem):
    def __lt__(self, other):
        if isinstance(other, CheckTableWidgetItem):
            return (self.checkState() == Qt.CheckState.Checked) < (
                other.checkState() == Qt.CheckState.Checked
            )
        return super().__lt__(other)


class NumericTableWidgetItem(QTableWidgetItem):
    def __init__(self, text, value):
        super().__init__(text)
        self.value = value

    def __lt__(self, other):
        if isinstance(other, NumericTableWidgetItem):
            return self.value < other.value
        return super().__lt__(other)


def _decode_text(raw):
    if not raw:
        return ""
    for encoding in ("utf-8", "utf-16-le", "cp1252"):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        text = text.strip("\x00").strip()
        if text:
            return text
    return raw.decode("utf-8", "replace").strip("\x00").strip()


def _record_offsets(f, count):
    f.seek(78)
    raw = f.read(count * 8)
    offsets = []
    for i in range(count):
        chunk = raw[i * 8 : i * 8 + 4]
        if len(chunk) < 4:
            break
        offsets.append(struct.unpack(">I", chunk)[0])
    return offsets


def inspect_mobi(path):
    """Read the PalmDB/MOBI header and return format and metadata details."""
    info = {
        "version": None,
        "encrypted": False,
        "is_kf8": False,
        "title": "",
        "authors": "",
    }
    file_size = os.path.getsize(path)
    with open(path, "rb") as f:
        header = f.read(78)
        if len(header) < 78:
            raise ValueError("truncated PalmDB header")
        record_count = struct.unpack(">H", header[76:78])[0]
        if record_count < 1:
            raise ValueError("no records")
        offsets = _record_offsets(f, record_count)
        if not offsets:
            raise ValueError("no record offsets")
        record0_end = offsets[1] if len(offsets) > 1 else file_size
        record0_len = record0_end - offsets[0]
        if record0_len <= 0 or offsets[0] + record0_len > file_size:
            raise ValueError("invalid first record")
        f.seek(offsets[0])
        record0 = f.read(record0_len)

        if len(record0) < 16:
            raise ValueError("truncated record 0")
        _, _, _, _, _, encryption = struct.unpack(">HHIHHH", record0[:14])
        info["encrypted"] = encryption != 0

        if record0[16:20] != b"MOBI":
            info["version"] = 0
            return info

        mobi = record0[16:]
        if len(mobi) < 0x74:
            raise ValueError("truncated MOBI header")
        header_len = struct.unpack(">I", mobi[4:8])[0]
        info["version"] = struct.unpack(">I", mobi[20:24])[0]

        full_name_offset, full_name_length = struct.unpack(">II", mobi[0x44:0x4C])
        full_name = ""
        if (
            0 < full_name_offset
            and full_name_offset + full_name_length <= len(record0)
        ):
            full_name = _decode_text(
                record0[full_name_offset : full_name_offset + full_name_length]
            )

        exth = {}
        exth_flags = struct.unpack(">I", mobi[0x70:0x74])[0]
        if exth_flags & 0x40:
            exth_pos = 16 + header_len
            if record0[exth_pos : exth_pos + 4] == b"EXTH":
                exth_count = struct.unpack(">I", record0[exth_pos + 8 : exth_pos + 12])[0]
                pos = exth_pos + 12
                for _ in range(exth_count):
                    if pos + 8 > len(record0):
                        break
                    record_type, record_len = struct.unpack(
                        ">II", record0[pos : pos + 8]
                    )
                    if record_len < 8 or pos + record_len > len(record0):
                        break
                    exth.setdefault(record_type, []).append(
                        record0[pos + 8 : pos + record_len]
                    )
                    pos += record_len

        title = ""
        if 503 in exth:
            title = _decode_text(exth[503][0])
        info["title"] = title or full_name
        info["authors"] = " & ".join(
            author
            for author in (_decode_text(raw) for raw in exth.get(100, []))
            if author
        )

        is_kf8 = info["version"] >= 8
        if not is_kf8 and exth.get(121):
            boundary = exth[121][0]
            if len(boundary) >= 4:
                kf8_record = struct.unpack(">I", boundary[:4])[0]

                def record_prefix(index):
                    if not 0 <= index < len(offsets):
                        return b""
                    f.seek(offsets[index])
                    return f.read(16)

                previous = record_prefix(kf8_record - 1)
                current = record_prefix(kf8_record)
                if previous.startswith(b"BOUNDARY") or (
                    current.startswith(b"\x00" * 12) and b"MOBI" in current
                ):
                    is_kf8 = True
        info["is_kf8"] = is_kf8

    return info


def human_size(size):
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{value:.0f} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def analyze_book(path, root):
    extension = os.path.splitext(path)[1].lower()
    stem = os.path.splitext(os.path.basename(path))[0]
    book = {
        "path": path,
        "rel": os.path.relpath(path, root),
        "ext": extension,
        "size": os.path.getsize(path),
        "title": stem,
        "authors": "",
        "status": "Unknown",
        "detail": "",
        "level": "unknown",
        "limited": False,
        "fixable": False,
    }

    if extension in MOBI_EXTENSIONS:
        try:
            info = inspect_mobi(path)
        except Exception as exc:
            book["status"] = f"UNREADABLE - {exc}"
            book["detail"] = "Could not read the MOBI header."
            book["level"] = "unknown"
            return book

        if info["title"]:
            book["title"] = info["title"]
        book["authors"] = info["authors"]
        book["detail"] = (
            f"MOBI version {info['version']}, "
            f"{'encrypted' if info['encrypted'] else 'not encrypted'}, "
            f"{'KF8 section present' if info['is_kf8'] else 'MOBI7 only'}"
        )
        if info["is_kf8"]:
            book["status"] = "OK - KF8 (custom fonts work)"
            book["level"] = "ok"
        elif info["encrypted"]:
            book["status"] = "LIMITED - MOBI7, DRM-protected (cannot convert)"
            book["detail"] += " DRM must be removed before conversion."
            book["level"] = "limited"
            book["limited"] = True
        else:
            if info["version"] == 0:
                book["status"] = "LIMITED - PalmDOC (4 fonts only)"
            else:
                book["status"] = "LIMITED - MOBI7 (4 fonts only)"
            book["level"] = "limited"
            book["limited"] = True
            book["fixable"] = True

    elif extension == ".azw3":
        try:
            info = inspect_mobi(path)
            if info["title"]:
                book["title"] = info["title"]
            book["authors"] = info["authors"]
        except Exception:
            pass
        book["status"] = "OK - AZW3/KF8 (custom fonts work)"
        book["level"] = "ok"

    elif extension == ".azw4":
        book["status"] = "N/A - Print Replica"
        book["level"] = "na"

    elif extension == ".kfx":
        book["status"] = "OK - KFX (custom fonts work)"
        book["level"] = "ok"

    elif extension == ".pdf":
        book["status"] = "N/A - PDF (fixed layout)"
        book["level"] = "na"

    elif extension == ".txt":
        book["status"] = "N/A - TXT"
        book["level"] = "na"

    elif extension == ".epub":
        book["status"] = "N/A - EPUB"
        book["level"] = "na"

    return book


def output_path_for(path, postfix):
    folder = os.path.dirname(path)
    stem = os.path.splitext(os.path.basename(path))[0]
    suffix = f"{postfix}.azw3"
    if IS_WINDOWS:
        max_stem = max(1, 255 - len(suffix))
        if len(stem) > max_stem:
            stem = stem[:max_stem]
    else:
        max_stem_bytes = 255 - len(suffix.encode("utf-8"))
        encoded = stem.encode("utf-8")
        if len(encoded) > max_stem_bytes:
            encoded = encoded[:max_stem_bytes]
            stem = encoded.decode("utf-8", "ignore")
    return os.path.join(folder, f"{stem}{suffix}")


def validate_postfix(postfix):
    if "/" in postfix or "\\" in postfix or "\x00" in postfix:
        return "The postfix must not contain path separators."
    if IS_WINDOWS:
        invalid = sorted({char for char in postfix if char in '<>:"|?*'})
        if invalid:
            return (
                "The postfix contains characters not allowed in Windows "
                f"filenames: {' '.join(invalid)}"
            )
    return None


def title_with_postfix(title, postfix):
    title = (title or "").strip()
    if not postfix:
        return title
    if title.endswith(postfix):
        return title
    return f"{title}{postfix}"


def ensure_sdr_folder(book_path):
    folder = os.path.dirname(book_path)
    stem = os.path.splitext(os.path.basename(book_path))[0]
    sdr_path = os.path.join(folder, f"{stem}.sdr")
    if os.path.isdir(sdr_path):
        return sdr_path, None
    try:
        os.makedirs(sdr_path, exist_ok=True)
        return sdr_path, None
    except OSError as exc:
        return sdr_path, exc


def find_books(root):
    paths = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if not name.startswith(".") and name.lower() not in SKIP_DIR_NAMES
        )
        for filename in sorted(filenames):
            if filename.startswith(".") or filename.startswith("._"):
                continue
            if os.path.splitext(filename)[1].lower() in BOOK_EXTENSIONS:
                paths.append(os.path.join(dirpath, filename))
    return paths


class ScanWorker(QThread):
    book_found = Signal(object)
    status = Signal(str)
    failed = Signal(str)

    def __init__(self, root, parent=None):
        super().__init__(parent)
        self.root = root
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        try:
            paths = find_books(self.root)
        except Exception as exc:
            self.failed.emit(f"Could not scan device: {exc}")
            return

        self.status.emit(f"Found {len(paths)} book files, inspecting...")
        for index, path in enumerate(paths, 1):
            if self._stop:
                return
            self.status.emit(
                f"Inspecting {index}/{len(paths)}: {os.path.basename(path)}"
            )
            try:
                book = analyze_book(path, self.root)
            except Exception as exc:
                book = {
                    "path": path,
                    "rel": os.path.relpath(path, self.root),
                    "ext": os.path.splitext(path)[1].lower(),
                    "size": 0,
                    "title": os.path.splitext(os.path.basename(path))[0],
                    "authors": "",
                    "status": f"UNREADABLE - {exc}",
                    "detail": "",
                    "level": "unknown",
                    "limited": False,
                    "fixable": False,
                }
            self.book_found.emit(book)
        self.status.emit(f"Scan complete: {len(paths)} book files.")


class ConvertWorker(QThread):
    progress = Signal(int, int, str)
    log = Signal(str)
    file_done = Signal(str, bool, str, bool)
    finished_all = Signal(int, int)

    def __init__(self, converter, tasks, parent=None):
        super().__init__(parent)
        self.converter = converter
        self.tasks = tasks
        self._stop = False
        self._proc = None

    def stop(self):
        self._stop = True
        process = self._proc
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except Exception:
                pass

    def run(self):
        succeeded = 0
        failed = 0
        for index, task in enumerate(self.tasks, 1):
            if self._stop:
                break
            input_path = task["input"]
            output_path = task["output"]
            self.progress.emit(index, len(self.tasks), os.path.basename(input_path))
            self.log.emit(f"[{index}/{len(self.tasks)}] {input_path}")
            command = [
                self.converter,
                input_path,
                output_path,
                "--title",
                task["title"],
            ]
            self.log.emit("  " + " ".join(shlex.quote(part) for part in command))
            started = time.time()
            creationflags = 0
            if IS_WINDOWS:
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                self._proc = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=creationflags,
                )
                output = self._proc.communicate()[0] or ""
                return_code = self._proc.returncode
            except Exception as exc:
                output = str(exc)
                return_code = -1
            finally:
                self._proc = None

            if self._stop:
                self.log.emit("  Cancelled.")
                break

            if return_code == 0 and os.path.exists(output_path):
                sdr_path, sdr_error = ensure_sdr_folder(output_path)
                if sdr_error is None:
                    self.log.emit(f"  Created sidecar folder: {sdr_path}")
                else:
                    self.log.emit(
                        f"  Warning: could not create sidecar folder "
                        f"{sdr_path}: {sdr_error}"
                    )

                removed = False
                if task.get("remove_input"):
                    try:
                        os.remove(input_path)
                        removed = True
                        self.log.emit(f"  Removed original: {input_path}")
                    except OSError as exc:
                        self.log.emit(
                            f"  Warning: could not remove original "
                            f"{input_path}: {exc}"
                        )

                succeeded += 1
                self.file_done.emit(input_path, True, output_path, removed)
                self.log.emit(
                    f"  OK -> {output_path} ({time.time() - started:.1f}s)"
                )
            else:
                failed += 1
                self.file_done.emit(input_path, False, output or "", False)
                self.log.emit(f"  FAILED (exit code {return_code})")
                for line in (output or "").strip().splitlines()[-10:]:
                    self.log.emit(f"    {line}")

        self.finished_all.emit(succeeded, failed)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"Kindle Font Enabler {__version__}")
        self.resize(1150, 760)

        self.books = []
        self._paths = set()
        self._book_by_path = {}
        self._root = ""
        self._scanning = False
        self._converting = False
        self._populating = False
        self.scan_thread = None
        self.convert_thread = None

        central = QWidget(self)
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        device_row = QHBoxLayout()
        device_row.addWidget(QLabel("Kindle device:"))
        self.path_edit = QLineEdit(default_device_path())
        self.path_edit.setPlaceholderText(
            "e.g. K:\\" if IS_WINDOWS else "e.g. /media/youruser/KPW/"
        )
        device_row.addWidget(self.path_edit, 1)
        self.browse_device_btn = QPushButton("Browse...")
        self.browse_device_btn.clicked.connect(self.browse_device)
        device_row.addWidget(self.browse_device_btn)
        self.scan_btn = QPushButton("Scan")
        self.scan_btn.clicked.connect(self.start_scan)
        device_row.addWidget(self.scan_btn)
        layout.addLayout(device_row)

        option_row = QHBoxLayout()
        option_row.addWidget(QLabel("Postfix:"))
        self.postfix_edit = QLineEdit(DEFAULT_POSTFIX)
        self.postfix_edit.setMaximumWidth(180)
        self.postfix_edit.setToolTip(
            "Added to the output filename and to the title shown in the Kindle library."
        )
        option_row.addWidget(self.postfix_edit)
        option_row.addSpacing(16)
        option_row.addWidget(QLabel("ebook-convert:"))
        self.converter_edit = QLineEdit(default_converter_path())
        option_row.addWidget(self.converter_edit, 1)
        self.browse_converter_btn = QPushButton("Browse...")
        self.browse_converter_btn.clicked.connect(self.browse_converter)
        option_row.addWidget(self.browse_converter_btn)
        layout.addLayout(option_row)

        hint = QLabel(
            "Output is written next to the original as <name><postfix>.azw3; "
            "the postfix is also appended to the book title. A matching .sdr "
            "sidecar folder is created when possible."
        )
        hint.setStyleSheet("color: #666;")
        layout.addWidget(hint)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["Fix", "Title", "File", "Format", "Custom fonts", "Size"]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setWordWrap(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        header.setSortIndicator(1, Qt.SortOrder.AscendingOrder)
        header.setSortIndicatorShown(True)
        self.table.setSortingEnabled(True)
        self.table.itemChanged.connect(self.on_item_changed)
        layout.addWidget(self.table, 1)

        action_row = QHBoxLayout()
        self.select_all_btn = QPushButton("Select all fixable")
        self.select_all_btn.clicked.connect(self.select_all_fixable)
        action_row.addWidget(self.select_all_btn)
        self.select_none_btn = QPushButton("Select none")
        self.select_none_btn.clicked.connect(self.select_none)
        action_row.addWidget(self.select_none_btn)
        action_row.addSpacing(12)
        self.remove_old_check = QCheckBox("Remove original after conversion")
        self.remove_old_check.setToolTip(
            "When enabled, the original file is deleted after its AZW3 copy "
            "has been created successfully."
        )
        action_row.addWidget(self.remove_old_check)
        self.summary_label = QLabel("No books scanned.")
        action_row.addSpacing(12)
        action_row.addWidget(self.summary_label, 1)
        self.convert_btn = QPushButton("Convert selected")
        self.convert_btn.setDefault(True)
        self.convert_btn.setEnabled(False)
        self.convert_btn.clicked.connect(self.start_convert)
        action_row.addWidget(self.convert_btn)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_convert)
        action_row.addWidget(self.stop_btn)
        layout.addLayout(action_row)

        self.progress = QProgressBar()
        self.progress.setVisible(False)
        layout.addWidget(self.progress)

        self.log_edit = QPlainTextEdit()
        self.log_edit.setReadOnly(True)
        self.log_edit.setMaximumBlockCount(5000)
        self.log_edit.setPlaceholderText("Conversion log")
        self.log_edit.setMinimumHeight(130)
        layout.addWidget(self.log_edit)

        help_menu = self.menuBar().addMenu("&Help")
        about_action = help_menu.addAction("&About Kindle Font Enabler")
        about_action.triggered.connect(self.show_about)

        self.statusBar().showMessage(f"Ready. Version {__version__}.")

    def show_about(self):
        QMessageBox.about(
            self,
            f"Kindle Font Enabler {__version__}",
            f"{DESCRIPTION}\n\nVersion notes:\n{VERSION_NOTES}\n\n"
            f"Running on: {'Windows' if IS_WINDOWS else 'Linux'}",
        )

    def log(self, text):
        self.log_edit.appendPlainText(text)
        scrollbar = self.log_edit.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def browse_device(self):
        initial = self.path_edit.text().strip().strip('"') or default_device_path()
        if not os.path.isdir(initial):
            initial = os.path.abspath(os.sep)
        folder = QFileDialog.getExistingDirectory(
            self,
            "Select Kindle device",
            initial,
        )
        if folder:
            self.path_edit.setText(folder)

    def browse_converter(self):
        initial = os.path.dirname(self.converter_edit.text().strip().strip('"'))
        if not initial:
            initial = "C:\\" if IS_WINDOWS else "/usr/bin"
        file_filter = (
            "Executables (*.exe);;All files (*)"
            if IS_WINDOWS
            else "All files (*)"
        )
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select ebook-convert",
            initial,
            file_filter,
        )
        if path:
            self.converter_edit.setText(path)

    def start_scan(self):
        if self._scanning or self._converting:
            return
        root = self.path_edit.text().strip().strip('"')
        if not root:
            QMessageBox.warning(self, "No device path", "Please choose a device path.")
            return
        if IS_WINDOWS and len(root) == 2 and root[1] == ":":
            root += "\\"
        root = os.path.abspath(os.path.expanduser(root))
        self.path_edit.setText(root)
        if not os.path.isdir(root):
            QMessageBox.warning(
                self,
                "Kindle not found",
                f"The device path does not exist or is not a folder:\n{root}",
            )
            return

        self._root = root
        self.books.clear()
        self._paths.clear()
        self._book_by_path.clear()
        self.table.setSortingEnabled(False)
        self._populating = True
        self.table.setRowCount(0)
        self._populating = False

        self._scanning = True
        self.scan_btn.setEnabled(False)
        self.convert_btn.setEnabled(False)
        self.select_all_btn.setEnabled(False)
        self.select_none_btn.setEnabled(False)
        self.log_edit.clear()
        self.log(f"Scanning {root} ...")
        self.summary_label.setText("Scanning...")
        self.statusBar().showMessage("Scanning device...")
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)

        thread = ScanWorker(root, self)
        thread.book_found.connect(self.add_book)
        thread.status.connect(self.statusBar().showMessage)
        thread.failed.connect(self.on_scan_failed)
        thread.finished.connect(self.on_scan_thread_finished)
        thread.finished.connect(thread.deleteLater)
        self.scan_thread = thread
        thread.start()

    def on_scan_failed(self, message):
        self.log(message)
        QMessageBox.warning(self, "Scan failed", message)

    def on_scan_thread_finished(self):
        self._scanning = False
        self.scan_thread = None
        self.progress.setVisible(False)
        self.scan_btn.setEnabled(True)
        self.select_all_btn.setEnabled(True)
        self.select_none_btn.setEnabled(True)
        self.table.setSortingEnabled(True)
        self.log(f"Scan complete: {len(self.books)} book files.")
        self.statusBar().showMessage("Scan complete.")
        self.update_controls()

    def add_book(self, book):
        path = book["path"]
        if path in self._paths:
            return
        self._paths.add(path)
        self.books.append(book)
        self._book_by_path[path] = book

        sorting = self.table.isSortingEnabled()
        if sorting:
            self.table.setSortingEnabled(False)
        row = self.table.rowCount()
        self._populating = True
        self.table.insertRow(row)

        check_item = CheckTableWidgetItem()
        if book["fixable"]:
            check_item.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable
                | Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsSelectable
            )
            check_item.setCheckState(Qt.CheckState.Unchecked)
        else:
            check_item.setFlags(Qt.ItemFlag.NoItemFlags)
        check_item.setData(Qt.ItemDataRole.UserRole, book)
        self.table.setItem(row, 0, check_item)

        title_item = QTableWidgetItem(book["title"])
        tooltip = book["path"]
        if book["authors"]:
            tooltip = f"{book['title']}\n{book['authors']}\n\n{book['path']}"
        title_item.setToolTip(tooltip)
        title_item.setData(Qt.ItemDataRole.UserRole, book)
        self.table.setItem(row, 1, title_item)

        file_item = QTableWidgetItem(book["rel"])
        file_item.setToolTip(book["path"])
        file_item.setData(Qt.ItemDataRole.UserRole, book)
        self.table.setItem(row, 2, file_item)

        format_item = QTableWidgetItem(book["ext"].lstrip(".").upper())
        format_item.setTextAlignment(
            Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter
        )
        format_item.setData(Qt.ItemDataRole.UserRole, book)
        self.table.setItem(row, 3, format_item)

        status_item = QTableWidgetItem(book["status"])
        status_item.setForeground(STATUS_COLORS.get(book["level"], QColor("black")))
        if book["detail"]:
            status_item.setToolTip(book["detail"])
        status_item.setData(Qt.ItemDataRole.UserRole, book)
        self.table.setItem(row, 4, status_item)

        size_item = NumericTableWidgetItem(human_size(book["size"]), book["size"])
        size_item.setTextAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        size_item.setData(Qt.ItemDataRole.UserRole, book)
        self.table.setItem(row, 5, size_item)

        self._populating = False
        if sorting:
            self.table.setSortingEnabled(True)
        if not self._scanning:
            self.update_controls()

    def book_at_row(self, row):
        item = self.table.item(row, 1)
        if item is None:
            return None
        book = item.data(Qt.ItemDataRole.UserRole)
        if book is None:
            return None
        return self._book_by_path.get(book["path"], book)

    def row_for_path(self, path):
        for row in range(self.table.rowCount()):
            book = self.book_at_row(row)
            if book is not None and book["path"] == path:
                return row
        return None

    def checked_books(self):
        selected = []
        for row in range(self.table.rowCount()):
            book = self.book_at_row(row)
            if book is None or not book.get("fixable"):
                continue
            item = self.table.item(row, 0)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                selected.append(book)
        return selected

    def select_all_fixable(self):
        self._populating = True
        for row in range(self.table.rowCount()):
            book = self.book_at_row(row)
            item = self.table.item(row, 0)
            if book is not None and book["fixable"] and item is not None:
                item.setCheckState(Qt.CheckState.Checked)
        self._populating = False
        self.update_controls()

    def select_none(self):
        self._populating = True
        for row in range(self.table.rowCount()):
            book = self.book_at_row(row)
            item = self.table.item(row, 0)
            if book is not None and book["fixable"] and item is not None:
                item.setCheckState(Qt.CheckState.Unchecked)
        self._populating = False
        self.update_controls()

    def on_item_changed(self, item):
        if self._populating:
            return
        if item.column() == 0:
            self.update_controls()

    def update_controls(self):
        if self._scanning or self._converting:
            self.convert_btn.setEnabled(False)
            return
        fixable = sum(1 for book in self.books if book["fixable"])
        selected = len(self.checked_books())
        self.convert_btn.setEnabled(selected > 0)
        self.summary_label.setText(
            f"{len(self.books)} books | {fixable} need fixing | {selected} selected"
        )

    def start_convert(self):
        if self._scanning or self._converting:
            return
        postfix = self.postfix_edit.text()
        postfix_error = validate_postfix(postfix)
        if postfix_error:
            QMessageBox.warning(self, "Invalid postfix", postfix_error)
            return

        books = self.checked_books()
        if not books:
            QMessageBox.information(
                self, "Nothing selected", "Select at least one book to convert."
            )
            return

        converter = self.converter_edit.text().strip().strip('"')
        resolved = shutil.which(converter)
        if not resolved and os.path.isfile(converter):
            resolved = converter
        if not resolved:
            QMessageBox.critical(
                self,
                "Converter not found",
                f"Could not find or run ebook-convert:\n{converter}\n\n"
                "On Windows, use the full path to ebook-convert.exe.",
            )
            return
        converter = resolved

        tasks = []
        remove_old = self.remove_old_check.isChecked()
        for book in books:
            input_path = book["path"]
            output_path = output_path_for(input_path, postfix)
            new_title = title_with_postfix(book["title"], postfix)
            if not new_title:
                new_title = os.path.splitext(os.path.basename(input_path))[0]
            tasks.append(
                {
                    "input": input_path,
                    "output": output_path,
                    "title": new_title,
                    "remove_input": remove_old,
                }
            )

        existing = [task for task in tasks if os.path.exists(task["output"])]
        if existing:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Output already exists")
            box.setText(f"{len(existing)} output file(s) already exist.")
            box.setInformativeText(
                "Yes: overwrite them\nNo: skip existing files\nCancel: do nothing"
            )
            box.setStandardButtons(
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel
            )
            box.setDefaultButton(QMessageBox.StandardButton.No)
            choice = box.exec()
            if choice == QMessageBox.StandardButton.Cancel:
                return
            if choice == QMessageBox.StandardButton.No:
                tasks = [
                    task for task in tasks if not os.path.exists(task["output"])
                ]
                if not tasks:
                    QMessageBox.information(
                        self,
                        "Nothing to do",
                        "All selected outputs already exist and were skipped.",
                    )
                    return

        self._converting = True
        self.convert_btn.setEnabled(False)
        self.scan_btn.setEnabled(False)
        self.path_edit.setEnabled(False)
        self.postfix_edit.setEnabled(False)
        self.converter_edit.setEnabled(False)
        self.browse_device_btn.setEnabled(False)
        self.browse_converter_btn.setEnabled(False)
        self.select_all_btn.setEnabled(False)
        self.select_none_btn.setEnabled(False)
        self.remove_old_check.setEnabled(False)
        self.table.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.log_edit.clear()
        self.progress.setVisible(True)
        self.progress.setRange(0, len(tasks))
        self.progress.setValue(0)
        self.summary_label.setText(f"Converting 1/{len(tasks)}...")
        self.log(f"Converting {len(tasks)} book(s) with {converter}")
        self.statusBar().showMessage("Converting...")

        thread = ConvertWorker(converter, tasks, self)
        thread.progress.connect(self.on_convert_progress)
        thread.log.connect(self.log)
        thread.file_done.connect(self.on_file_done)
        thread.finished_all.connect(self.on_convert_finished)
        thread.finished.connect(self.on_convert_thread_finished)
        thread.finished.connect(thread.deleteLater)
        self.convert_thread = thread
        thread.start()

    def stop_convert(self):
        if self.convert_thread is not None and self.convert_thread.isRunning():
            self.log("Stopping...")
            self.stop_btn.setEnabled(False)
            self.convert_thread.stop()

    def on_convert_progress(self, index, total, name):
        self.progress.setRange(0, total)
        self.progress.setValue(index - 1)
        self.summary_label.setText(f"Converting {index}/{total}: {name}")
        self.statusBar().showMessage(f"Converting {index}/{total}: {name}")

    def on_file_done(self, input_path, success, output_path, removed):
        sorting = self.table.isSortingEnabled()
        if sorting:
            self.table.setSortingEnabled(False)
        self._populating = True
        row = self.row_for_path(input_path)
        if row is not None:
            book = self.book_at_row(row)
            item = self.table.item(row, 0)
            if book is not None and success:
                book["fixable"] = False
                book["status"] = (
                    f"{'Removed' if removed else 'Converted'} - "
                    f"{os.path.basename(output_path)}"
                )
                book["level"] = "ok"
                if item is not None:
                    blank = CheckTableWidgetItem()
                    blank.setFlags(Qt.ItemFlag.NoItemFlags)
                    blank.setData(Qt.ItemDataRole.UserRole, book)
                    self.table.setItem(row, 0, blank)
                status_item = self.table.item(row, 4)
                if status_item is not None:
                    status_item.setText(book["status"])
                    status_item.setForeground(STATUS_COLORS["ok"])
            elif book is not None:
                book["status"] = "FAILED - see log"
                book["level"] = "unknown"
                status_item = self.table.item(row, 4)
                if status_item is not None:
                    status_item.setText(book["status"])
                    status_item.setForeground(STATUS_COLORS["unknown"])
        self._populating = False
        self.progress.setValue(self.progress.value() + 1)

        if success and output_path and output_path not in self._paths:
            try:
                new_book = analyze_book(output_path, self._root)
            except Exception:
                new_book = None
            if new_book is not None:
                self.add_book(new_book)

        if sorting:
            self.table.setSortingEnabled(True)

    def on_convert_finished(self, succeeded, failed):
        self._converting = False
        self.progress.setValue(self.progress.maximum())
        self.log(f"Finished: {succeeded} converted, {failed} failed.")
        self.statusBar().showMessage(
            f"Finished: {succeeded} converted, {failed} failed."
        )
        self.update_controls()
        if succeeded or failed:
            QMessageBox.information(
                self,
                "Conversion finished",
                f"Converted: {succeeded}\nFailed: {failed}\n\nSee the log for details.",
            )

    def on_convert_thread_finished(self):
        self.convert_thread = None
        self.progress.setVisible(False)
        self.stop_btn.setEnabled(False)
        self.convert_btn.setEnabled(False)
        self.scan_btn.setEnabled(True)
        self.path_edit.setEnabled(True)
        self.postfix_edit.setEnabled(True)
        self.converter_edit.setEnabled(True)
        self.browse_device_btn.setEnabled(True)
        self.browse_converter_btn.setEnabled(True)
        self.select_all_btn.setEnabled(True)
        self.select_none_btn.setEnabled(True)
        self.remove_old_check.setEnabled(True)
        self.table.setEnabled(True)
        self.update_controls()

    def closeEvent(self, event):
        for thread in (self.scan_thread, self.convert_thread):
            if thread is not None and thread.isRunning():
                if hasattr(thread, "stop"):
                    thread.stop()
                thread.wait(4000)
        super().closeEvent(event)


def main():
    if "--version" in sys.argv:
        print(f"Kindle Font Enabler {__version__}")
        return
    app = QApplication(sys.argv)
    app.setApplicationName("Kindle Font Enabler")
    app.setApplicationVersion(__version__)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
