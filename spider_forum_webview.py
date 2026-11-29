# spider_forum_webview.py
"""兼容层：原论坛页的预览容器已泛化为 spider_preview.SpiderPreviewPane。

新代码请直接使用：

    from spider_preview import SpiderPreviewPane, FORUM_PICK_BATCH_ID

保留本文件只是为了让旧的 `from spider_forum_webview import SpiderForumWebView`
（例如 main.py 的退出清理）继续可用。
"""
from spider_preview import (          # noqa: F401
    SpiderPreviewPane,
    FORUM_PICK_BATCH_ID,
    SITE_PICK_BATCH_ID,
)


class SpiderForumWebView(SpiderPreviewPane):
    """论坛页旧类名 → 通用预览面板（固定论坛批号）。"""

    def __init__(self, parent=None):
        super().__init__(
            parent,
            batch_id=FORUM_PICK_BATCH_ID,
            placeholder_text="双击链接，预览网页，拾取链接",
        )
