#!/usr/bin/env python3
"""
architecture.snu.ac.kr (SNU DAAE) 새 공지를 감지해 Slack/Notion으로 알림을 보내는 폴링 스크립트입니다.

2026년 사이트 개편 안내
- 기존 사이트는 WordPress였고 이 봇은 WordPress REST API(/wp-json/wp/v2/posts)를 사용했습니다.
- 사이트가 SPA(Single Page App)로 전면 재구축되면서 /wp-json API가 사라졌고,
  새 공지 데이터는 아래 JSON API로 제공됩니다.
      POST https://architecture.snu.ac.kr/rest/activities/getPosts
      body: {"page": 1, "category": "notice", "search": ""}
      resp: {"err": 0, "list": [{"idx", "category3", "title", "post_date"}, ...]}
  글 링크는 https://architecture.snu.ac.kr/post/{id} 형식입니다.
- post_date는 'YYYY.MM.DD'(날짜만, 시간 없음)이고 id는 날짜순으로 단조증가하지 않으므로,
  중복 알림 방지는 "이미 본 글 id 집합(seen_ids)"으로 처리합니다.

실행 예시
  1) 최초 기준점만 저장(스팸 방지): python3 bot.py --init
  2) 평상시 실행(새 글 있으면 전송): python3 bot.py
  3) 전송 없이 출력만(dry-run):     python3 bot.py --dry-run
  4) 최신 글 1건 테스트 전송:        python3 bot.py --test-latest
  5) Slack 연결 확인:               python3 bot.py --ping
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    from notion_client import Client
except ImportError:
    Client = None  # type: ignore[assignment, misc]


# 새 SPA 사이트의 공지 API. 같은 origin의 상대경로로 호출됩니다.
NOTICES_PATH = "/rest/activities/getPosts"
# Keep the storage key stable across the API migration.
NOTICE_STATE_PATH = "/rest/activities/getNotices"
# 글 상세 페이지(SPA 클라이언트 라우트). 링크 생성에 사용합니다.
POST_PATH = "/post"

# seen_ids가 무한정 커지지 않도록 보관 상한(가장 큰 id 기준 최신 N개만 유지).
MAX_SEEN_IDS = 2000

# 페이지네이션 안전 상한. 오작동하거나 무한히 페이지를 내려주는 API가 있어도
# fetch_all_new_notices가 무한 루프에 빠지지 않도록 하는 하드 캡입니다.
MAX_FETCH_PAGES = 10


def _parse_bool(value: Optional[str], *, default: bool = False) -> bool:
    if value is None:
        return default
    v = value.strip().lower()
    if v in {"1", "true", "t", "yes", "y", "on"}:
        return True
    if v in {"0", "false", "f", "no", "n", "off"}:
        return False
    return default


def _clean_text(text: str) -> str:
    """제목에 HTML 엔티티/태그가 섞여 있을 수 있어 보기 좋게 정리합니다."""
    t = html.unescape(text or "")
    t = re.sub(r"<[^>]+>", "", t)  # 매우 단순한 tag strip
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slack_escape(text: str) -> str:
    """Slack mrkdwn 링크 텍스트에서 깨질 수 있는 문자들을 최소한으로 이스케이프합니다."""
    t = text or ""
    t = t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    t = t.replace("|", "｜")  # 링크 텍스트 구분자 충돌 방지
    return t


def _format_post_date(post_date: str) -> str:
    """'2026.06.08' -> '2026. 6. 8.' (한국어 날짜 표기). 파싱 실패 시 원문 그대로."""
    s = (post_date or "").strip()
    m = re.match(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})", s)
    if not m:
        return s
    y, mo, d = (int(g) for g in m.groups())
    return f"{y}. {mo}. {d}."


_KST = timezone(timedelta(hours=9))


# ──────────────────────────────────────────────────────────────────────────
# 공지(post) 데이터 정규화
# ──────────────────────────────────────────────────────────────────────────
def _post_link(base_url: str, post_id: int) -> str:
    return f"{base_url.rstrip('/')}{POST_PATH}/{post_id}"


def normalize_notice(item: Dict[str, Any], *, base_url: str) -> Dict[str, Any]:
    """
    공지 한 항목을 메시지 빌더가 쓰기 좋은 공통 형태로 변환합니다.
    반환 키: id(int), title(str), link(str), post_date(str 'YYYY.MM.DD'), ctype(str)
    """
    pid = int(item.get("idx", item.get("id", 0)))
    ctype = item.get("ctype", "")
    if "category3" in item:
        ctype = "중요" if item["category3"] == "pinup" else "일반"
    return {
        "id": pid,
        "title": _clean_text(str(item.get("title", ""))),
        "link": _post_link(base_url, pid) if pid else "",
        "post_date": str(item.get("post_date", "")).strip(),
        "ctype": str(ctype).strip(),
    }


def build_slack_summary_text(
    *,
    posts: List[Dict[str, Any]],
    feed_name: str,
    emoji: str,
    is_test: bool,
) -> str:
    """
    fallback / 알림 텍스트. 1개의 메시지에 N개 글을 요약합니다.
      :신문: *건축학과* 새 글 1개
      - 제목  (2026. 6. 8.)
    """
    count = len(posts)
    display_name = _slack_escape((feed_name or "").strip())
    display_name = display_name.replace("건축학과", "*건축학과*")
    header = f"{emoji} {display_name} 새 글 {count}개"
    if is_test:
        header = f"[TEST] {header}"

    lines = [header]
    for p in posts:
        title = _clean_text(str(p.get("title", "")))
        link = str(p.get("link", "")).strip()
        post_date = str(p.get("post_date", "")).strip()

        safe_title = _slack_escape(title or "(제목 없음)")
        title_md = f"<{link}|{safe_title}>" if link else safe_title
        date_str = _format_post_date(post_date)

        if date_str:
            lines.append(f"- {title_md}  ({date_str})")
        else:
            lines.append(f"- {title_md}")

    return "\n".join(lines)


def build_slack_attachments(
    *,
    posts: List[Dict[str, Any]],
    feed_name: str,
    emoji: str,
    is_test: bool,
    base_url: str = "",
) -> List[Dict[str, Any]]:
    """
    Slack Attachment + Block Kit으로 프리미엄 알림 메시지를 구성합니다.
    네이비 컬러바(#003876) + 인용 스타일 제목 + Primary 버튼 + 브랜딩 푸터.
    """
    count = len(posts)

    header = f"{emoji}  *{feed_name} 새 공지사항*"
    if is_test:
        header = f"[TEST]  {header}"
    subtitle = f"서울대학교 {feed_name}  ｜  🔔 {count}건의 새로운 공지사항"

    blocks: List[Dict[str, Any]] = []

    # ── Header + Subtitle ──
    blocks.append(
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"{header}\n{subtitle}"},
        }
    )
    blocks.append({"type": "divider"})

    # ── Posts (인용 스타일 + Primary 버튼) ──
    for idx, p in enumerate(posts):
        title = _clean_text(str(p.get("title", "")))
        link = str(p.get("link", "")).strip()
        post_date = str(p.get("post_date", "")).strip()
        ctype = str(p.get("ctype", "")).strip()

        safe_title = _slack_escape(title or "(제목 없음)")

        if link:
            title_text = f"> *<{link}|{safe_title}>*"
        else:
            title_text = f"> *{safe_title}*"

        # 분류/날짜 메타 라인
        meta_bits = []
        if ctype:
            meta_bits.append(f"`{_slack_escape(ctype)}`")
        date_str = _format_post_date(post_date)
        if date_str:
            meta_bits.append(f"📅 {date_str}")
        if meta_bits:
            title_text += "\n> " + "  ｜  ".join(meta_bits)

        section: Dict[str, Any] = {
            "type": "section",
            "text": {"type": "mrkdwn", "text": title_text},
        }

        if link:
            section["accessory"] = {
                "type": "button",
                "text": {"type": "plain_text", "text": "확인하기", "emoji": True},
                "url": link,
                "style": "primary",
                "action_id": f"open_post_{idx}",
            }

        blocks.append(section)

    blocks.append({"type": "divider"})

    # ── 전체 공지사항 보기 버튼 ──
    if base_url:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": "📋  전체 공지사항 보기",
                            "emoji": True,
                        },
                        "url": base_url.rstrip("/") + "/posts/notice",
                        "action_id": "view_all_posts",
                    }
                ],
            }
        )

    # ── 브랜딩 푸터 ──
    now_kst = datetime.now(_KST)
    ts = f"{now_kst.year}. {now_kst.month:02d}. {now_kst.day:02d}  {now_kst.strftime('%H:%M')} KST"
    blocks.append(
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": f"🏫 {feed_name} Notice Bot  ｜  {ts}"}
            ],
        }
    )

    return [{"color": "#003876", "blocks": blocks}]


def build_ping_attachments(
    *, feed_name: str, base_url: str = ""
) -> List[Dict[str, Any]]:
    """Slack 연결 확인용 ping 메시지. 그린 컬러바(#2eb67d)."""
    now_kst = datetime.now(_KST)
    ts = f"{now_kst.year}. {now_kst.month:02d}. {now_kst.day:02d}  {now_kst.strftime('%H:%M')} KST"

    site_domain = (
        base_url.replace("https://", "").replace("http://", "").rstrip("/")
        if base_url
        else ""
    )
    status_line = (
        f"✅  *연결 상태 정상*\n{feed_name} 알림 봇이 정상적으로 작동 중입니다."
    )
    if site_domain:
        status_line += f"\n🔗  대상 사이트: {site_domain}"

    blocks: List[Dict[str, Any]] = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": status_line},
        },
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": f"🏫 {feed_name} Notice Bot  ｜  {ts}"}
            ],
        },
    ]

    return [{"color": "#2eb67d", "blocks": blocks}]


# 실패 알림 본문 길이 상한(거대한 스택트레이스/응답이 Slack 페이로드를 폭주시키지 않도록).
MAX_ERROR_SUMMARY_CHARS = 500


def build_heartbeat_attachments(
    *, feed_name: str, base_url: str = ""
) -> List[Dict[str, Any]]:
    """정기 생존 신호(heartbeat)용 메시지. ping과 동일한 그린 컬러바(#2eb67d)."""
    now_kst = datetime.now(_KST)
    ts = f"{now_kst.year}. {now_kst.month:02d}. {now_kst.day:02d}  {now_kst.strftime('%H:%M')} KST"

    site_domain = (
        base_url.replace("https://", "").replace("http://", "").rstrip("/")
        if base_url
        else ""
    )
    status_line = (
        f"💓  *정상 동작 중*\n{feed_name} 알림 봇이 예정대로 실행되고 있습니다."
    )
    if site_domain:
        status_line += f"\n🔗  대상 사이트: {site_domain}"

    blocks: List[Dict[str, Any]] = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": status_line},
        },
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": f"🏫 {feed_name} Notice Bot  ｜  {ts}"}
            ],
        },
    ]

    return [{"color": "#2eb67d", "blocks": blocks}]


def build_failure_attachments(
    *,
    feed_name: str,
    error_summary: str,
    base_url: str = "",
) -> List[Dict[str, Any]]:
    """
    실행 실패를 눈에 띄게 알리는 메시지. 레드 컬러바(#e01e5a).
    error_summary는 과도한 페이로드 방지를 위해 앞부분만 사용하며,
    환경변수/시크릿 값은 절대 여기에 넣지 않습니다(호출부에서 예외 메시지만 전달).
    """
    summary = (error_summary or "").strip()
    if len(summary) > MAX_ERROR_SUMMARY_CHARS:
        summary = summary[:MAX_ERROR_SUMMARY_CHARS] + "…(생략)"
    if not summary:
        summary = "(원인 정보 없음)"

    now_kst = datetime.now(_KST)
    ts = f"{now_kst.year}. {now_kst.month:02d}. {now_kst.day:02d}  {now_kst.strftime('%H:%M')} KST"

    status_line = (
        f"🚨  *알림 봇 실행 실패*\n{feed_name} 공지 알림을 처리하는 중 오류가 발생했습니다.\n"
        f"```{summary}```"
    )

    blocks: List[Dict[str, Any]] = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": status_line},
        },
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": f"🏫 {feed_name} Notice Bot  ｜  {ts}"}
            ],
        },
    ]

    return [{"color": "#e01e5a", "blocks": blocks}]


def _requests_session(*, retry: bool = True) -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": "daae-slack-bot/2.0 (+https://architecture.snu.ac.kr)",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
    )
    if not retry:
        return s
    # architecture.snu.ac.kr는 여러 IP로 라운드로빈되며 일부 IP(개편 test 서버)는
    # 외부 접속을 거부할 수 있습니다. 연결 실패 시 재시도하면 다른 IP로 재연결됩니다.
    retry = Retry(
        total=4,
        connect=4,
        read=2,
        backoff_factor=0.6,
        status_forcelist=[502, 503, 504],
        allowed_methods=frozenset(["GET", "POST"]),
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def fetch_notices(
    session: requests.Session,
    *,
    base_url: str,
    page: int = 1,
    timeout_sec: float = 15.0,
) -> List[Dict[str, Any]]:
    """
    공지 목록 화면과 동일한 JSON 요청으로 한 페이지를 조회합니다.
    """
    url = base_url.rstrip("/") + NOTICES_PATH
    resp = session.post(
        url,
        json={"page": page, "category": "notice", "search": ""},
        timeout=timeout_sec,
    )
    resp.raise_for_status()

    # 이 API는 JSON 본문을 보내면서도 Content-Type을 text/html로 응답하므로
    # 헤더가 아니라 '본문'으로 판별합니다. SPA fallback(index.html)이면 본문이 '<'로 시작합니다.
    body = resp.text or ""
    if body.lstrip().startswith("<"):
        snippet = body[:200].replace("\n", " ")
        raise RuntimeError(
            "공지 API가 JSON 대신 HTML(SPA 페이지)을 반환했습니다. "
            f"API 경로/도메인이 바뀌었을 수 있습니다. 응답 일부: {snippet!r}"
        )
    try:
        data = resp.json()
    except ValueError as e:
        snippet = body[:200].replace("\n", " ")
        raise RuntimeError(
            f"공지 API 응답을 JSON으로 파싱하지 못했습니다: {e} / 응답 일부: {snippet!r}"
        ) from e
    if not isinstance(data, dict) or data.get("err") != 0:
        raise RuntimeError("공지 API가 성공 응답을 반환하지 않았습니다.")
    items = data.get("list")
    if not isinstance(items, list) or any(
        not isinstance(item, dict) or "idx" not in item for item in items
    ):
        raise RuntimeError("공지 API 응답의 'list'가 올바르지 않습니다.")
    return items


def fetch_all_new_notices(
    session: requests.Session,
    *,
    base_url: str,
    seen_ids: "set[int]",
    max_pages: int = MAX_FETCH_PAGES,
    min_pages: int = 1,
    timeout_sec: float = 15.0,
) -> "tuple[List[Dict[str, Any]], List[int]]":
    """Collect unique notices until reaching a known page or the scan limit."""
    cap = max(1, int(max_pages))
    collected: Dict[int, Dict[str, Any]] = {}
    previous_regular_ids: set[int] = set()

    for page in range(1, cap + 1):
        items = fetch_notices(
            session, base_url=base_url, page=page, timeout_sec=timeout_sec
        )
        if not items:
            break

        notices = [normalize_notice(item, base_url=base_url) for item in items]
        regular_ids = {post["id"] for post in notices if post["ctype"] != "중요"}
        if regular_ids and regular_ids == previous_regular_ids:
            raise RuntimeError(
                "공지 API가 서로 다른 페이지에 같은 목록을 반환했습니다."
            )
        previous_regular_ids = regular_ids

        new_ids = (
            {post["id"] for post in notices if post["id"] > 0}
            - collected.keys()
            - seen_ids
        )
        for post in notices:
            if post["id"] > 0:
                collected.setdefault(post["id"], post)
        if page >= min_pages and not new_ids:
            break
    else:
        print(
            f"[WARN] 공지 조회가 안전 상한({cap}페이지)에 도달했습니다.",
            file=sys.stderr,
        )

    return list(collected.values()), list(collected)


def send_slack_message(
    session: requests.Session,
    *,
    webhook_url: str,
    text: str,
    attachments: Optional[List[Dict[str, Any]]] = None,
    channel: Optional[str] = None,
    username: Optional[str] = None,
    timeout_sec: float = 15.0,
) -> None:
    payload: Dict[str, Any] = {
        "text": text,
        "unfurl_links": False,
        "unfurl_media": False,
    }
    if attachments:
        payload["attachments"] = attachments
    if channel:
        payload["channel"] = channel
    if username:
        payload["username"] = username

    try:
        resp = session.post(
            webhook_url, json=payload, timeout=timeout_sec, allow_redirects=False
        )
    except requests.RequestException as error:
        raise RuntimeError(
            f"Slack webhook 연결 실패 ({type(error).__name__})"
        ) from None
    if not 200 <= resp.status_code < 300:
        raise RuntimeError(f"Slack webhook 실패: HTTP {resp.status_code}")


def send_failure_notification(
    session: requests.Session,
    *,
    cfg: "Config",
    error_summary: str,
) -> None:
    """
    실행 실패 시 Slack으로 실패 알림을 보냅니다(best-effort).
    이 함수 자체가 다시 실패하더라도 원래의 오류를 가리지 않도록,
    내부에서 예외를 잡아 stderr로만 남기고 조용히 반환합니다.
    """
    if not cfg.slack_webhook_url:
        return
    try:
        text = f"[ERROR] {cfg.alert_feed_name} 알림 봇 실행 실패"
        attachments = build_failure_attachments(
            feed_name=cfg.alert_feed_name,
            error_summary=error_summary,
            base_url=cfg.base_url,
        )
        send_slack_message(
            session,
            webhook_url=str(cfg.slack_webhook_url),
            text=text,
            attachments=attachments,
            channel=cfg.slack_channel,
            username=cfg.slack_username,
        )
    except Exception as e:  # noqa: BLE001 - best-effort, must not mask original error
        print(
            f"[WARN] 실패 알림 전송에 실패했습니다(원래 오류는 별도 출력됨): {e}",
            file=sys.stderr,
        )


def _normalize_notion_page_id(page_id_or_url: str) -> str:
    """Notion 페이지 ID 정규화(URL이면 마지막 32자 hex 추출, 아니면 하이픈 제거)."""
    s = (page_id_or_url or "").strip()
    if not s:
        return ""
    if "notion.so" in s:
        parts = s.split("-")
        if parts:
            page_id = parts[-1]
            if len(page_id) == 32 and all(
                c in "0123456789abcdef" for c in page_id.lower()
            ):
                return page_id
    s = s.replace("-", "")
    if len(s) == 32 and all(c in "0123456789abcdef" for c in s.lower()):
        return s
    return s


def send_to_notion(
    *,
    token: str,
    page_id: str,
    posts: List[Dict[str, Any]],
    feed_name: str,
    emoji: str,
    is_test: bool,
    dry_run: bool = False,
) -> None:
    """Notion 페이지에 새 글 목록을 callout 블록으로 추가합니다."""
    if Client is None:
        raise RuntimeError(
            "notion-client 라이브러리가 설치되지 않았습니다. pip install notion-client"
        )

    if dry_run:
        print(f"[DRY-RUN] Notion 전송: {len(posts)}개 글")
        return

    normalized_page_id = _normalize_notion_page_id(page_id)
    if not normalized_page_id:
        raise ValueError(f"유효하지 않은 Notion 페이지 ID: {page_id}")

    client = Client(auth=token)

    blocks: List[Dict[str, Any]] = []

    header_text = f"{emoji} {feed_name} 새 글 {len(posts)}개"
    if is_test:
        header_text = f"[TEST] {header_text}"

    blocks.append(
        {
            "object": "block",
            "type": "heading_2",
            "heading_2": {
                "rich_text": [{"type": "text", "text": {"content": header_text}}]
            },
        }
    )
    blocks.append({"object": "block", "type": "divider", "divider": {}})

    for idx, p in enumerate(posts):
        title = _clean_text(str(p.get("title", ""))) or "(제목 없음)"
        link = str(p.get("link", "")).strip()
        date_str = _format_post_date(str(p.get("post_date", "")).strip())

        rich_text_parts: List[Dict[str, Any]] = [
            {"type": "text", "text": {"content": title}, "annotations": {"bold": True}}
        ]
        if date_str:
            rich_text_parts.append(
                {
                    "type": "text",
                    "text": {"content": f"\n📅 {date_str}"},
                    "annotations": {"bold": False},
                }
            )
        if link:
            rich_text_parts.append(
                {
                    "type": "text",
                    "text": {"content": "\n🔗 "},
                    "annotations": {"bold": False},
                }
            )
            rich_text_parts.append(
                {
                    "type": "text",
                    "text": {"content": "원문 보기", "link": {"url": link}},
                    "annotations": {"bold": False},
                }
            )

        blocks.append(
            {
                "object": "block",
                "type": "callout",
                "callout": {
                    "rich_text": rich_text_parts,
                    "icon": {"emoji": "📰"},
                    "color": "blue",
                },
            }
        )
        if idx < len(posts) - 1:
            blocks.append({"object": "block", "type": "divider", "divider": {}})

    try:
        client.blocks.children.append(block_id=normalized_page_id, children=blocks)
        print(f"[OK] Notion 전송 완료: {len(posts)}개 글을 페이지에 추가했습니다.")
    except Exception as e:
        error_msg = str(e)
        print(f"[ERROR] Notion API 실패: {error_msg}", file=sys.stderr)
        raise RuntimeError(f"Notion API 실패: {error_msg}") from e


def make_stream_key(base_url: str) -> str:
    return f"{base_url.rstrip('/')}{NOTICE_STATE_PATH}"


def load_state(path: Path) -> Dict[str, Any]:
    """상태 파일을 읽어 반환합니다.

    의도적으로 fail-open입니다: 파일이 없거나, 깨졌거나(JSON 파싱 실패),
    읽을 수 없거나(OSError), 최상위가 dict가 아니면 경고만 남기고 기본값
    {"version": 2, "streams": {}}으로 시작합니다. 무인 실행되는 알림 봇에서
    깨진 state.json 때문에 매 실행이 예외로 죽어 알림이 영구히 멈추는 것을
    막기 위함입니다. 단, 존재하지만 읽히지 않는 파일(권한/IO 오류)도 조용히
    기본값으로 재설정되므로, 진짜 디스크/권한 문제가 '새 설치'처럼 보일 수 있습니다.
    """
    default: Dict[str, Any] = {"version": 2, "streams": {}}
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError, ValueError) as e:
        print(
            f"[WARN] state.json을 읽을 수 없어 기본값으로 시작합니다: {e}",
            file=sys.stderr,
        )
        return default
    if not isinstance(data, dict):
        print(
            f"[WARN] state.json 형식이 올바르지 않아 기본값으로 시작합니다(최상위가 dict 아님): {type(data).__name__}",
            file=sys.stderr,
        )
        return default
    if not isinstance(data.get("streams"), dict):
        data["streams"] = {}
    return data


def save_state(path: Path, state: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = Path(str(path) + ".tmp")
    tmp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp_path.replace(path)


def _prune_seen_ids(seen_ids: List[int]) -> List[int]:
    """가장 큰 id 기준 최신 MAX_SEEN_IDS개만 유지(상태 파일 비대화 방지)."""
    uniq = sorted(set(int(x) for x in seen_ids), reverse=True)
    return uniq[:MAX_SEEN_IDS]


@dataclass(frozen=True)
class Config:
    base_url: str
    max_notify_per_run: int
    send_on_first_run: bool
    state_path: Path

    slack_webhook_url: Optional[str]
    slack_channel: Optional[str]
    slack_username: Optional[str]

    notion_token: Optional[str]
    notion_page_id: Optional[str]

    alert_feed_name: str
    alert_emoji: str

    dry_run: bool
    init_only: bool
    test_latest: bool
    ping: bool
    heartbeat: bool
    heartbeat_if_due: bool = False


def build_config_from_env_and_args(args: argparse.Namespace) -> Config:
    load_dotenv()

    # 하위호환: 기존 WP_BASE_URL 환경변수도 그대로 인식합니다.
    base_url = (
        args.base_url
        or os.getenv("BASE_URL")
        or os.getenv("WP_BASE_URL")
        or "https://architecture.snu.ac.kr"
    )

    max_notify_per_run = int(args.max_notify or os.getenv("MAX_NOTIFY_PER_RUN") or 20)
    send_on_first_run = _parse_bool(os.getenv("SEND_ON_FIRST_RUN"), default=False)
    if args.send_on_first_run is not None:
        send_on_first_run = args.send_on_first_run

    state_path = Path(args.state_path or os.getenv("STATE_PATH") or "./state.json")

    slack_webhook_url = args.slack_webhook_url or os.getenv("SLACK_WEBHOOK_URL")
    slack_channel = args.slack_channel or os.getenv("SLACK_CHANNEL")
    slack_username = args.slack_username or os.getenv("SLACK_USERNAME")

    notion_token = os.getenv("NOTION_TOKEN")
    notion_page_id = os.getenv("NOTION_PAGE_ID")

    alert_feed_name = os.getenv("ALERT_FEED_NAME") or "건축학과"
    alert_emoji = os.getenv("ALERT_EMOJI") or "📰"

    return Config(
        base_url=base_url,
        max_notify_per_run=max_notify_per_run,
        send_on_first_run=send_on_first_run,
        state_path=state_path,
        slack_webhook_url=slack_webhook_url,
        slack_channel=slack_channel,
        slack_username=slack_username,
        notion_token=notion_token,
        notion_page_id=notion_page_id,
        alert_feed_name=alert_feed_name,
        alert_emoji=alert_emoji,
        dry_run=bool(args.dry_run),
        init_only=bool(args.init),
        test_latest=bool(args.test_latest),
        ping=bool(args.ping),
        heartbeat=bool(args.heartbeat),
        heartbeat_if_due=bool(args.heartbeat_if_due),
    )


def parse_args(argv: List[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="architecture.snu.ac.kr(SNU DAAE) 새 공지 -> Slack/Notion 알림"
    )
    p.add_argument(
        "--init",
        action="store_true",
        help="현재 공지를 기준점으로 저장만 하고 종료(초기화)",
    )
    p.add_argument("--dry-run", action="store_true", help="전송 없이 콘솔에만 출력")
    p.add_argument(
        "--test-latest",
        action="store_true",
        help="최신 글 1건을 테스트 전송(상태 저장 없음)",
    )
    p.add_argument("--ping", action="store_true", help="Slack 연결 테스트 메시지 전송")
    p.add_argument(
        "--heartbeat",
        action="store_true",
        help="정기 생존 신호(정상 동작 중) 메시지 전송(상태 저장 없음)",
    )
    p.add_argument(
        "--heartbeat-if-due",
        action="store_true",
        help="09:07 KST 이후 오늘의 생존 신호를 아직 보내지 않았다면 전송",
    )

    p.add_argument(
        "--base-url", default=None, help="기본: https://architecture.snu.ac.kr"
    )
    p.add_argument(
        "--max-notify",
        default=None,
        help="MAX_NOTIFY_PER_RUN 대체(한 번에 보낼 최대 글 수)",
    )
    p.add_argument(
        "--send-on-first-run",
        action="store_true",
        default=None,
        help="상태 파일이 없을 때도 알림 전송(주의)",
    )
    p.add_argument(
        "--state-path", default=None, help="STATE_PATH 대체(기본 ./state.json)"
    )

    p.add_argument("--slack-webhook-url", default=None, help="SLACK_WEBHOOK_URL 대체")
    p.add_argument("--slack-channel", default=None, help="SLACK_CHANNEL 대체")
    p.add_argument("--slack-username", default=None, help="SLACK_USERNAME 대체")

    return p.parse_args(argv)


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise SystemExit(msg)


def run(cfg: Config) -> int:
    # ── Ping 모드 ──
    if cfg.ping:
        text = f"[PING] {cfg.alert_feed_name} 알림 봇 연결 테스트"
        attachments = build_ping_attachments(
            feed_name=cfg.alert_feed_name, base_url=cfg.base_url
        )
        if cfg.dry_run:
            print(text)
            return 0
        _require(bool(cfg.slack_webhook_url), "SLACK_WEBHOOK_URL이 필요합니다.")
        send_slack_message(
            _requests_session(retry=False),
            webhook_url=str(cfg.slack_webhook_url),
            text=text,
            attachments=attachments,
            channel=cfg.slack_channel,
            username=cfg.slack_username,
        )
        print("[OK] Ping 전송 완료")
        return 0

    # ── Heartbeat 모드(정기 생존 신호) ──
    if cfg.heartbeat or cfg.heartbeat_if_due:
        if cfg.heartbeat_if_due:
            now = datetime.now(_KST)
            today = now.date().isoformat()
            state = load_state(cfg.state_path)
            heartbeat_dates = state.setdefault("heartbeat_dates", {})
            stream_key = make_stream_key(cfg.base_url)
            if now.time() < time(9, 7) or heartbeat_dates.get(stream_key) == today:
                print("[INFO] 생존 신호 전송 예정 없음.")
                return 0
        text = f"[HEARTBEAT] {cfg.alert_feed_name} 알림 봇 정상 동작 중"
        attachments = build_heartbeat_attachments(
            feed_name=cfg.alert_feed_name, base_url=cfg.base_url
        )
        if cfg.dry_run:
            print(text)
            return 0
        _require(bool(cfg.slack_webhook_url), "SLACK_WEBHOOK_URL이 필요합니다.")
        send_slack_message(
            _requests_session(retry=False),
            webhook_url=str(cfg.slack_webhook_url),
            text=text,
            attachments=attachments,
            channel=cfg.slack_channel,
            username=cfg.slack_username,
        )
        if cfg.heartbeat_if_due:
            heartbeat_dates[stream_key] = today
            save_state(cfg.state_path, state)
        print("[OK] Heartbeat 전송 완료")
        if os.getenv("DAAETEST_REPORT_DELIVERIES") == "true":
            print("::notice title=Heartbeat confirmed::Slack heartbeat 전송 완료.")
        return 0

    stream_key = make_stream_key(cfg.base_url)
    state = load_state(cfg.state_path)
    streams = state.setdefault("streams", {})
    existing_stream = streams.get(stream_key)
    stream = existing_stream if existing_stream is not None else {}
    pending = stream.get("pending", {})
    seen_ids = {int(post_id) for post_id in stream.get("seen_ids", [])}
    targets = []
    if cfg.slack_webhook_url:
        targets.append("Slack")
    if cfg.notion_token and cfg.notion_page_id:
        targets.append("Notion")

    slack_on = "on" if "Slack" in targets else "off"
    notion_on = "on" if "Notion" in targets else "off"
    print(f"[INFO] 활성 알림 채널: Slack={slack_on}, Notion={notion_on}")

    if not cfg.dry_run and not cfg.init_only:
        _require(
            bool(targets),
            "SLACK_WEBHOOK_URL(또는 Notion 설정)이 없어 알림을 보낼 수 없습니다.",
        )
        _require(
            bool(cfg.notion_token) == bool(cfg.notion_page_id),
            "NOTION_TOKEN과 NOTION_PAGE_ID를 함께 설정해야 합니다.",
        )

    def preview(posts: List[Dict[str, Any]], *, is_test: bool) -> None:
        print(
            build_slack_summary_text(
                posts=posts,
                feed_name=cfg.alert_feed_name,
                emoji=cfg.alert_emoji,
                is_test=is_test,
            )
        )

    def deliver(
        target: str, posts: List[Dict[str, Any]], *, is_test: bool = False
    ) -> None:
        if target == "Slack":
            send_slack_message(
                _requests_session(retry=False),
                webhook_url=str(cfg.slack_webhook_url),
                text=build_slack_summary_text(
                    posts=posts,
                    feed_name=cfg.alert_feed_name,
                    emoji=cfg.alert_emoji,
                    is_test=is_test,
                ),
                attachments=build_slack_attachments(
                    posts=posts,
                    feed_name=cfg.alert_feed_name,
                    emoji=cfg.alert_emoji,
                    is_test=is_test,
                    base_url=cfg.base_url,
                ),
                channel=cfg.slack_channel,
                username=cfg.slack_username,
            )
        else:
            send_to_notion(
                token=str(cfg.notion_token),
                page_id=str(cfg.notion_page_id),
                posts=posts,
                feed_name=cfg.alert_feed_name,
                emoji=cfg.alert_emoji,
                is_test=is_test,
            )

    def persist() -> None:
        stream["seen_ids"] = _prune_seen_ids(list(seen_ids))
        if pending:
            stream["pending"] = pending
        else:
            stream.pop("pending", None)
        stream["updated_at"] = _utc_now_iso()
        streams[stream_key] = stream
        save_state(cfg.state_path, state)

    def report_delivery(target: str, count: int, *, remaining: int = 0) -> None:
        message = f"{target} 전송 완료: {count}건, 대기 {remaining}건."
        print(f"[OK] {message}")
        if os.getenv("DAAETEST_REPORT_DELIVERIES") == "true":
            print(f"::notice title=Delivery confirmed::{message}")

    def post_order(post: Dict[str, Any]) -> tuple[str, int]:
        return post["post_date"], post["id"]

    session = _requests_session()
    initialize = cfg.init_only or (
        existing_stream is None and not cfg.send_on_first_run
    )
    if cfg.test_latest or initialize:
        items = fetch_notices(session, base_url=cfg.base_url)
        notices = [normalize_notice(item, base_url=cfg.base_url) for item in items]
        notices = [post for post in notices if post["id"] > 0]

        if cfg.test_latest:
            if not notices:
                print("[TEST] 최신 글 조회 결과: 게시물이 없습니다.")
                return 0
            latest = [max(notices, key=post_order)]
            if cfg.dry_run:
                preview(latest, is_test=True)
            else:
                for target in targets:
                    deliver(target, latest, is_test=True)
                    report_delivery(target, len(latest))
            return 0

        if cfg.dry_run:
            print(
                f"[DRY-RUN] 현재 공지 {len(notices)}건을 기준점으로 저장할 예정입니다."
            )
            return 0
        _require(not pending, "미전송 공지가 남아 있어 상태를 초기화할 수 없습니다.")
        seen_ids = {post["id"] for post in notices}
        ordinary_dates = [
            post["post_date"] for post in notices if post["ctype"] != "중요"
        ]
        stream["notification_floor"] = min(ordinary_dates, default="")
        stream["paged_source"] = True
        persist()
        print(
            f"[OK] 현재 공지 {len(notices)}건을 기준점으로 저장했습니다. 상태: {cfg.state_path}"
        )
        return 0

    known_ids = seen_ids | {post["id"] for queue in pending.values() for post in queue}
    migrate = existing_stream is not None and not stream.get("paged_source")
    updated_at = stream.get("updated_at")
    floor = stream.get("notification_floor", "")
    if migrate and updated_at:
        cutoff = datetime.fromisoformat(updated_at).astimezone(_KST) - timedelta(
            days=45
        )
        floor = cutoff.strftime("%Y.%m.%d")

    poll_error = None
    try:
        notices, _ = fetch_all_new_notices(
            session,
            base_url=cfg.base_url,
            seen_ids=known_ids,
            min_pages=3 if migrate else 1,
        )
    except (requests.RequestException, RuntimeError, ValueError) as error:
        if cfg.dry_run or not pending:
            raise
        poll_error = error
        notices = []
    new_posts = sorted(
        (
            post
            for post in notices
            if post["id"] not in known_ids and post["post_date"] >= floor
        ),
        key=post_order,
    )

    # Slack 및 Notion의 블록 수 제한과 전송량 설정을 함께 지킵니다.
    cap = max(1, min(cfg.max_notify_per_run, 45))
    if cfg.dry_run:
        preview_posts = {
            post["id"]: post for queue in pending.values() for post in queue
        }
        preview_posts.update({post["id"]: post for post in new_posts})
        if preview_posts:
            batch = sorted(preview_posts.values(), key=post_order)[:cap]
            preview(batch, is_test=False)
            print(
                f"[DRY-RUN] 전송 대기 {len(preview_posts)}건, 이번 실행 최대 {cap}건."
            )
        else:
            print("[DRY-RUN] 전송 대기 중인 새 공지가 없습니다.")
        return 0

    failures = []
    if poll_error is None:
        stream["notification_floor"] = floor
        stream["paged_source"] = True
        if new_posts:
            for target in targets:
                queue = pending.setdefault(target, [])
                queue.extend(new_posts)
                queue.sort(key=post_order)
        if (
            new_posts
            or migrate
            or not updated_at
            or updated_at[:10] != _utc_now_iso()[:10]
        ):
            persist()
        print(f"[OK] 공지 조회 완료: 새 공지 {len(new_posts)}건.")
    else:
        failures.append(f"공지 조회 실패: {poll_error}")

    for target in pending.copy():
        if target not in targets:
            failures.append(
                f"{target} 설정이 없어 대기 중인 공지를 전송할 수 없습니다."
            )
            continue
        queue = pending[target]
        batch = queue[:cap]
        try:
            deliver(target, batch)
        except Exception as error:
            failures.append(f"{target} 전송 실패: {error}")
            continue

        del queue[:cap]
        if not queue:
            del pending[target]
        still_queued = {post["id"] for posts in pending.values() for post in posts}
        seen_ids.update(post["id"] for post in batch if post["id"] not in still_queued)
        persist()
        report_delivery(target, len(batch), remaining=len(queue))

    if failures:
        raise RuntimeError(" / ".join(failures))
    return 0


def _report_failure(cfg: Optional[Config], prefix: str, error: BaseException) -> None:
    """실행 실패를 stderr에 남기고, 가능하면 Slack 실패 알림도 시도합니다(best-effort)."""
    print(f"{prefix}: {error}", file=sys.stderr)
    # cfg가 아직 없거나(설정 단계 실패), dry-run이거나, webhook이 없으면 Slack 알림은 생략.
    if cfg is None or cfg.dry_run or not cfg.slack_webhook_url:
        return
    try:
        session = _requests_session(retry=False)
        send_failure_notification(session, cfg=cfg, error_summary=str(error))
    except Exception as e:  # noqa: BLE001 - 실패 알림 실패가 원래 오류를 가리지 않도록.
        print(f"[WARN] 실패 알림 처리 중 추가 오류: {e}", file=sys.stderr)


def main() -> None:
    # cfg는 설정 단계에서 실패할 수 있으므로 먼저 None으로 두고, 만들어지면 실패 알림에 사용합니다.
    cfg: Optional[Config] = None
    try:
        args = parse_args(sys.argv[1:])
        cfg = build_config_from_env_and_args(args)
    except SystemExit:
        # argparse가 던지는 정상적인 종료(예: --help, 잘못된 인자)는 그대로 전파.
        raise
    except Exception as e:
        # 설정 구성 단계 실패: cfg가 없으므로 Slack 알림은 불가, 안전하게 비정상 종료.
        print(f"[ERROR] 설정 오류: {e}", file=sys.stderr)
        raise SystemExit(2)

    try:
        raise SystemExit(run(cfg))
    except SystemExit as e:
        # run()이 반환한 종료 코드. 0이면 정상 종료, 그 외에는 실패 알림 시도.
        code = e.code
        if code is None or code == 0:
            raise
        _report_failure(cfg, "[ERROR] 실행 실패", RuntimeError(str(code)))
        raise SystemExit(2)
    except requests.HTTPError as e:
        _report_failure(cfg, "[ERROR] HTTP 오류", e)
        raise SystemExit(2)
    except requests.RequestException as e:
        _report_failure(cfg, "[ERROR] 네트워크 오류", e)
        raise SystemExit(2)
    except Exception as e:
        _report_failure(cfg, "[ERROR] 예외", e)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
