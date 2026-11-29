# page_spider.py
"""待抓取页面 —— Tab 容器。

两个子页现在共用 spider_base.SpiderBasePage 骨架：
  - 站点抓取（SpiderSitePage）：MODULE_SEARCH 分类
  - 论坛/网盘（SpiderForumPage）：MODULE_FORUM + MODULE_PANSITE 分类
"""
from PySide6.QtWidgets import QWidget, QVBoxLayout

from page_spider_site import SpiderPage as SpiderSitePage
from page_spider_forum import SpiderForumPage
from ui_components import GreenTabWidget


class SpiderPage(QWidget):
    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window
        self.setup_ui()

    def setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 10, 20, 20)
        layout.setSpacing(10)

        self.tabs = GreenTabWidget()

        self.site_page = SpiderSitePage(self.main_window)
        self.forum_page = SpiderForumPage(self.main_window)

        self.tabs.addTab(self.site_page, "盗文网站")
        self.tabs.addTab(self.forum_page, "论坛帖子/智能体等")

        self.tabs.currentChanged.connect(self._on_tab_changed)

        layout.addWidget(self.tabs)

    def _on_tab_changed(self, index: int):
        """内部 tab 切换：释放「非当前」页的 picker，当前页保持不动。"""
        current = self.tabs.widget(index)
        for page in (self.site_page, self.forum_page):
            if page is current:
                continue
            try:
                page.release_preview_lock()
            except Exception as e:
                print(f"[SpiderPage] 切 tab 释放预览锁失败: {e}")

    def refresh_data(self):
        for page in (self.site_page, self.forum_page):
            if hasattr(page, "refresh_data"):
                page.refresh_data()

    def refresh_table(self):
        self.refresh_data()

    def release_preview_lock(self):
        """离开整个抓取页：两页的预览都要释放。"""
        for page in (self.site_page, self.forum_page):
            try:
                page.release_preview_lock()
            except Exception as e:
                print(f"[SpiderPage] 释放预览锁失败: {e}")
