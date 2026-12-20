"""公众号监控扩展 — 完整功能模块。

职责:
  - 公众号源管理: 通过 wewe-rss 的 tRPC 接口添加/删除公众号源(粘贴文章链接即可)
  - 文章抓取: 读 wewe-rss 的 JSON Feed
  - 去重: 状态持久化到 data_dir(避免重复推送历史文章)
  - AI 总结: 复用工程现有的 AI provider(即 AI 复盘用的模型), 未配置时原文直发
  - 推送: 企业微信自建应用 markdown 消息(免费、不限次数)
  - 定时监控: 后台线程每 15 分钟检查新文章, 自动总结并推送

配置项(通过 app.config.settings, 对应环境变量):
  WECOM_CORP_ID / WECOM_CORP_SECRET / WECOM_AGENT_ID / WECOM_TO_USER
  WEWE_BASE_URL / WEWE_AUTH_CODE
  AI_*(复用工程现有 AI 配置: ai_base_url / ai_api_key / ai_model)
  WECHAT_MONITOR_INTERVAL_SEC / WECHAT_MONITOR_ENABLED
"""
from __future__ import annotations

import html as _html
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.extensions import (
    BACKEND_EXTENSION_API_VERSION,
    BackendExtensionRegistrar,
    ExtensionContext,
)

logger = logging.getLogger(__name__)

EXTENSION_ID = "wechat.monitor"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION

router = APIRouter(prefix="/api/wechat-monitor", tags=["wechat-monitor"])

# 企业微信接口
_WECOM_TOKEN_URL = "https://qyapi.weixin.qq.com/cgi-bin/gettoken"
_WECOM_SEND_URL = "https://qyapi.weixin.qq.com/cgi-bin/message/send"
_WECOM_TOKEN_EXPIRE = 7200 - 300
_WECOM_TOKEN_CACHE: dict[str, Any] = {"token": None, "expire_at": 0.0}

# 正文送入大模型 / 原文直发的截断长度
_BODY_MAX_CHARS = 6000
_RAW_BODY_MAX_CHARS = 4000

# 状态文件与后台线程(懒初始化, 避免 import 期无 data_dir)
_DATA_DIR: Path | None = None
_STATE: dict[str, Any] = {"seen": {}}
_STATE_LOCK = threading.Lock()
_MONITOR_THREAD: threading.Thread | None = None
_STOP_EVENT = threading.Event()
_LAST_RUN: dict[str, Any] = {"ts": 0.0, "new_count": 0, "error": None}


# ── 基础工具 ───────────────────────────────────────────────
def _strip_html(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = _html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _escape_md(text: str) -> str:
    return re.sub(r"([\\`*_{}\[\]()#+\-.!>])", r"\\\1", text or "")


def _settings():
    from app.config import settings

    return settings


def _state_file() -> Path:
    assert _DATA_DIR is not None, "data_dir 未初始化"
    return _DATA_DIR / "wechat_monitor_state.json"


def _load_state() -> dict[str, Any]:
    global _STATE
    if _DATA_DIR is None:
        return _STATE
    f = _state_file()
    if f.exists():
        try:
            with _STATE_LOCK:
                _STATE = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            _STATE = {"seen": {}}
    return _STATE


def _save_state() -> None:
    if _DATA_DIR is None:
        return
    f = _state_file()
    with _STATE_LOCK:
        f.write_text(json.dumps(_STATE, ensure_ascii=False, indent=2), encoding="utf-8")


# ── wewe-rss 客户端 ────────────────────────────────────────
def _wewe_headers() -> dict[str, str]:
    s = _settings()
    headers: dict[str, str] = {}
    if getattr(s, "wewe_auth_code", ""):
        headers["Authorization"] = s.wewe_auth_code
    return headers


def list_feed_sources() -> list[dict]:
    """GET /feeds/ 列出所有公众号源。"""
    s = _settings()
    with httpx.Client(timeout=30) as client:
        r = client.get(f"{s.wewe_base_url}/feeds/", headers=_wewe_headers())
        r.raise_for_status()
        return r.json()


def fetch_feed(feed_id: str, limit: int = 10) -> dict:
    """GET /feeds/{id}.json 抓取单个源。"""
    s = _settings()
    with httpx.Client(timeout=30) as client:
        r = client.get(
            f"{s.wewe_base_url}/feeds/{feed_id}.json",
            params={"limit": limit, "mode": "fulltext"},
            headers=_wewe_headers(),
        )
        r.raise_for_status()
        return r.json()


def _trpc_call(procedure: str, input_data: Any) -> Any:
    """调 wewe-rss 的 tRPC 接口(mutation)。"""
    s = _settings()
    url = f"{s.wewe_base_url}/trpc/{procedure}"
    headers = _wewe_headers()
    headers["Content-Type"] = "application/json"
    # tRPC v10 标准 mutation 请求体: {"0": input} 或 {"json": input}
    payload = {"json": input_data}
    with httpx.Client(timeout=30) as client:
        r = client.post(url, json=payload, headers=headers)
        r.raise_for_status()
        data = r.json()
    # tRPC 返回结构: {result: {data: ...}} 或 {result: {data: {json: ...}}}
    result = data.get("result", {})
    inner = result.get("data", result)
    if isinstance(inner, dict) and "json" in inner:
        return inner["json"]
    if isinstance(inner, dict) and "data" in inner:
        return inner["data"]
    return inner


def add_feed_by_link(wxs_link: str) -> dict:
    """通过文章分享链接添加公众号源: getMpInfo → feed.add → refreshArticles。"""
    wxs_link = wxs_link.strip()
    if not wxs_link.startswith("https://mp.weixin.qq.com/s/"):
        raise ValueError("链接必须是公众号文章分享链接(https://mp.weixin.qq.com/s/...)")

    info_list = _trpc_call("platform.getMpInfo", {"wxsLink": wxs_link})
    if not info_list or not info_list[0]:
        raise ValueError("无法解析该链接, 请检查是否正确(可能需先在 wewe-rss 后台扫码绑定微信读书)")

    item = info_list[0]
    mp_id = item["id"]
    _trpc_call(
        "feed.add",
        {
            "id": mp_id,
            "mpName": item.get("name", ""),
            "mpCover": item.get("cover", ""),
            "mpIntro": item.get("intro", ""),
            "updateTime": item.get("updateTime", int(time.time())),
            "status": 1,
        },
    )
    # 触发拉取历史文章(异步刷新)
    try:
        _trpc_call("feed.refreshArticles", {"mpId": mp_id})
    except Exception as e:
        logger.warning("刷新文章失败(不影响添加): %s", e)

    return {"id": mp_id, "name": item.get("name", ""), "cover": item.get("cover", "")}


def remove_feed(feed_id: str) -> str:
    """删除公众号源。"""
    _trpc_call("feed.delete", feed_id)
    return feed_id


def get_all_articles(limit: int = 10) -> list[dict]:
    """拉取所有源的最新文章, 标准化后返回。"""
    articles: list[dict] = []
    sources = list_feed_sources()
    for src in sources:
        feed_id = src.get("id")
        if not feed_id:
            continue
        try:
            feed = fetch_feed(feed_id, limit=limit)
        except Exception as e:
            logger.warning("拉取 feed %s 失败: %s", src.get("name", feed_id), e)
            continue
        for item in feed.get("items", []):
            aid = item.get("id") or ""
            url = item.get("url") or (f"https://mp.weixin.qq.com/s/{aid}" if aid else "")
            articles.append({
                "id": aid,
                "title": (item.get("title") or "").strip(),
                "url": url,
                "account_name": (feed.get("title") or src.get("name") or "公众号").strip(),
                "published": item.get("date_published") or item.get("date_modified") or "",
                "content_html": (item.get("content_html") or "").strip(),
                "content_text": (item.get("content_text") or "").strip(),
            })
    return articles


# ── 企业微信推送 ───────────────────────────────────────────
def _wecom_token() -> str:
    now = time.time()
    if _WECOM_TOKEN_CACHE["token"] and now < _WECOM_TOKEN_CACHE["expire_at"]:
        return _WECOM_TOKEN_CACHE["token"]
    s = _settings()
    params = {"corpid": s.wecom_corp_id, "corpsecret": s.wecom_corp_secret}
    with httpx.Client(timeout=15) as client:
        r = client.get(_WECOM_TOKEN_URL, params=params)
        r.raise_for_status()
        data = r.json()
    if data.get("errcode") != 0:
        raise RuntimeError(f"获取企业微信 token 失败: {data}")
    _WECOM_TOKEN_CACHE["token"] = data["access_token"]
    _WECOM_TOKEN_CACHE["expire_at"] = now + _WECOM_TOKEN_EXPIRE
    return _WECOM_TOKEN_CACHE["token"]


def _wecom_send_markdown(markdown: str) -> None:
    s = _settings()
    token = _wecom_token()
    payload = {
        "touser": s.wecom_to_user,
        "msgtype": "markdown",
        "agentid": int(s.wecom_agent_id),
        "markdown": {"content": markdown},
    }
    url = f"{_WECOM_SEND_URL}?access_token={token}"
    with httpx.Client(timeout=15) as client:
        r = client.post(url, json=payload)
        r.raise_for_status()
        data = r.json()
    if data.get("errcode") != 0:
        if data.get("errcode") in (40014, 42001):
            _WECOM_TOKEN_CACHE["token"] = None
            _WECOM_TOKEN_CACHE["expire_at"] = 0.0
        raise RuntimeError(f"企业微信发送失败: {data}")


# ── AI 总结（复用工程现有 AI provider，即 AI 复盘用的模型） ──
def _summarize(title: str, content: str) -> str:
    """用工程现有的 AI 模型（generate_ai_text）总结文章。

    复用 settings.ai_base_url / ai_api_key / ai_model（即 AI 复盘用的 deepseek 等）。
    """
    import asyncio

    from app.services.ai_provider import ai_configured, generate_ai_text

    if not ai_configured():
        raise RuntimeError("AI 未配置（请在 AI 设置页配置 API Key）")

    body = _strip_html(content) or title
    prompt = (
        "你是专业财经内容编辑。请阅读下面的公众号文章，"
        "用中文提炼出核心观点与关键结论，输出 3~6 条要点，"
        "每条一句话，语气客观、信息密度高，不要客套话，不要重复标题。\n\n"
        f"【文章标题】{title}\n\n【正文】{body[:_BODY_MAX_CHARS]}"
    )
    messages = [
        {"role": "system", "content": "你是专业、客观的中文财经内容摘要助手。"},
        {"role": "user", "content": prompt},
    ]
    try:
        text = asyncio.run(generate_ai_text(messages, temperature=0.3, max_tokens=1200))
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"AI 总结失败: {e}")
    return (text or "").strip() or title


# ── 核心: 检查并推送新文章 ─────────────────────────────────
def _build_markdown(account: str, title: str, body: str, url: str, summarized: bool) -> str:
    tag = "摘要" if summarized else "原文"
    return (
        f"### 📰 {_escape_md(account)} 更新（{tag}）\n"
        f"> **{_escape_md(title)}**\n\n"
        f"{body}\n\n"
        f"[查看原文]({url})"
    )


def check_and_push(use_ai: bool | None = None) -> dict:
    """检查所有源的新文章, 总结(可选)并推送。返回本轮结果统计。"""
    s = _settings()
    if not (s.wecom_corp_id and s.wecom_corp_secret and s.wecom_agent_id):
        raise RuntimeError("企业微信参数未配置(wecom_corp_id/wecom_corp_secret/wecom_agent_id)")

    if use_ai is None:
        from app.services.ai_provider import ai_configured

        use_ai = ai_configured()

    state = _load_state()
    seen = state.setdefault("seen", {})

    articles = get_all_articles(limit=10)
    new_articles = [a for a in articles if a["id"] and a["id"] not in seen]

    pushed = 0
    errors: list[str] = []
    for a in new_articles:
        try:
            raw_body = a["content_html"] or a["content_text"] or ""
            if use_ai:
                body = _summarize(a["title"], raw_body)
                summarized = True
            else:
                body = _strip_html(raw_body) or a["title"]
                body = body[:_RAW_BODY_MAX_CHARS]
                summarized = False
            markdown = _build_markdown(a["account_name"], a["title"], body, a["url"], summarized)
            _wecom_send_markdown(markdown)
            seen[a["id"]] = a["published"]
            pushed += 1
        except Exception as e:
            logger.error("推送失败 [%s] %s: %s", a["account_name"], a["title"], e)
            errors.append(f"{a['account_name']}: {a['title']} ({e})")
            # 推送失败不标记已见, 下次重试
            continue

    _save_state()

    _LAST_RUN["ts"] = time.time()
    _LAST_RUN["new_count"] = len(new_articles)
    _LAST_RUN["error"] = "; ".join(errors) if errors else None

    return {
        "checked": len(articles),
        "new_count": len(new_articles),
        "pushed": pushed,
        "errors": errors,
    }


def baseline() -> int:
    """把当前所有文章标记为已见, 避免首次推送历史文章。"""
    articles = get_all_articles(limit=10)
    state = _load_state()
    seen = state.setdefault("seen", {})
    for a in articles:
        if a["id"]:
            seen[a["id"]] = a["published"]
    _save_state()
    return len(articles)


# ── 后台定时监控线程 ───────────────────────────────────────
def _monitor_loop(interval_sec: int) -> None:
    logger.info("公众号监控后台线程启动, 每 %d 秒检查一次", interval_sec)
    while not _STOP_EVENT.is_set():
        try:
            check_and_push(use_ai=None)
        except Exception as e:
            logger.warning("公众号监控检查失败: %s", e)
        _STOP_EVENT.wait(interval_sec)


def _start_monitor_thread() -> None:
    global _MONITOR_THREAD
    s = _settings()
    if not getattr(s, "wechat_monitor_enabled", True):
        return
    if _MONITOR_THREAD and _MONITOR_THREAD.is_alive():
        return
    interval = int(getattr(s, "wechat_monitor_interval_sec", 900) or 900)
    _STOP_EVENT.clear()
    _MONITOR_THREAD = threading.Thread(
        target=_monitor_loop, args=(interval,), daemon=True, name="wechat-monitor"
    )
    _MONITOR_THREAD.start()


# ── API 模型与路由 ─────────────────────────────────────────
class AddFeedIn(BaseModel):
    link: str


class CheckIn(BaseModel):
    use_ai: bool | None = None


@router.get("/sources")
def get_sources() -> dict:
    try:
        sources = list_feed_sources()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"拉取 wewe-rss 公众号源失败: {e}")
    return {"items": sources}


@router.post("/sources")
def add_source(body: AddFeedIn) -> dict:
    try:
        feed = add_feed_by_link(body.link)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"添加公众号源失败: {e}")
    return {"ok": True, "feed": feed}


@router.delete("/sources/{feed_id}")
def delete_source(feed_id: str) -> dict:
    try:
        remove_feed(feed_id)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"删除公众号源失败: {e}")
    return {"ok": True, "id": feed_id}


@router.get("/status")
def get_status() -> dict:
    from app.services.ai_provider import ai_configured

    s = _settings()
    return {
        "enabled": bool(getattr(s, "wechat_monitor_enabled", True)),
        "interval_sec": int(getattr(s, "wechat_monitor_interval_sec", 900) or 900),
        "wecom_configured": bool(s.wecom_corp_id and s.wecom_corp_secret and s.wecom_agent_id),
        "ai_configured": ai_configured(),
        "wewe_base_url": s.wewe_base_url,
        "seen_count": len(_load_state().get("seen", {})),
        "last_run": _LAST_RUN,
        "thread_running": bool(_MONITOR_THREAD and _MONITOR_THREAD.is_alive()),
    }


@router.post("/check")
def trigger_check(body: CheckIn | None = None) -> dict:
    """手动触发一次检查(默认 AI 总结, 可传 use_ai=false 原文直发)。"""
    use_ai = body.use_ai if body else None
    try:
        result = check_and_push(use_ai=use_ai)
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True, **result}


@router.post("/baseline")
def trigger_baseline() -> dict:
    try:
        n = baseline()
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True, "marked": n}


@router.post("/test-push")
def test_push() -> dict:
    """测试企业微信推送通道是否通。"""
    s = _settings()
    if not (s.wecom_corp_id and s.wecom_corp_secret and s.wecom_agent_id):
        raise HTTPException(status_code=400, detail="企业微信参数未配置")
    try:
        _wecom_send_markdown("### ✅ 公众号监控已就绪\n\n这是一条测试消息, 说明企业微信推送链路正常。")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"企业微信推送失败: {e}")
    return {"ok": True}


# ── 扩展注册 ───────────────────────────────────────────────
def setup(registrar: BackendExtensionRegistrar) -> None:
    registrar.include_router(router)


def startup(context: ExtensionContext) -> None:
    global _DATA_DIR
    _DATA_DIR = context.data_dir
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    _load_state()
    try:
        _start_monitor_thread()
    except Exception as e:
        logger.warning("公众号监控后台线程启动失败: %s", e)
