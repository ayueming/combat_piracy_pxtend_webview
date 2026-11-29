# spider_base.py
"""抓取页公共骨架。

布局（两个抓取页共用）：
  ┌──────────────┬──────────────────────────────┐
  │              │  工具栏：文字 / 下拉筛选 / 动作按钮 │
  │  预览面板     ├──────────────────────────────┤
  │  (Picker)    │  可预览链接表格（列可配置）        │
  │              ├──────────────────────────────┤
  │              │  拾取结果面板（可选）             │
  └──────────────┴──────────────────────────────┘

子类只需要给配置 + 实现几个钩子：
  MODULE_CATEGORIES / TABLE_COLUMNS / TOOLBAR_LABEL / BATCH_ID
  fetch_rows(filter_value)      → 返回行数据（dict 列表）
  filter_options()              → [(显示文字, 值), ...]，空列表则不显示下拉框
  action_text() / on_action(rows) → 右上角动作按钮（站点抓取用，论坛不显示）
"""
from PySide6.QtCore import Qt, QTimer, QItemSelectionModel
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QTableWidget, QTableWidgetItem,
    QHeaderView, QAbstractItemView, QSplitter, QPushButton, QSizePolicy,
    QComboBox, QMessageBox,
)

from app_data import ALL_SUB_PLATFORMS  # noqa: F401  （保留给子类使用）
from data_signals import data_signals
from db_config import get_conn
from license_manager import license_mgr
from search_result_panel import ToastLabel

from ui_components import CenteredCheckBoxDelegate
from ui_styles import ROW_SELECTED_BG, TABLE_HEADER_BASE

from spider_preview import SpiderPreviewPane, SITE_PICK_BATCH_ID
from spider_picked_panel import PickedResultPanel


# 列 key 约定：seq / check / book / category / url / name / attr
CHECK_COLUMN_KEY = "check"

# 列 key → 行数据字段名（行数据里用 book_name，列名用 book）
_FIELD_ALIASES = {"book": "book_name"}


class SpiderLinkTable(QTableWidget):
    """可配置列的链接表：支持序号、勾选、URL 双击预览。"""

    def __init__(self, columns, parent=None):
        super().__init__(parent)
        self._columns = list(columns)
        self.setColumnCount(len(self._columns))
        self.setHorizontalHeaderLabels([c[1] for c in self._columns])

        self.verticalHeader().setFixedWidth(35)
        self.verticalHeader().setDefaultSectionSize(35)

        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Stretch)

        for idx, (key, _title, width) in enumerate(self._columns):
            if key == CHECK_COLUMN_KEY:
                header.setSectionResizeMode(idx, QHeaderView.Fixed)
                self.setColumnWidth(idx, 45)
                self.setItemDelegateForColumn(idx, CenteredCheckBoxDelegate(self))
            elif key == "seq":
                header.setSectionResizeMode(idx, QHeaderView.Fixed)
                self.setColumnWidth(idx, width or 55)

        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setShowGrid(True)
        self.setStyleSheet(
            f"""
            QTableWidget {{ border: 1px solid #E9ECEF; background-color: #FFFFFF; }}
            QTableWidget::item:selected {{ background-color: {ROW_SELECTED_BG}; color: #333; }}
            """
            + TABLE_HEADER_BASE
            + "QHeaderView::section:horizontal { background: transparent; }"
        )
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)

    def column_key(self, col_index) -> str:
        if 0 <= col_index < len(self._columns):
            return self._columns[col_index][0]
        return ""

    def column_index(self, key) -> int:
        for i, (k, _t, _w) in enumerate(self._columns):
            if k == key:
                return i
        return -1

    def mousePressEvent(self, event):
        """点勾选列 = 切换整行选中（勾选状态由行选中驱动）。

        不这样做的话，点复选框会同时触发「行选中 → 自动勾选」，
        导致复选框永远无法取消。
        """
        index = self.indexAt(event.pos())
        if index.isValid() and self.column_key(index.column()) == CHECK_COLUMN_KEY:
            sel = self.selectionModel()
            row = index.row()
            is_selected = sel.isRowSelected(row, index.parent())
            if event.modifiers() & (Qt.ControlModifier | Qt.ShiftModifier):
                flags = QItemSelectionModel.Deselect if is_selected else QItemSelectionModel.Select
            else:
                flags = (QItemSelectionModel.Deselect if is_selected
                         else QItemSelectionModel.ClearAndSelect)
            sel.select(index, flags | QItemSelectionModel.Rows)
            event.accept()
            return
        super().mousePressEvent(event)


class SpiderBasePage(QWidget):
    # ===== 子类配置 =====
    MODULE_CATEGORIES = []          # 该页负责的 category 列表
    TABLE_COLUMNS = []              # [(key, 标题, 固定宽度或 None)]
    TOOLBAR_LABEL = "链接列表:"
    BATCH_ID = SITE_PICK_BATCH_ID
    SHOW_PICKED_PANEL = True
    PLACEHOLDER_TEXT = "双击链接，预览网页，拾取链接"

    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window
        self._is_background_parsing = False
        self._current_filter = None
        self.setup_ui()

        # ★ 合并刷新：一次入库/归档可能连着发多个信号，统一延后到事件循环空闲再刷一次
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(0)
        self._refresh_timer.timeout.connect(self.refresh_links)

        self.refresh_data()

        # ★ 写库层统一信号：抓取写入 / 归档 / 来源标记都会刷新列表
        data_signals.sites_changed.connect(self._schedule_links_refresh)
        data_signals.drafts_changed.connect(self._schedule_links_refresh)
        data_signals.draft_inserted.connect(self._schedule_links_refresh)

    # ================= UI =================
    def setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setSpacing(0)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)

        # ----- 左：预览面板 -----
        self.preview = SpiderPreviewPane(
            self, batch_id=self.BATCH_ID, placeholder_text=self.PLACEHOLDER_TEXT
        )
        self.preview.setMinimumWidth(360)
        splitter.addWidget(self.preview)

        # ----- 右：上（链接表）/ 下（拾取结果）-----
        right_splitter = QSplitter(Qt.Vertical)
        right_splitter.setChildrenCollapsible(False)

        top = QWidget()
        top_layout = QVBoxLayout(top)
        top_layout.setContentsMargins(6, 0, 6, 0)
        top_layout.setSpacing(4)

        top_layout.addLayout(self._build_toolbar())

        self.link_table = SpiderLinkTable(self.TABLE_COLUMNS, self)
        self.link_table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        self.link_table.selectionModel().selectionChanged.connect(
            self._on_selection_changed)
        self.link_table.horizontalHeader().sectionClicked.connect(
            self._on_header_clicked)
        top_layout.addWidget(self.link_table, 1)

        right_splitter.addWidget(top)

        self.picked_panel = None
        if self.SHOW_PICKED_PANEL:
            self.picked_panel = PickedResultPanel(
                self, preview_loader=self._preview_draft_card
            )
            right_splitter.addWidget(self.picked_panel)

        right_splitter.setStretchFactor(0, 1)
        right_splitter.setStretchFactor(1, 1)
        right_splitter.setSizes([420, 520])
        splitter.addWidget(right_splitter)

        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([980, 460])
        layout.addWidget(splitter, 1)

        if license_mgr.is_expired:
            self.action_btn.setEnabled(False)
            self.action_btn.setToolTip("您的会员已过期，无法使用抓取功能。请联系管理员续费。")

    def _build_toolbar(self):
        bar = QHBoxLayout()
        bar.setContentsMargins(2, 6, 2, 0)

        self.toolbar_label = QLabel(self.TOOLBAR_LABEL)
        self.toolbar_label.setStyleSheet(
            "QLabel { font-size: 14px; font-weight: bold; color: #111827; border: none; }")
        bar.addWidget(self.toolbar_label)

        # 下拉筛选（子类给选项；空则不显示）
        self.filter_combo = QComboBox()
        self.filter_combo.setStyleSheet(
            "QComboBox { border: 1px solid #CCCCCC; border-radius: 4px; padding: 3px 8px; "
            "background: #FFF; min-width: 90px; color: #333; } "
            "QComboBox:hover { border: 1px solid #1F1F1F; }")
        self.filter_combo.hide()
        self.filter_combo.currentIndexChanged.connect(self._on_filter_changed)
        bar.addWidget(self.filter_combo)

        bar.addStretch()

        self.action_btn = QPushButton(self.action_text() or "")
        self.action_btn.setStyleSheet(
            "QPushButton { background-color: #10B981; color: white; padding: 6px 14px; "
            "border-radius: 4px; font-weight: bold; border: none; } "
            "QPushButton:hover { background-color: #059669; } "
            "QPushButton:disabled { background-color: #9CA3AF; }")
        self.action_btn.clicked.connect(self._on_action_clicked)
        self.action_btn.setVisible(bool(self.action_text()))
        bar.addWidget(self.action_btn)

        return bar

    # ================= 子类钩子 =================
    def fetch_rows(self, filter_value):
        """返回行 dict 列表，字段：seq/checked/book/category/url/name/attr/payload。"""
        return []

    def filter_options(self):
        """[(显示文字, 值), ...]；返回空列表表示不显示下拉框。"""
        return []

    def default_filter_index(self):
        return 0

    def action_text(self):
        return ""

    def on_action(self, rows):
        pass

    # ================= 刷新 =================
    def refresh_data(self):
        self._ensure_filter_options()
        self.refresh_links()
        if self.picked_panel is not None:
            self.picked_panel.refresh_tables()

    def _ensure_filter_options(self):
        options = self.filter_options() or []
        if not options:
            self.filter_combo.hide()
            self._current_filter = None
            return
        current = self.filter_combo.currentData()
        if self.filter_combo.count() != len(options):
            self.filter_combo.blockSignals(True)
            self.filter_combo.clear()
            for text, value in options:
                self.filter_combo.addItem(text, value)
            idx = self.default_filter_index()
            if 0 <= idx < len(options):
                self.filter_combo.setCurrentIndex(idx)
            self.filter_combo.blockSignals(False)
            current = self.filter_combo.currentData()
        self.filter_combo.show()
        self._current_filter = current

    def refresh_links(self):
        self._ensure_filter_options()
        rows = self.fetch_rows(self._current_filter) or []
        self.link_table.setRowCount(0)
        check_col = self.link_table.column_index(CHECK_COLUMN_KEY)

        for i, row in enumerate(rows):
            self.link_table.insertRow(i)
            payload = row.get("payload") or {}
            for col, (key, _title, _w) in enumerate(self.TABLE_COLUMNS):
                if key == CHECK_COLUMN_KEY:
                    item = QTableWidgetItem()
                    item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    item.setCheckState(Qt.Checked if row.get("checked") else Qt.Unchecked)
                    item.setData(Qt.UserRole, payload)
                elif key == "seq":
                    item = QTableWidgetItem(str(row.get("seq", i + 1)))
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    item.setData(Qt.UserRole, payload)
                else:
                    field = _FIELD_ALIASES.get(key, key)
                    text = row.get(field, "") or ""
                    item = QTableWidgetItem(str(text))
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    if key == "url":
                        item.setToolTip("双击此行即可预览")
                        item.setForeground(self._url_color())
                        f = item.font()
                        f.setUnderline(True)
                        item.setFont(f)
                    elif check_col < 0:
                        # 没有勾选列时，payload 挂到第一列，供双击预览取用
                        item.setData(Qt.UserRole, payload)
                self.link_table.setItem(i, col, item)

    @staticmethod
    def _url_color():
        from PySide6.QtGui import QColor
        return QColor("#3B82F6")

    # ================= 交互 =================
    def _on_filter_changed(self, _index):
        self._current_filter = self.filter_combo.currentData()
        self.refresh_links()

    def _schedule_links_refresh(self, _count=0):
        """多个信号合并成一次刷新，避免一次入库把整表重建两三遍。"""
        try:
            if not self._refresh_timer.isActive():
                self._refresh_timer.start()
        except RuntimeError:
            pass

    def _on_header_clicked(self, col):
        if self.link_table.column_key(col) != CHECK_COLUMN_KEY:
            return
        checked = self._all_checked()
        for r in range(self.link_table.rowCount()):
            item = self.link_table.item(r, col)
            if item:
                item.setCheckState(Qt.Unchecked if checked else Qt.Checked)
        self.link_table.viewport().update()

    def _all_checked(self):
        col = self.link_table.column_index(CHECK_COLUMN_KEY)
        if col < 0 or self.link_table.rowCount() == 0:
            return False
        for r in range(self.link_table.rowCount()):
            item = self.link_table.item(r, col)
            if not item or item.checkState() != Qt.Checked:
                return False
        return True

    def _on_selection_changed(self, selected, deselected):
        col = self.link_table.column_index(CHECK_COLUMN_KEY)
        if col < 0:
            return
        selected_rows = {idx.row() for idx in selected.indexes()}
        deselected_rows = {idx.row() for idx in deselected.indexes()} - selected_rows

        self.link_table.blockSignals(True)
        try:
            for r in deselected_rows:
                item = self.link_table.item(r, col)
                if item:
                    item.setCheckState(Qt.Unchecked)
            for r in selected_rows:
                item = self.link_table.item(r, col)
                if item:
                    item.setCheckState(Qt.Checked)
        finally:
            self.link_table.blockSignals(False)
        self.link_table.viewport().update()

    def checked_payloads(self):
        col = self.link_table.column_index(CHECK_COLUMN_KEY)
        if col < 0:
            return []
        out = []
        for r in range(self.link_table.rowCount()):
            item = self.link_table.item(r, col)
            if item and item.checkState() == Qt.Checked:
                out.append(item.data(Qt.UserRole) or {})
        return out

    def _row_payload(self, row):
        # 优先从勾选列取，其次从任意一列取
        for col in range(self.link_table.columnCount()):
            item = self.link_table.item(row, col)
            if item:
                data = item.data(Qt.UserRole)
                if data:
                    return data
        return {}

    def _on_cell_double_clicked(self, row, col):
        if self.link_table.column_key(col) != "url":
            return
        payload = self._row_payload(row)
        url = self.link_table.item(row, col).text() if self.link_table.item(row, col) else ""
        self._preview_url(url, payload, parent_kind="sites")

    def _preview_url(self, url, payload, parent_kind=None):
        if not url:
            return
        if license_mgr.is_expired:
            QMessageBox.warning(
                self, "授权已过期",
                "您的会员已过期，无法使用网页预览功能。\n"
                "请前往【个人中心】查看详情或联系管理员续费。")
            return
        book_name = (payload or {}).get("book_name") or ""
        category = (payload or {}).get("category") or "其他"
        is_mobile = (payload or {}).get("is_mobile") or 0
        self.load_to_webview(url, book_name, category, is_mobile,
                             parent_kind=parent_kind, parent_id=(payload or {}).get("id"))

    def _preview_draft_card(self, db_id, raw_url, category, book_name="", is_mobile=0):
        """拾取结果卡片双击：来源是 draft_links。"""
        self._preview_url(
            raw_url,
            {"id": db_id, "book_name": book_name, "category": category,
             "is_mobile": is_mobile},
            parent_kind="draft",
        )

    def load_to_webview(self, url, book_name, category, is_mobile,
                        parent_kind=None, parent_id=None):
        if license_mgr.is_expired:
            QMessageBox.warning(
                self, "授权已过期",
                "您的会员已过期，无法使用网页预览功能。\n"
                "请前往【个人中心】查看详情或联系管理员续费。")
            return

        self.preview.set_context(book_name, category, url, is_mobile,
                                 parent_kind=parent_kind, parent_id=parent_id)
        ok = self.preview.load_url(url)
        if not ok:
            ToastLabel(self, "⚠️ 后台正在执行其他预览/搜索任务，请稍后再试", "#F59E0B")

    # ================= 动作 =================
    def _on_action_clicked(self):
        rows = self.checked_payloads()
        if not rows:
            QMessageBox.warning(self, "提示", "请先勾选要处理的链接！")
            return
        if license_mgr.is_expired:
            QMessageBox.warning(self, "授权已过期", "您的会员已过期，无法使用该功能。")
            return
        self.on_action(rows)

    # ================= 生命周期 =================
    def release_preview_lock(self):
        """离开本页时调用：关闭预览、释放全局锁。表格数据保留。"""
        try:
            self.preview.reset_preview()
        except Exception as e:
            print(f"[SpiderBase] 释放预览锁失败: {e}")

    def closeEvent(self, event):
        self.release_preview_lock()
        super().closeEvent(event)
