# spider_crawler.py
"""站点抓取：把「待抓取的页面」打开、取 HTML、抽章节链接。

加载策略（2024 重构）：
  1. goto 用 wait_until="commit"：只等响应头，不等广告/统计脚本。
  2. 再给 DOMContentLoaded 一个较短的等待窗口（超时就按当前 DOM 快照继续）。
  3. 抓取页只需 HTML 里的 <a>：拦掉图片/媒体/字体和第三方广告统计域名，
     首屏时间通常能从 30s+ 降到 2~5s。
  4. 每个 URL 最多尝试 SPIDER_MAX_ATTEMPTS 次，第一次失败自动重试一次。
  5. 每次导航都打印 commit/dom/total 耗时，便于对比「第一遍慢、第二遍快」。
"""
import time
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as PWTimeoutError

from browser_manager import BrowserManager
from rate_limiter import global_limiter
from spider_extractor import extract_chapters

from app_data.mobile_consts import DESKTOP_UA
from app_data.crawl_consts import (
    SPIDER_NAV_TIMEOUT_MS,
    SPIDER_DOM_READY_TIMEOUT_MS,
    SPIDER_SETTLE_MS,
    SPIDER_MAX_ATTEMPTS,
    SPIDER_BLOCK_RESOURCE_TYPES,
)
from app_data.preview_resource_rules import is_ad_host


def _install_request_filter(page, log):
    """拦掉拖慢首屏的资源：图片/媒体/字体 + 第三方广告统计域名。

    注意：这是抓取页，只需要 HTML 结构，不需要把页面还原给用户看，
    所以可以按资源类型拦截；预览窗口不要复用这套规则。
    """
    counter = {"blocked": 0}

    def _handler(route):
        try:
            req = route.request
            if req.resource_type in SPIDER_BLOCK_RESOURCE_TYPES:
                counter["blocked"] += 1
                route.abort()
                return
            if is_ad_host(urlparse(req.url).hostname or ""):
                counter["blocked"] += 1
                route.abort()
                return
        except Exception:
            pass
        try:
            route.continue_()
        except Exception:
            # 页面已关闭 / 请求已结束时 continue 会抛，直接忽略
            pass

    try:
        page.route("**/*", _handler)
    except Exception as e:
        log(f"请求过滤安装失败(忽略): {e}")
    return counter


def _attach_failure_logger(page, log):
    """把失败请求打到日志里（最多 10 条），用于定位「第一遍卡在哪」。"""
    seen = {"n": 0}

    def _on_failed(request):
        if seen["n"] >= 10:
            return
        seen["n"] += 1
        try:
            log(f"请求失败: {request.resource_type} {request.url[:120]} "
                f"({request.failure or 'unknown'})")
        except Exception:
            pass

    try:
        page.on("requestfailed", _on_failed)
    except Exception:
        pass


def _load_snapshot(page, url, log):
    """打开页面并取 HTML 快照，返回 (html, final_url)。"""
    t0 = time.time()
    page.goto(url, timeout=SPIDER_NAV_TIMEOUT_MS, wait_until="commit")
    t_commit = time.time() - t0

    dom_ready = True
    try:
        page.wait_for_load_state("domcontentloaded", timeout=SPIDER_DOM_READY_TIMEOUT_MS)
    except PWTimeoutError:
        dom_ready = False
    t_dom = time.time() - t0

    page.wait_for_timeout(SPIDER_SETTLE_MS)
    html = page.content()
    t_total = time.time() - t0

    log(f"导航耗时: commit={t_commit:.1f}s "
        f"dom={('%.1fs' % t_dom) if dom_ready else '超时(按当前DOM继续)'} "
        f"total={t_total:.1f}s html={len(html)}")

    return html, page.url


def crawl_sites(rows_to_crawl, on_progress=None):
    """
    抓取网页的入口函数。
    返回: (total_chapters, total_intros, failed_sites, all_results, stats)
      stats: [(book_name, category, domain, n, status), ...]
        - n      = 本链接有效 raw（页内去重后）= results 长度
        - status = "ok" / "failed"
    """
    total_chapters = 0
    total_intros = 0
    failed_sites = []  # 保留字段兼容调用方，不再填充
    all_results = []
    stats = []

    bm = BrowserManager.instance()

    def _do_crawl_in_browser():
        nonlocal total_chapters, total_intros, all_results, stats

        def log(msg):
            print(f"[CRAWL] {msg}", flush=True)

        log(">>> bm._ensure_started_impl start")
        bm._ensure_started_impl(minimized=False)
        log(">>> bm._ensure_started_impl done")

        context = bm._browser.contexts[0]
        log(f">>> got context, pages={len(context.pages)}")

        for db_id, book_name, cat, url, src_name, src_attr, is_mobile in rows_to_crawl:
            domain = urlparse(url).netloc or url
            log(f"=== 开始 {domain} ===")
            if on_progress:
                on_progress(f"加载中: {domain}")

            page = None
            cleanup = None      # ★ 移动端走新 context 时由 open_isolated_mobile_page 返回
            html_content = None
            page_url_snapshot = url
            n = 0
            status = "ok"
            try:
                global_limiter.wait()

                for attempt in range(1, SPIDER_MAX_ATTEMPTS + 1):
                    # 每次尝试都用新页面：超时页面可能已经处于半死状态
                    try:
                        if is_mobile:
                            page, cleanup = bm.open_isolated_mobile_page()
                        else:
                            page = context.new_page()
                            page.set_extra_http_headers({
                                "User-Agent": DESKTOP_UA,
                                "sec-ch-ua": '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"'
                            })

                        blocked = _install_request_filter(page, log)
                        _attach_failure_logger(page, log)

                        log(f"第 {attempt}/{SPIDER_MAX_ATTEMPTS} 次加载: {url}")
                        html_content, page_url_snapshot = _load_snapshot(page, url, log)
                        log(f"本次拦截请求数: {blocked['blocked']}")

                        # 取到内容就立即关闭，不跨 CPU 密集区
                        if cleanup:
                            try:
                                cleanup()
                            except Exception as e:
                                log(f"cleanup 异常(已忽略): {e}")
                            cleanup = None
                            page = None
                        else:
                            try:
                                page.close(run_before_unload=False)
                            except Exception as e:
                                log(f"page.close 异常(已忽略): {e}")
                            page = None
                        break
                    except Exception as e:
                        log(f"❌ 第 {attempt} 次加载失败: {e}")
                        # 先回收这次尝试的页面/上下文，再决定是否重试
                        if cleanup:
                            try:
                                cleanup()
                            except Exception:
                                pass
                            cleanup = None
                            page = None
                        elif page is not None:
                            try:
                                page.close()
                            except Exception:
                                pass
                            page = None

                        if attempt >= SPIDER_MAX_ATTEMPTS:
                            raise
                        log("↻ 准备重试（新页面，重新走 commit）...")
                        global_limiter.wait()

                if html_content is None:
                    raise RuntimeError("未取得页面内容")

                soup = BeautifulSoup(html_content, "html.parser")
                seen_codes = set()
                c_count, i_count, results = extract_chapters(
                    soup, page_url_snapshot, book_name, cat,
                    src_name, db_id, seen_codes,
                    is_mobile=is_mobile,
                )
                log(f"提取完成 c={c_count} i={i_count} n={len(results)}")

                if c_count == 0 and i_count == 0:
                    log("0 条命中，DOM 解剖：查找含 '第1章' 的 <a>")
                    found_a = False
                    for a_tag in soup.find_all("a"):
                        if "第1章" in a_tag.text:
                            log(f"找到 <a> 含 '第1章': {str(a_tag)[:200]}")
                            log(f"  href = {a_tag.get('href')}")
                            found_a = True
                            break
                    if not found_a:
                        log("整个页面无 <a> 含 '第1章'")

                total_chapters += c_count
                total_intros += i_count
                all_results.extend(results)
                n = len(results)
                log(f"累计完成 n={n}")

            except Exception as e:
                status = "failed"
                n = 0
                import traceback
                log(f"❌ 抓取异常: {e}")
                print(traceback.format_exc(), flush=True)
                global_limiter.penalize(2.0)
            finally:
                # ★ 优先 cleanup（关闭整个 context），其次 page.close 兜底
                if cleanup:
                    try:
                        log("finally: cleanup (close context)")
                        cleanup()
                        log("finally: cleanup OK")
                    except Exception as e:
                        log(f"finally: cleanup 异常(已忽略): {e}")
                elif page is not None:
                    try:
                        log("finally: 兜底 close page")
                        page.close()
                        log("finally: close OK")
                    except Exception as e:
                        log(f"finally: close 异常(已忽略): {e}")
                stats.append((book_name or "未关联", cat, domain, n, status))
                log(f"=== 完成 {domain} status={status} n={n} ===\n")

        log(">>> 全部 rows 处理完毕，准备返回")

    try:
        bm.run_in_browser_thread(_do_crawl_in_browser)
    except Exception as e:
        print(f"⚠️ [SpiderCrawler] 浏览器排队解析失败: {e}")
        for row in rows_to_crawl:
            db_id, book_name, cat, url, src_name, src_attr = row[:6]  # 兼容 6/7 元组
            domain = urlparse(url).netloc or url
            stats.append((book_name or "未关联", cat, domain, 0, "failed"))

    return total_chapters, total_intros, failed_sites, all_results, stats
