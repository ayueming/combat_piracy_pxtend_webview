# spider_preview.py
"""抓取页左侧的预览面板（由原 SpiderForumWebView 泛化而来）。

职责：
  - 封装 PickerWebView，管理「当前要预览的链接 + 来源上下文」
  - 延迟创建 picker，避免抢锁失败直接废掉
  - 切换页面时彻底释放锁并清空

两个抓取页共用（站点抓取 / 论坛帖），差异只有批号与占位文案。
"""
from PySide6.QtCore import Qt, Signal, QUrl
from PySide6.QtWidgets import QWidget, QVBoxLayout, QLabel

from app_data import ALL_SUB_PLATFORMS
from picker_web_view import PickerWebView


SITE_PICK_BATCH_ID = "SPIDER_PICK"
FORUM_PICK_BATCH_ID = "SPIDER_FORUM_PICK"


class SpiderPreviewPane(QWidget):
    picked = Signal(dict)
    saved_page = Signal(dict)
    batch_saved = Signal(str)

    def __init__(self, parent=None, batch_id=SITE_PICK_BATCH_ID,
                 placeholder_text="双击链接，预览网页，拾取链接"):
        super().__init__(parent)

        self._batch_id = batch_id or SITE_PICK_BATCH_ID

        # 当前上下文
        self._book_name = ""
        self._category = "其他"
        self._url = ""
        self._is_mobile = 0
        # ★ 来源记录：中列来自 sites，右列卡片来自 draft_links
        self._parent_kind = None
        self._parent_id = None

        # PickerWebView 延迟到首次 load_url 才创建，避免抢锁失败直接废掉
        self._picker: PickerWebView | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._placeholder = QLabel(placeholder_text)
        self._placeholder.setAlignment(Qt.AlignCenter)
        self._placeholder.setStyleSheet(
            "QLabel { color: #9CA3AF; font-size: 14px; background: #F8FAFC; "
            "border: 1px dashed #E5E7EB; border-radius: 6px; padding: 40px; }"
        )
        layout.addWidget(self._placeholder)

    # ---------- 内部：ctx ----------
    def _build_ctx(self):
        books = []
        try:
            from db_config import get_conn
            conn = get_conn()
            books = [r[0] for r in conn.execute(
                "SELECT name FROM books ORDER BY name").fetchall()]
            conn.close()
        except Exception as e:
            print(f"[SpiderPreview] 加载 books 失败: {e}")

        return {
            "book_name": self._book_name,
            "category": self._category,
            "keyword": "",
            "batch_id": self._batch_id,
            "source_platform": self._category,
            "parent_url": self._url,
            "parent_kind": self._parent_kind or "",
            "parent_id": self._parent_id,
            "books": books,
            "categories": list(ALL_SUB_PLATFORMS),
            "is_mobile": self._is_mobile,
        }

    # ---------- 对外 ----------
    def set_context(self, book_name, category, url, is_mobile=0,
                    parent_kind=None, parent_id=None):
        self._book_name = book_name or ""
        self._category = category or "其他"
        self._url = url or ""
        self._is_mobile = int(bool(is_mobile))
        self._parent_kind = parent_kind or None
        self._parent_id = parent_id

    def load_url(self, url: str) -> bool:
        """返回 True 表示已发起加载；False 表示锁被占或 URL 无效。"""
        url = (url or "").strip()
        if not url:
            return False
        if not self._ensure_picker():
            return False

        # UA 同步（如果变了，下一次 load 生效）
        self._picker.set_mobile_mode(self._is_mobile)
        self._picker.load_url(url)
        return True

    def reset_preview(self):
        """切页离开时调用：彻底关闭 picker，释放锁，恢复占位。中/右列数据不受影响。"""
        if self._picker is None:
            return
        picker = self._picker
        self._picker = None

        try:
            picker.destroy_picker()  # deregister bridge + about:blank
        except Exception as e:
            print(f"[SpiderPreview] destroy_picker 失败: {e}")
        try:
            picker.release_lock()  # 清 app_state 全局锁
        except Exception as e:
            print(f"[SpiderPreview] release_lock 失败: {e}")

        try:
            self.layout().removeWidget(picker)
        except Exception:
            pass
        picker.deleteLater()

        try:
            self._placeholder.show()
        except RuntimeError:
            pass

    def release_lock(self):
        # closeEvent / 退出路径也用同一套彻底清理
        self.reset_preview()

    # ---------- 内部：延迟创建 ----------
    def _ensure_picker(self) -> bool:
        if self._picker is not None:
            return True

        picker = PickerWebView(
            self,
            context_provider=self._build_ctx,
            lock_mode="previewing",
            allow_change_book=True,
            allow_change_category=True,
            initial_is_mobile=self._is_mobile,
        )
        if not picker.is_locked_by_us():
            try:
                picker.web_view.stop()
                picker.web_view.setUrl(QUrl("about:blank"))
            except Exception:
                pass
            picker.deleteLater()
            return False

        # ★ 论坛/站点预览都先落草稿，由右侧卡片让用户确认再入库
        picker.set_write_policy("confirm")

        picker.picked.connect(self.picked.emit)
        picker.saved_page.connect(self.saved_page.emit)
        picker.batch_saved.connect(self.batch_saved.emit)

        ZOOM_FACTOR = 0.8

        def _apply_zoom(_ok=None):
            try:
                if getattr(picker, "web_view", None) is None:
                    return
                picker.web_view.setZoomFactor(ZOOM_FACTOR)
            except RuntimeError:
                pass
            except Exception as e:
                print(f"[SpiderPreview] setZoomFactor 失败: {e}")

        picker.web_view.loadStarted.connect(_apply_zoom)
        picker.web_view.loadFinished.connect(_apply_zoom)

        # ★ 只 hide，不 remove + deleteLater（否则切回来无法恢复占位）
        self._placeholder.hide()
        self.layout().addWidget(picker)
        self._picker = picker
        return True

    def closeEvent(self, event):
        self.release_lock()
        super().closeEvent(event)
