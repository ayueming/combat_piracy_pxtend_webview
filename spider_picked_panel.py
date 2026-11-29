# spider_picked_panel.py
"""抓取页下半区：拾取结果面板（由原 SpiderForumResultPanel 泛化）。

数据来源：全库 draft_links 中 attr='手动获取' 且 crawl_status != PENDING 的记录。
刷新时机：不再依赖宿主逐个转发信号，统一监听 data_signals（写库层广播），
          所以无论是 picker、插件、搜索分发还是导入写进来的草稿，都会立刻出现。

宿主只需提供：
  - preview_loader(db_id, url, category, book_name, is_mobile)：双击卡片时的预览入口
  - main_page（可选）：卡片高亮 / 后台解析状态用
"""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel,
                               QPushButton, QMessageBox)

from db_config import get_conn
from data_signals import data_signals
from parser_service import parser_signals, trigger_parse
from search_batch_queries import get_batch_tables
from search_result_panel import CardListWidget, ToastLabel
from ui_card_base import get_card_status
from link_ingest_service import archive_batch_by_ids


PICK_ORIGIN_MANUAL = "手动获取"


class PickedResultPanel(QWidget):
    """给 CardListWidget / DataCard 提供 parent_panel 契约。"""

    def __init__(self, parent_page, preview_loader=None):
        super().__init__(parent_page)
        self.parent_page = parent_page
        self.main_page = getattr(parent_page, "main_window", None) or parent_page
        self._preview_loader = preview_loader
        self._books_data = {}
        self._load_books()
        self.setup_ui()

        parser_signals.parse_finished.connect(self._on_parse_finished)
        parser_signals.parse_single_finished.connect(self._on_single_parse_finished)

        # ★ 合并刷新：一次入库可能连发多个信号，统一延后刷一次
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(0)
        self._refresh_timer.timeout.connect(self.refresh_tables)

        # ★ 统一信号：写库层广播，任何一个入口插入/变更草稿都会刷新
        data_signals.draft_inserted.connect(self._on_data_changed)
        data_signals.drafts_changed.connect(self._on_data_changed)

    def _on_data_changed(self, *_args):
        try:
            if not self._refresh_timer.isActive():
                self._refresh_timer.start()
        except RuntimeError:
            pass

    def setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        # 顶部栏
        top = QHBoxLayout()
        top.setContentsMargins(8, 6, 8, 0)

        title = QLabel("拾取结果")
        title.setStyleSheet(
            "QLabel { font-size: 14px; font-weight: bold; color: #111827; border: none; }")
        top.addWidget(title)
        top.addStretch()

        self.btn_parse = QPushButton("解析本次拾取")
        self.btn_parse.setFixedHeight(26)
        self.btn_parse.setStyleSheet(
            "QPushButton { background: #FEF3C7; color: #D97706; border: 1px solid #F59E0B; "
            "border-radius: 4px; font-size: 12px; font-weight: bold; padding: 0 10px; } "
            "QPushButton:hover { background: #FDE68A; } "
            "QPushButton:disabled { background: #F3F4F6; color: #9CA3AF; border-color: #E5E7EB; }")
        self.btn_parse.setCursor(Qt.PointingHandCursor)
        self.btn_parse.clicked.connect(self.trigger_parse)
        top.addWidget(self.btn_parse)

        layout.addLayout(top)

        # 卡片列表
        self.card_list = CardListWidget(self, "actionable")
        layout.addWidget(self.card_list, 1)

    # ---------- books ----------
    def _load_books(self):
        self._books_data = {}
        conn = get_conn()
        try:
            for b in conn.execute("SELECT id, name, pen_name, aliases FROM books ORDER BY name"):
                self._books_data[b[0]] = {"name": b[1], "pen_name": b[2], "aliases": b[3]}
        finally:
            conn.close()

    @property
    def books_data(self):
        if not self._books_data:
            self._load_books()
        return self._books_data

    # ---------- 刷新 ----------
    def refresh_tables(self):
        self._load_books()

        try:
            all_tables = get_batch_tables("ALL")
        except Exception as e:
            print(f"[PickedPanel] 全库查询失败: {e}")
            all_tables = {}

        # ---- 1. 卡片：全库所有 manual，且 crawl_status != PENDING ----
        all_records = (
                list(all_tables.get("tab1_todo", []))
                + list(all_tables.get("tab2_pending", []))
                + list(all_tables.get("tab3_archive", []))
        )
        records = [
            r for r in all_records
            if len(r) > 13
               and r[13] == PICK_ORIGIN_MANUAL
               and get_card_status(r) != "待解析"
        ]

        seen, uniq = set(), []
        for r in records:
            if r[0] in seen:
                continue
            seen.add(r[0])
            uniq.append(r)
        self.card_list.set_data(uniq)

        # ---- 2. 按钮：全库 manual 中存在 PENDING ----
        has_pending_manual = any(
            len(r) > 13
            and r[13] == PICK_ORIGIN_MANUAL
            and get_card_status(r) == "待解析"
            for r in all_tables.get("tab2_pending", [])
        )
        self.btn_parse.setEnabled(has_pending_manual)

    # ---------- 卡片动作 ----------
    def _card_action(self, card_widget, db_id, action_data, action_type):
        if action_type == "keep":
            category = action_data.split(":")[1] if action_data and ":" in action_data else "其他"
            inserted, _, _ = archive_batch_by_ids([(db_id, category)], [], [])
            if inserted > 0:
                ToastLabel(self, "✅ 已成功入库", "#10B981")
            else:
                ToastLabel(self, "ℹ️ 该链接已在库，已跳过", "#6B7280")
        elif action_type == "black":
            archive_batch_by_ids([], [], [db_id])
            ToastLabel(self, "🚫 已加入黑名单", "#EF4444")
        elif action_type == "drop":
            archive_batch_by_ids([], [db_id], [])
            ToastLabel(self, "⏭️ 已忽略", "#6B7280")

        card_widget.smooth_disappear()
        QTimer.singleShot(310, self.refresh_tables)

        # 顺手通知盗版链接库刷新
        try:
            mw = getattr(self.parent_page, "main_window", None)
            if mw and hasattr(mw, "links_page"):
                mw.links_page.refresh_table()
        except Exception:
            pass

    # ---------- 卡片链接双击 → 左列 WebView ----------
    def _preview_card_url(self, db_id, raw_url, category, book_name="", is_mobile=0):
        if self._preview_loader:
            self._preview_loader(db_id, raw_url, category, book_name, is_mobile)
            return
        loader = getattr(self.parent_page, "load_to_webview", None)
        if loader:
            loader(raw_url, book_name, category, is_mobile,
                   parent_kind="draft", parent_id=db_id)

    # ---------- 分页钩子（不用，空实现即可）----------
    def update_pagination_ui(self, current_list_widget):
        pass

    # ---------- 解析 ----------
    def trigger_parse(self):
        if getattr(self.parent_page, "_is_background_parsing", False):
            return
        self.parent_page._is_background_parsing = True
        self.btn_parse.setText("解析中...")
        self.btn_parse.setEnabled(False)
        try:
            # 全库、只解析手动拾取的 pending
            trigger_parse(None, only_manual=True)
        except Exception as e:
            print(f"[PickedPanel] 触发解析失败: {e}")
            self.parent_page._is_background_parsing = False
            self.btn_parse.setText("解析本次拾取")
            self.refresh_tables()

    def _on_parse_finished(self, success, batch_id=None):
        if not hasattr(self.parent_page, "_is_background_parsing"):
            return
        self.parent_page._is_background_parsing = False
        self.btn_parse.setText("解析本次拾取")
        self.refresh_tables()

    def _on_single_parse_finished(self, success, db_id):
        self.refresh_tables()
        if not success:
            ToastLabel(self, "⚠️ 单条解析失败，已留在待解析", "#F59E0B")
