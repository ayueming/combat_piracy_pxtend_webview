# data_signals.py
"""写库层 → UI 的统一信号（唯一出口）。

解决的问题：
  以前每个面板各自接自己宿主的 `picked / saved_page / batch_saved` 信号，
  但 draft_links 的写入有 5 条链路（picker、插件 ws、搜索分发、文心、导入），
  任何一条没接上，面板就会「明明入库了却还有残留」。
  现在统一由写库函数发信号，UI 只监听这一处，新增链路不会再漏。

依赖方向：本模块只依赖 QtCore，不 import 任何业务模块，因此不会造成循环导入。
  link_ingest_service / 页面代码 → data_signals
  （ws_server / parser_service 的既有信号保持不动，主窗口刷新继续用它们）
"""
from PySide6.QtCore import QObject, Signal


class DataSignals(QObject):
    # 新草稿入库：参数 = draft_links.id
    draft_inserted = Signal(int)
    # 草稿集合发生了变化（解析改状态、被删除、被归档）：参数 = 受影响条数（粗略值，仅用于刷新）
    drafts_changed = Signal(int)
    # sites 表发生变化（归档、抓取写入）：参数 = 写入/新增条数（粗略值）
    sites_changed = Signal(int)


data_signals = DataSignals()


# ------------------------------------------------------------
# 便捷函数：写库代码直接调用，避免到处 import 弹射
# ------------------------------------------------------------
def notify_draft_inserted(db_id, count=1):
    try:
        data_signals.draft_inserted.emit(int(db_id))
    except (TypeError, ValueError):
        pass
    data_signals.drafts_changed.emit(int(count))


def notify_drafts_changed(count=1):
    data_signals.drafts_changed.emit(int(count))


def notify_sites_changed(count=1):
    data_signals.sites_changed.emit(int(count))
