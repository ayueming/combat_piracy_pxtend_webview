# page_search.py
import os
from plugin_bridge import bridge_signals
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QScrollArea, QFrame, QApplication)
from PySide6.QtCore import Qt

from qfluentwidgets import SimpleCardWidget  # ★ 引入 Fluent 卡片

from db_schema import ensure_schema
from ws_server import set_app_mode
from search_result_panel import SearchResultPanel, ToastLabel
from url_mobile_utils import resolve_is_mobile

# ★ 拆分出的两个子面板
from search_input_panel import SearchInputPanel
from search_task_panel import SearchTaskPanel


class SearchConsolePage(QWidget):
    def __init__(self, main_window=None):
        super().__init__()
        self.main_window = main_window
        self.current_batch_id = ""
        self.focus_window = None
        self.active_preview_db_id = None
        self._is_background_parsing = False

        ensure_schema()

        # ★ 新增：在这里调用队列的清理方法
        from search_task_queue import task_queue
        task_queue.init_cleanup()

        self.setup_ui()

        if self.result_panel.current_batch_id:
            self.current_batch_id = self.result_panel.current_batch_id
            # ★ 删除：current_context["batch_id"] = self.current_batch_id
            #   页面级状态已由 self.current_batch_id 持有，搜索归属显式经
            #   dispatch_search_task(book_name=..., batch_id=...) 传入，无需写全局

        bridge_signals.plugin_timeout.connect(self._on_plugin_timeout)

    def _on_plugin_timeout(self, business_name):
        ToastLabel(self, f"⚠️ {business_name}插件未连接，请检查浏览器是否打开", "#EF4444")

    def setup_ui(self):
        # ★ 修改点：不要直接覆盖，改用追加。并强制指定 QMessageBox 的白底黑字
        app = QApplication.instance()
        app.setStyleSheet(app.styleSheet() + """
            QToolTip {
                background-color: #FFFFFF;
                color: #374151;
                border: 1px solid #D1D5DB;
                border-radius: 4px;
                padding: 4px 8px;
                font-size: 12px;
            }
            QMessageBox {
                background-color: #FFFFFF;
            }
            QMessageBox QLabel {
                color: #374151;
                background-color: transparent;
            }
            QMessageBox QPushButton {
                background-color: #F3F4F6;
                border: 1px solid #D1D5DB;
                border-radius: 4px;
                padding: 5px 15px;
                color: #374151;
                min-width: 60px;
            }
            QMessageBox QPushButton:hover {
                background-color: #E5E7EB;
            }
        """)

        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(20, 12, 20, 20)
        main_layout.setSpacing(20)

        # ================= 左侧列（独立卡片） =================
        self.left_scroll = QScrollArea()
        self.left_scroll.setWidgetResizable(True)
        self.left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.left_scroll.setFrameShape(QFrame.NoFrame)
        self.left_scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        self.left_scroll.setMinimumWidth(380)
        self.left_scroll.setMaximumWidth(420)

        # ★ 修改点：不再使用 SimpleCardWidget，直接用透明的 QWidget
        left_panel = QWidget()
        left_panel.setStyleSheet("background: transparent;")  # 背景透明
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 10, 0)  # 右侧留 10px 间距，左边不留
        left_layout.setSpacing(15)

        # 1. 自动搜索面板（输入区）
        self.input_panel = SearchInputPanel(self)
        left_layout.addWidget(self.input_panel)

        # 2. 搜索队列面板
        self.task_panel = SearchTaskPanel(self)
        left_layout.addWidget(self.task_panel, 1)  # 占满剩余高度

        self.left_scroll.setWidget(left_panel)
        main_layout.addWidget(self.left_scroll, alignment=Qt.AlignLeft)

        # ================= 右侧列（独立卡片） =================
        self.result_panel = SearchResultPanel(self)
        self.result_panel.request_preview.connect(self._on_request_preview)
        self.result_panel.stats_updated.connect(self._on_stats_updated)

        main_layout.addWidget(self.result_panel, 1)

    def _on_stats_updated(self, stats):
        pass

    def _on_request_preview(self, db_id, raw_url, category, book_name, is_mobile=0):
        if not raw_url:
            return
        is_mobile = resolve_is_mobile(is_mobile, raw_url)
        self.active_preview_db_id = db_id

        # ★ 从 db_id 反查 batch_id（显式上下文的关键来源）
        batch_id = ""
        if db_id is not None:
            try:
                from db_config import get_conn
                conn = get_conn()
                try:
                    row = conn.execute(
                        "SELECT batch_id FROM draft_links WHERE id = ?", (db_id,)
                    ).fetchone()
                    if row:
                        batch_id = row[0] or ""
                finally:
                    conn.close()
            except Exception as e:
                print(f"[Preview] 查询 batch_id 失败: {e}")

        # ★ 高亮当前卡片
        if hasattr(self, 'result_panel') and self.result_panel:
            self.result_panel.update_preview_highlight()

        # ★ 复用已有窗口时，先更新上下文，再 load
        if getattr(self, 'focus_window', None) and self.focus_window.isVisible():
            self.focus_window.setWindowTitle(f"专注预览: {book_name or '未知作品'}")
            self.focus_window._preview_url = raw_url

            if hasattr(self.focus_window, "update_context"):
                self.focus_window.update_context(
                    book_name=book_name, category=category,
                    batch_id=batch_id, db_id=db_id,
                    preview_url=raw_url,   # ★ 复用窗口时来源链接也要跟着换
                )

            cur = int(bool(getattr(self.focus_window, "is_mobile", 0)))
            if int(bool(is_mobile)) != cur:
                self.focus_window.set_mobile_mode(is_mobile)
            # ★ 走 picker.load_url：它会用最新 ctx 重新生成提前注入脚本
            #   （直接 web_view.load 会沿用上一页的 batch_id / parent_url）
            self.focus_window.picker.load_url(raw_url)
            return

        # 全新窗口
        main_layout = self.layout()
        main_layout.removeWidget(self.result_panel)
        self.result_panel.setParent(None)

        from focus_preview_window import BaseFocusWindow
        BaseFocusWindow.launch(
            main_page=self,
            workbench_widget=self.result_panel,
            preview_url=raw_url,
            title=f"专注预览: {book_name or '未知作品'}",
            is_mobile=is_mobile,
            book_name=book_name,
            category=category,
            batch_id=batch_id,
            db_id=db_id,
        )

    def on_focus_window_closed(self):
        self.focus_window = None
        self.active_preview_db_id = None  # ★ 关闭时清空状态
        set_app_mode("idle")
        main_layout = self.layout()
        if main_layout.indexOf(self.result_panel) == -1:
            main_layout.addWidget(self.result_panel, 1)

        self.result_panel.refresh_tables()

        # ★ 新增：关闭预览后，清除所有卡片的高亮
        if hasattr(self, 'result_panel') and self.result_panel:
            self.result_panel.update_preview_highlight()

    def refresh_tables(self):
        if hasattr(self, 'result_panel') and self.result_panel:
            self.result_panel.refresh_tables()

    def load_books(self):
        """向后兼容：将刷新书籍请求代理给输入面板"""
        if hasattr(self, 'input_panel') and self.input_panel:
            self.input_panel.load_books()

    def on_book_changed(self, index=None):
        """向后兼容：将切换作品请求代理给输入面板"""
        if hasattr(self, 'input_panel') and self.input_panel:
            self.input_panel.on_book_changed(index)