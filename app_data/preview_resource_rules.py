# app_data/preview_resource_rules.py
"""预览场景下的第三方广告 / 统计域名拦截规则。

设计原则（很重要）：
  - 只按「域名」拦，不按「资源类型」一刀切。
    拦 image/media/font 这种类型级规则会把百度知道之类页面的 <img> 元素也打空，
    页面结构会退化成纯文字——所以预览这边绝不做类型级拦截。
  - 只拦第三方广告/统计域名；document / script / xhr / fetch 只要不在清单里就不动，
    首方资源（同域图片、正文、脚本）永远放行。
  - 命中判定用「等于或子域名」：hm.baidu.com 命中，baidu.com 本身不命中，
    所以百度知道、正常站点不会被误伤。

两段式清单：
  1. 内置 AD_HOST_SUFFIXES：已知的广告/统计/成人广告联盟，随程序一起更新；
  2. 外挂文件 ad_block_extra.txt（放在数据根目录，开发环境是 <项目>/data/，安装版在
     %LOCALAPPDATA%\\CombatPiracy\\），一行一个域名，# 开头是注释，改完即生效（5 秒内热加载），
     不用改代码、不用重启。

不知道要加什么域名时：看控制台里 `🚫 [AdBlock]` 那几行，它就是本次被拦的域名，
遇到同类站点再把新域名抄进外挂文件即可。
"""
import os
import threading
import time

from app_paths import get_data_root

EXTRA_BLOCK_FILE_NAME = "ad_block_extra.txt"

# 常用于盗文站/小说站的广告与统计域名（精确域名，匹配其子域名）
AD_HOST_SUFFIXES = (
    # ---- 国内统计 / 广告联盟 ----
    "hm.baidu.com",
    "pos.baidu.com",
    "cpro.baidu.com",
    "cbjs.baidu.com",
    "eclick.baidu.com",
    "union.360.cn",
    "s.360.cn",
    "p.360.cn",
    "cnzz.com",
    "umeng.com",
    "umengcloud.com",
    "alimama.com",
    "tanx.com",
    "mmstat.com",
    "mdsp.taobao.com",
    "simba.taobao.com",
    "miaozhen.com",
    "gridsum.com",
    "growingio.com",
    "sensorsdata.cn",
    "talkingdata.com",
    "51.la",
    "51yes.com",
    "51network.com",
    "vamaker.com",
    "adview.cn",
    "irs01.com",
    "irs09.com",
    "mediav.com",
    "yiqifa.com",
    "chanet.com.cn",
    "ll007.com",
    # ---- 海外 / 弹窗联盟（盗文站常见） ----
    "googlesyndication.com",
    "googletagmanager.com",
    "google-analytics.com",
    "googleadservices.com",
    "doubleclick.net",
    "adsterra.com",
    "popads.net",
    "popcash.net",
    "popmyads.com",
    "popunder.net",
    "propellerads.com",
    "onclickads.net",
    "onclckds.com",
    "onclckpro.com",
    "adcash.com",
    "hilltopads.net",
    "adnxs.com",
    "taboola.com",
    "outbrain.com",
    "criteo.com",
    "revcontent.com",
    "mgid.com",
    "media.net",
    "zedo.com",
    "yieldmo.com",
    "smartadserver.com",
    "rubiconproject.com",
    "pubmatic.com",
    "openx.net",
    "casalemedia.com",
    "sharethrough.com",
    "teads.tv",
    "2mdn.net",
    # ---- 成人 / 菠菜（博彩）广告联盟：盗文站小广告的主要来源 ----
    "juicyads.com",
    "juicyads.net",
    "exoclick.com",
    "exosrv.com",
    "exdynsrv.com",
    "realsrv.com",
    "trafficjunky.com",
    "adtng.com",
    "trafficfactory.biz",
    "trafficstars.com",
    "tsyndicate.com",
    "adspyglass.com",
    "adxpansion.com",
    "adnium.com",
    "ero-advertising.com",
    "plugrush.com",
    "clickadu.com",
    "clickadilla.com",
    "bidvertiser.com",
    "a-ads.com",
)


# ============================================================
# 外挂黑名单（热加载）
# ============================================================
_extra_lock = threading.Lock()
_extra_state = {
    "hosts": frozenset(),
    "mtime": None,
    "next_check": 0.0,
}
_EXTRA_RECHECK_SECONDS = 5.0


def get_extra_block_file_path() -> str:
    """外挂黑名单文件的完整路径（不存在也不影响运行）。"""
    try:
        return os.path.join(get_data_root(), EXTRA_BLOCK_FILE_NAME)
    except Exception:
        return ""


def _parse_extra_hosts(path):
    hosts = set()
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for raw in f:
                line = raw.split("#", 1)[0].strip().lower()
                if not line:
                    continue
                # 允许用户写成 *.abc.com / www.abc.com / abc.com
                line = line.replace("https://", "").replace("http://", "")
                line = line.split("/", 1)[0].strip().lstrip("*").lstrip(".").rstrip(".")
                if not line or " " in line or "\t" in line:
                    continue
                hosts.add(line)
    except OSError:
        return frozenset()
    return frozenset(hosts)


def get_extra_hosts() -> frozenset:
    """读取外挂黑名单；按 mtime 热加载，最多每 5 秒检查一次文件。

    注意：路径解析（get_data_root 会建目录）只在真正检查时才做，
    避免每个网络请求都去碰一次文件系统。
    """
    now = time.monotonic()
    with _extra_lock:
        if now < _extra_state["next_check"]:
            return _extra_state["hosts"]
        _extra_state["next_check"] = now + _EXTRA_RECHECK_SECONDS

        path = get_extra_block_file_path()
        if not path:
            _extra_state["mtime"] = None
            _extra_state["hosts"] = frozenset()
            return _extra_state["hosts"]

        try:
            mtime = os.path.getmtime(path)
        except OSError:
            _extra_state["mtime"] = None
            _extra_state["hosts"] = frozenset()
            return _extra_state["hosts"]

        if mtime != _extra_state["mtime"]:
            hosts = _parse_extra_hosts(path)
            _extra_state["mtime"] = mtime
            _extra_state["hosts"] = hosts
            if hosts:
                print(f"[AdBlock] 已加载外挂黑名单 {len(hosts)} 条：{path}")
        return _extra_state["hosts"]


# ============================================================
# 匹配
# ============================================================
def normalize_host(host: str) -> str:
    h = (host or "").strip().lower().rstrip(".")
    if h.startswith("www."):
        h = h[4:]
    return h


def _matches(h: str, suffixes) -> bool:
    for suffix in suffixes:
        if h == suffix or h.endswith("." + suffix):
            return True
    return False


def is_ad_host(host: str) -> bool:
    """host 命中内置清单或外挂黑名单（等于或为其子域名）返回 True。"""
    h = normalize_host(host)
    if not h:
        return False
    if _matches(h, AD_HOST_SUFFIXES):
        return True
    extra = get_extra_hosts()
    return bool(extra) and _matches(h, extra)
