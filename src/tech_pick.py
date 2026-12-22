"""월요일 메일의 "이번 주 남의 기술" 1개: 뭘 풀려고 했나 / 어떻게 풀었나.

흐름 (Claude 호출은 기존 한 번에 얹는다)
  1. collect: feeds.yaml의 tech_pick.feeds(기업 기술 블로그)에서 후보를 모아 data/tech_pick_input.json에 저장
  2. enrich : 후보가 있으면 지시문(data/enrich_prompt.md)에 작업 C를 붙인다
  3. Claude : 후보 하나를 골라 data/tech_pick.json에 저장 (링크는 쓰지 않고 후보 id만)
  4. send   : id를 실제 링크로 바꿔 메일에 넣고, 고른 글은 발송 기록에 남겨 다시 고르지 않는다
어느 단계가 실패해도 이 칸만 빠지고 메일은 그대로 나간다.
"""
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.feeds import _entry_published_epoch, compile_keywords, fetch_feed, make_excerpt

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
INPUT_NAME = "tech_pick_input.json"
RESULT_NAME = "tech_pick.json"
KST = timezone(timedelta(hours=9))

PROMPT = """# 작업 C: 이번 주 남의 기술 1개

`data/tech_pick_input.json`을 Read로 끝까지 읽어라 (크면 offset/limit로 나눠서). `candidates`는 기업 기술 블로그 글이다.
이 작업만은 읽는 사람이 **15년 차 개발자**다(Java·Oracle ERP 운영, 데이터 엔지니어링 공부 중). 목적은 기능 소개가 아니라
"이 사람들은 무엇을 풀려고 했고, 어떻게 풀었나"라는 발상을 얻는 것이다.

딱 하나만 고른다. 고르는 순서:
1. 직접 해 본 이야기일 것 (문제·과정·결과가 있음). 신제품 홍보, 행사·채용 안내, 개념 설명만 있는 글은 고르지 않는다.
2. 다른 회사의 운영·DB·배치·데이터·레거시·장애 대응 일에도 옮겨 쓸 수 있는 발상일 것.
3. 실제 결과(숫자)나 실패한 점까지 적은 글이면 더 좋다.
맞는 글이 없으면 억지로 고르지 말고 {"id": null}을 저장한다.

`data/tech_pick.json`에 Write로 저장한다. 구조:
{ "id": "t3", "title_ko": "...", "problem": "...", "solution": "..." }
- title_ko: "회사: 무엇을 한 이야기" 식의 짧은 한국어 제목 (예: "메타: 장애 원인 찾기")
- problem: 뭘 풀려고 했나. 쉬운 한국어 한 문장, 70자 이내.
- solution: 어떻게 풀었나. 도구 이름보다 방법을 쓴다. 쉬운 한국어 한 문장, 90자 이내.
- 후보의 `text`에 있는 내용만 쓴다. 없는 결과나 숫자를 지어내지 않는다. 링크는 쓰지 않는다.
- 반드시 유효한 JSON만 저장한다.
"""


def _entry_text(entry):
    """본문 전체(content)가 있으면 그것, 없으면 요약."""
    contents = entry.get("content") or []
    body = contents[0].get("value") if contents else ""
    return body or entry.get("summary") or ""


def collect(config, history_links, now_epoch=None):
    """후보 글을 모아 파일로 저장하고 개수를 돌려준다. 이미 메일에 실린 글은 뺀다."""
    path = DATA_DIR / INPUT_NAME
    path.unlink(missing_ok=True)
    cfg = config.get("tech_pick") or {}
    now_epoch = now_epoch or time.time()
    cutoff = now_epoch - float(cfg.get("hours_back", 336)) * 3600
    per_feed = int(cfg.get("max_per_feed", 3))
    chars = int(cfg.get("text_chars", 2500))
    exclude = compile_keywords(cfg.get("exclude_keywords"))

    candidates, seen = [], set()
    for feed in cfg.get("feeds", []):
        try:
            entries = fetch_feed(feed["url"], feed.get("user_agent")).entries
        except Exception as exc:  # noqa: BLE001 - 피드 하나 실패해도 계속
            logger.warning("  [남의 기술 · %s] 피드 수집 실패: %s", feed["name"], exc)
            continue
        found = []
        for entry in entries:
            link, title = entry.get("link"), (entry.get("title") or "").strip()
            published = _entry_published_epoch(entry)
            if not link or not title or published is None or published < cutoff:
                continue
            if link in history_links or link in seen or (exclude and exclude.search(title)):
                continue
            seen.add(link)
            found.append((published, title, link, make_excerpt(_entry_text(entry), chars)))
        found.sort(reverse=True)
        logger.info("  [남의 기술 · %s] 후보 %d건", feed["name"], len(found[:per_feed]))
        for published, title, link, text in found[:per_feed]:
            candidates.append(
                {
                    "id": f"t{len(candidates) + 1}",
                    "source": feed["name"],
                    "title": title,
                    "published": datetime.fromtimestamp(published, tz=KST).strftime("%Y-%m-%d"),
                    "link": link,
                    "text": text,
                }
            )
    if candidates:
        path.write_text(json.dumps({"candidates": candidates}, ensure_ascii=False, indent=1), encoding="utf-8")
    logger.info("남의 기술 후보 %d건", len(candidates))
    return len(candidates)


def load():
    """Claude가 고른 글을 읽고 id를 실제 링크로 바꾼다. 없거나 형식이 틀리면 None."""
    try:
        pick = json.loads((DATA_DIR / RESULT_NAME).read_text(encoding="utf-8"))
        candidates = json.loads((DATA_DIR / INPUT_NAME).read_text(encoding="utf-8"))["candidates"]
    except (OSError, ValueError, KeyError) as exc:
        logger.warning("남의 기술 결과가 없어 이 칸은 빼고 보냅니다: %s", exc)
        return None
    if not isinstance(pick, dict):
        return None
    source = next((c for c in candidates if c["id"] == pick.get("id")), None)
    if not source or not pick.get("problem") or not pick.get("solution"):
        logger.info("이번 주 남의 기술: 고른 글 없음")
        return None
    return {
        "title": str(pick.get("title_ko") or source["title"]),
        "problem": str(pick["problem"]),
        "solution": str(pick["solution"]),
        "original_title": source["title"],
        "source": source["source"],
        "published": source["published"],
        "link": source["link"],
    }
