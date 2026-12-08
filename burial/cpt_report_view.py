"""Paged, on-demand PDF/PNG previews using the Qt image formats installed with QGIS."""
from __future__ import annotations

from collections import OrderedDict
import os

from qgis.PyQt.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, QUrl, pyqtSignal
from qgis.PyQt.QtGui import QColor, QDesktopServices, QImage, QImageReader
from qgis.PyQt.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ..route_comments.pictures import PictureView
from .cpt_reports import absolute_path


def read_page(path, page):
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    if not reader.canRead():
        raise ValueError("Preview unavailable. Open the original to view this report.")
    pages = max(1, reader.imageCount())
    if page < 0 or page >= pages or (page and not reader.jumpToImage(page)):
        raise ValueError("This page could not be opened.")
    size = reader.size()
    if not size.isValid():
        raise ValueError("The report page could not be read.")
    if path.lower().endswith(".png") and size.width() * size.height() > 60_000_000:
        raise ValueError("This PNG is too large to preview. Open the original to view it.")
    target = size.scaled(QSize(2200, 2200), Qt.AspectRatioMode.KeepAspectRatio)
    if path.lower().endswith(".pdf") or target.width() < size.width():
        reader.setScaledSize(target)
    reader.setBackgroundColor(QColor("white"))
    image = reader.read()
    if image.isNull():
        raise ValueError(reader.errorString())
    return image, pages


class _Result(QObject):
    ready = pyqtSignal(object, object, int, str)


class _PageTask(QRunnable):
    def __init__(self, key):
        super().__init__()
        self.key = key
        self.result = _Result()

    def run(self):
        try:
            image, pages = read_page(self.key[0], self.key[1])
        except (OSError, ValueError, RuntimeError) as exc:
            self.result.ready.emit(self.key, QImage(), 0, str(exc))
            return
        self.result.ready.emit(self.key, image, pages, "")


class ReportView(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.files = QComboBox()
        self.files.currentIndexChanged.connect(self._file_changed)
        bar.addWidget(self.files, 1)
        self.prev = QPushButton("Previous page")
        self.next = QPushButton("Next page")
        self.page_label = QLabel()
        self.prev.clicked.connect(lambda: self._page(self.page - 1))
        self.next.clicked.connect(lambda: self._page(self.page + 1))
        self.open_button = QPushButton("Open original")
        self.open_button.clicked.connect(self._open)
        for widget in (self.prev, self.page_label, self.next, self.open_button):
            bar.addWidget(widget)
        layout.addLayout(bar)
        self.picture = PictureView()
        self.picture.open_requested.connect(self._open)
        layout.addWidget(self.picture, 1)
        self.page = 0
        self.key = None
        self._paths = []
        self._cache = OrderedDict()
        self._pending = set()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(45)
        self._timer.timeout.connect(self._load)
        self._buttons(0)

    def set_reports(self, records, gpkg):
        paths = [absolute_path(r["path"], gpkg) for r in records]
        if paths != self._paths:
            self._paths = paths
            self.files.blockSignals(True)
            self.files.clear()
            for path in paths:
                self.files.addItem(os.path.basename(path), path)
            self.files.blockSignals(False)
            self._file_changed()
        elif self.key is None and paths:
            self._timer.start()

    def _file_changed(self, *_args):
        self._page(0)

    def _page(self, page):
        self.page = page
        self.key = None
        self._buttons(0)
        self.picture.clear()
        if self.files.currentData():
            self.picture.message = "Loading page…"
            self._timer.start()

    def _buttons(self, count):
        self.prev.setEnabled(self.page > 0)
        self.next.setEnabled(self.page + 1 < count)
        self.page_label.setText(f"{self.page + 1} / {count}" if count else "")
        self.open_button.setEnabled(bool(self.files.currentData()))

    def _load(self):
        path = self.files.currentData()
        if not path:
            return
        try:
            stat = os.stat(path)
        except OSError:
            self.picture.set_image(QImage(), "Report unavailable. Check sync or locate it in CPT reports.")
            return
        self.key = path, self.page, stat.st_mtime_ns, stat.st_size
        if self.key in self._cache:
            self._cache.move_to_end(self.key)
            image, count = self._cache[self.key]
            self.picture.set_image(image)
            self._buttons(count)
        elif self.key not in self._pending and len(self._pending) < 2:
            self._pending.add(self.key)
            task = _PageTask(self.key)
            task.result.ready.connect(self._ready)
            QThreadPool.globalInstance().start(task)

    def _ready(self, key, image, count, error):
        self._pending.discard(key)
        if not error:
            self._cache[key] = (image, count)
            while len(self._cache) > 4:
                self._cache.popitem(last=False)
        if self.key == key:
            self.picture.set_image(image, error)
            self._buttons(count)
        elif self.key and self.key not in self._pending and self.key not in self._cache:
            self._timer.start()

    def _open(self):
        path = self.files.currentData()
        if path and (not os.path.isfile(path) or not QDesktopServices.openUrl(QUrl.fromLocalFile(path))):
            self.picture.set_image(QImage(), "The original could not be opened. Check its file mapping.")
