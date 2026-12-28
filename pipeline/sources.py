"""소스별 크롤러. 각 함수는 정규화된 Entry 목록을 돌려준다 (LLM 사용 없음).

Entry 필드:
  id         고유 ID (aj:<update id>, cd:<mam id>, rt:<hash>)
  src        aljazeera | cubadebate | rt
  published  datetime (UTC, tz-aware)
  headline   원문 제목 (RT는 제목이 없어 빈 문자열)
  text       원문 본문 (평문)
  posts      본문에 임베드된 X 게시물 [{"text":..., "author":...}]
  url        항목 직접 링크
  src_time   본문 끝 출처 표기에 쓸 원문 시각 문자열
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup, Tag

UA = "Mozilla/5.0 (compatible; cuba-live-kr-sync/1.0)"
TIMEOUT = 30


@dataclass
class Entry:
    id: str
    src: str
    published: datetime
    headline: str
    text: str
    url: str
    src_time: str
    posts: list[dict] = field(default_factory=list)


def fetch(url: str) -> str:
    r = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT)
    r.raise_for_status()
    r.encoding = r.encoding if r.encoding and r.encoding.lower() != "iso-8859-1" else "utf-8"
    return r.text


def _clean(s: str) -> str:
    s = s.replace("\xa0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def _extract_posts(node: Tag) -> list[dict]:
    """twitter-tweet/twitter-video blockquote -> [{"text", "author"}], 그리고 노드에서 제거."""
    posts = []
    for bq in node.select("blockquote.twitter-tweet, blockquote.twitter-video"):
        ps = bq.find_all("p")
        text = _clean(ps[0].get_text("\n")) if ps else ""
        # 작성자 줄: "— Name (@handle) <a>date</a>"
        raw = _clean(bq.get_text("\n"))
        m = re.search(r"[—–-]\s*([^\n]*\(@\w+\)[^\n]*)", raw)
        author = m.group(1).strip() if m else ""
        if text:
            posts.append({"text": text, "author": author})
        holder = bq.find_parent("amp-twitter") or bq
        holder.decompose()
    for s in node.find_all(["script", "style", "noscript", "figure", "figcaption"]):
        s.decompose()
    for s in node.select(".wp-caption, .wp-caption-text, .read-more, [class*=caption]"):
        s.decompose()
    return posts


def _body_text(node: Tag) -> str:
    parts = [p.get_text(" ", strip=True) for p in node.find_all(["p", "li", "h3", "h4"])]
    text = "\n".join(p for p in parts if p)
    return _strip_captions(_clean(text or node.get_text("\n")))


_CAPTION = re.compile(
    r"^(Foto|Fotos|Imagen|Video|Photo)\s*:.*$"      # 'Foto: Cubadebate.' 같은 캡션 줄
    r"|^.*\[[^\]]*(/|File:)[^\]]*\]\s*$"            # AJ 사진 설명 '... [Norlys Perez/Reuters]'
    r"|^(Read more|Leer más|Lea también)\b.*$",
    re.I,
)


def _strip_captions(text: str) -> str:
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"\s*Foto:\s*[^.]{1,60}\.?\s*$", "", line)  # 문장 끝에 붙은 'Foto: Cubadebate.'
        if line.strip() and not _CAPTION.match(line.strip()):
            lines.append(line)
    seen, out = set(), []
    for line in lines:  # 같은 줄 반복 제거
        if line not in seen:
            seen.add(line)
            out.append(line)
    return "\n".join(out)


# ---------------------------------------------------------------- Al Jazeera
def discover_aljazeera(listing_url: str, keyword: str, max_age_days: int = 2) -> list[str]:
    """태그 페이지에서 최근 라이브블로그 URL 자동 탐색 (AJ는 날마다 새 라이브블로그를 연다)."""
    html = fetch(listing_url)
    urls = set(re.findall(r'/news/liveblog/(\d{4})/(\d{1,2})/(\d{1,2})/([a-z0-9-]+)', html))
    cutoff = datetime.now(timezone.utc).date() - timedelta(days=max_age_days)
    out = []
    for y, mo, d, slug in urls:
        try:
            day = datetime(int(y), int(mo), int(d)).date()
        except ValueError:
            continue
        if day >= cutoff and (not keyword or keyword in slug):
            out.append(f"https://www.aljazeera.com/news/liveblog/{y}/{mo}/{d}/{slug}")
    return sorted(out)


def parse_aljazeera(url: str, html: str | None = None) -> list[Entry]:
    """AMP 페이지의 LiveBlogPosting JSON-LD(최근 약 20건) + 카드의 임베드 트윗."""
    amp_url = url.replace("aljazeera.com/news/", "aljazeera.com/amp/news/")
    soup = BeautifulSoup(html if html is not None else fetch(amp_url), "html.parser")
    updates = []
    for sc in soup.find_all("script", type="application/ld+json"):
        try:
            j = json.loads(sc.string or "")
        except json.JSONDecodeError:
            continue
        if isinstance(j, dict) and j.get("liveBlogUpdate"):
            updates = j["liveBlogUpdate"]
            break
    out = []
    for u in updates:
        uid = re.sub(r"\D", "", u.get("@id", ""))
        if not uid:
            continue
        posts = []
        card = soup.find(id=f"live-blog-updates-item-{uid}")
        if card is not None:
            posts = _extract_posts(card)
        pub = datetime.fromisoformat(u["datePublished"].replace("Z", "+00:00"))
        out.append(Entry(
            id=f"aj:{uid}", src="aljazeera", published=pub,
            headline=_clean(u.get("headline", "")),
            text=_strip_captions(_clean(re.sub(r"([.!?”\"])(?=[A-Z“])", r"\1\n", u.get("articleBody", "")))),
            url=f"{url}#update-{uid}", src_time=pub.strftime("%H:%M:%S UTC"), posts=posts,
        ))
    return out


# ---------------------------------------------------------------- Cubadebate
def parse_cubadebate(url: str, utc_offset_hours: float, html: str | None = None) -> list[Entry]:
    """'Minuto a minuto' 기사: section.mam-article[data-mam-id][data-time]."""
    # cubadebate.cu 는 https 연결이 종종 끊겨 http 를 사용한다.
    fetch_url = url.replace("https://", "http://")
    soup = BeautifulSoup(html if html is not None else fetch(fetch_url), "html.parser")
    tz = timezone(timedelta(hours=utc_offset_hours))
    out = []
    for sec in soup.select("section.mam-article[data-mam-id]"):
        mid = sec["data-mam-id"]
        try:
            local = datetime.strptime(sec.get("data-time", ""), "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
        except ValueError:
            continue
        h2 = sec.find("h2")
        headline = re.sub(r"^\s*\d{1,2}:\d{2}\s*[-–]\s*", "", h2.get_text(" ", strip=True)) if h2 else ""
        body = sec.select_one(".section-body") or sec
        posts = _extract_posts(body)
        anchor = f"#{sec['id']}" if sec.get("id") else ""
        out.append(Entry(
            id=f"cd:{mid}", src="cubadebate", published=local.astimezone(timezone.utc),
            headline=_clean(headline), text=_body_text(body), url=url + anchor,
            src_time=f"쿠바 현지 {local.month}월 {local.day}일 {local:%H:%M}", posts=posts,
        ))
    return out


# ---------------------------------------------------------------- RT
def parse_rt(url: str, html: str | None = None) -> tuple[list[Entry], str]:
    """RT 라이브 기사: li.card-list__item 안의 'HH:MM GMT' 카드. 날짜는 기사 발행일 기준.

    반환: (entries, dateModified) — dateModified 가 그대로면 호출자가 건너뛸 수 있다.
    """
    soup = BeautifulSoup(html if html is not None else fetch(url), "html.parser")
    published = modified = None
    for sc in soup.find_all("script", type="application/ld+json"):
        try:
            j = json.loads(sc.string or "")
        except json.JSONDecodeError:
            continue
        if isinstance(j, dict) and j.get("@type") == "NewsArticle":
            published = datetime.fromisoformat(j["datePublished"])
            modified = j.get("dateModified", "")
            break
    if published is None:
        return [], ""
    published = published.astimezone(timezone.utc)
    out = []
    for li in soup.select("li.card-list__item"):
        t = li.select_one(".updates-dates__time")
        body = li.select_one(".updates-dates__text")
        if not t or not body:
            continue  # 관련기사 카드 등
        m = re.match(r"(\d{1,2}):(\d{2})", t.get_text(strip=True))
        if not m:
            continue
        ts = published.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        if ts < published - timedelta(hours=1):  # 자정(GMT)을 넘긴 업데이트
            ts += timedelta(days=1)
        posts = _extract_posts(body)
        text = _body_text(body)
        if not text and not posts:
            continue
        digest = hashlib.sha1(f"{ts:%Y%m%d%H%M}|{text[:40]}".encode()).hexdigest()[:12]
        out.append(Entry(
            id=f"rt:{digest}", src="rt", published=ts, headline="", text=text, url=url,
            src_time=f"{ts:%H:%M} GMT", posts=posts,
        ))
    return out, modified or ""
