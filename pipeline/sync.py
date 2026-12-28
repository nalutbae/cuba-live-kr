"""크롤링 -> 신규 항목 판별 -> 번역 -> news.json / news.js 갱신.

  python pipeline/sync.py            실제 실행
  python pipeline/sync.py --dry-run  번역·저장 없이 신규 항목만 출력

git commit/push 는 이 스크립트 밖(워크플로우)에서 한다. 바뀐 게 없으면 파일을 건드리지 않는다.
종료 코드: 0 정상, 1 모든 소스 실패 또는 신규 항목 번역 전부 실패 (Actions 실패 알림용).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import sources as S  # noqa: E402
from translate import translate  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
NEWS_JSON = ROOT / "data" / "news.json"
NEWS_JS = ROOT / "news.js"
STATE = ROOT / "data" / "state.json"
CONFIG = Path(__file__).parent / "config.json"
KST = timezone(timedelta(hours=9))
PINNED = "발표"  # time 값이 이것이면 맨 위 고정(리드 기사)


def log(*a):
    print(*a, flush=True)


# ------------------------------------------------------------------ 수집
def collect(cfg: dict) -> tuple[list[S.Entry], dict, int]:
    entries, meta, failed = [], {}, 0
    src = cfg["sources"]

    aj = src.get("aljazeera", {})
    if aj.get("enabled"):
        urls = list(aj.get("urls", []))
        if aj.get("discover"):
            dc = aj["discover"]
            try:
                urls += S.discover_aljazeera(dc["listing_url"], dc.get("slug_keyword", ""), dc.get("max_age_days", 2))
            except Exception as ex:  # noqa: BLE001
                log(f"[aljazeera] 라이브블로그 탐색 실패: {ex}")
        for url in dict.fromkeys(urls):
            try:
                got = S.parse_aljazeera(url)
                log(f"[aljazeera] {len(got)}건 ← {url}")
                entries += got
            except Exception as ex:  # noqa: BLE001
                failed += 1
                log(f"[aljazeera] 실패 {url}: {ex}")

    cd = src.get("cubadebate", {})
    if cd.get("enabled"):
        for url in cd.get("urls", []):
            try:
                got = S.parse_cubadebate(url, cd.get("utc_offset_hours", -4))
                log(f"[cubadebate] {len(got)}건 ← {url}")
                entries += got
            except Exception as ex:  # noqa: BLE001
                failed += 1
                log(f"[cubadebate] 실패 {url}: {ex}")

    rt = src.get("rt", {})
    if rt.get("enabled"):
        for url in rt.get("urls", []):
            try:
                got, modified = S.parse_rt(url)
                meta[f"rt_modified:{url}"] = modified
                log(f"[rt] {len(got)}건 (dateModified {modified}) ← {url}")
                entries += got
            except Exception as ex:  # noqa: BLE001
                failed += 1
                log(f"[rt] 실패 {url}: {ex}")

    # 같은 id 중복 제거(여러 URL에 같은 항목이 있을 때)
    uniq = {e.id: e for e in entries}
    return list(uniq.values()), meta, failed


# ------------------------------------------------------------------ 기존 데이터
def ensure_ts(news: dict) -> None:
    """옛 항목(에이전트가 만든 것)에는 ts 가 없다. 'HH:MM' 과 목록 순서(최신순)로 날짜를 추정해 채운다."""
    day = datetime.fromisoformat(news["updated"]).astimezone(KST).date()
    prev = None
    for it in news["items"]:
        t = it.get("time", "")
        if it.get("ts"):
            ts = datetime.fromisoformat(it["ts"]).astimezone(KST)
            day, prev = ts.date(), ts.strftime("%H:%M")
            continue
        if len(t) != 5 or t[2] != ":":
            continue
        # 아래로 갈수록 과거. 시각이 크게(6시간 넘게) 거꾸로 뛰면 하루 전으로 넘어간 것.
        if prev is not None and t > prev and _minutes(t) - _minutes(prev) > 360:
            day -= timedelta(days=1)
        prev = t
        it["ts"] = datetime.combine(day, datetime.strptime(t, "%H:%M").time(), KST).isoformat()


def _minutes(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[3:])


def bootstrap_seen(entries: list[S.Entry], news: dict) -> dict:
    """state.json 이 없을 때(첫 실행): 이미 게시된 항목을 seen 으로 표시해 중복 번역을 막는다.

    기준 1) 마지막 동기화 시각(news.updated) 이전에 발행된 원문 항목
    기준 2) 기존 source_url 에 들어 있는 AJ update id, 기존 title_es 와 같은 Cubadebate 제목
    """
    cutoff = datetime.fromisoformat(news["updated"])
    urls = {it.get("source_url", "") for it in news["items"]}
    titles = {it.get("title_es", "").strip() for it in news["items"]}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    seen = {}
    for e in entries:
        if e.published <= cutoff or e.url in urls or (e.src == "cubadebate" and e.headline in titles):
            seen[e.id] = now
    return seen


# ------------------------------------------------------------------ 변환
def to_item(e: S.Entry, r: dict) -> dict:
    kst = e.published.astimezone(KST)
    prefix = {"aljazeera": "AJ: ", "rt": "RT: "}.get(e.src, "")
    title_src = e.headline or r.get("title_src", "").strip()
    suffix = {"aljazeera": f"AJ 라이브블로그, {e.src_time}", "rt": f"RT, {e.src_time}"}.get(e.src, e.src_time)
    item = {
        "time": kst.strftime("%H:%M"),
        "title_es": prefix + title_src,
        "title_ko": prefix + r["title_ko"].strip().removeprefix(prefix),
        "body_ko": f"{r['body_ko'].strip()} ({suffix})",
        "tag": r["tag"],
        "src": e.src,
        "source_url": e.url,
    }
    if r.get("x_post"):
        item["x_post"] = r["x_post"].strip()
    item.update({"id": e.id, "ts": kst.isoformat(), "model": r.get("model", "")})
    return item


def merge(news: dict, new_items: list[dict]) -> None:
    pinned = [it for it in news["items"] if it.get("time") == PINNED]
    rest = [it for it in news["items"] if it.get("time") != PINNED] + new_items
    rest.sort(key=lambda it: it.get("ts", ""), reverse=True)  # 안정 정렬: ts 같으면 기존 순서 유지
    news["items"] = pinned + rest


def write_news(news: dict) -> None:
    body = json.dumps(news, ensure_ascii=False, indent=1)
    NEWS_JSON.write_text(body + "\n", encoding="utf-8")
    NEWS_JS.write_text(f"window.NEWS_DATA = {body};\n", encoding="utf-8")


def write_outputs(**kv) -> None:
    """GitHub Actions 단계 출력/요약."""
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


# ------------------------------------------------------------------ main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="번역·저장 없이 신규 항목만 출력")
    ap.add_argument("--retranslate", default="", help="다시 번역할 항목 id (쉼표 구분). 게시본을 내리고 재번역")
    args = ap.parse_args()
    started = time.time()

    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    news = json.loads(NEWS_JSON.read_text(encoding="utf-8"))
    entries, meta, failed_sources = collect(cfg)
    total_sources = sum(len(v.get("urls", [])) for v in cfg["sources"].values() if v.get("enabled"))
    if not entries and failed_sources >= total_sources:
        log("모든 소스 수집 실패")
        return 1

    if STATE.exists():
        state = json.loads(STATE.read_text(encoding="utf-8"))
    else:
        state = {"seen": bootstrap_seen(entries, news), "failures": {}}
        log(f"첫 실행: 기존 게시 항목 {len(state['seen'])}건을 seen 으로 등록")
    state.setdefault("failures", {})
    state.setdefault("pending_since", {})

    redo = {x.strip() for x in args.retranslate.split(",") if x.strip()}
    if redo:
        before = len(news["items"])
        news["items"] = [it for it in news["items"] if it.get("id") not in redo]
        for i in redo:
            state["seen"].pop(i, None)
            state["failures"].pop(i, None)
        log(f"재번역 요청 {len(redo)}건: 게시본 {before - len(news['items'])}건 내림")

    max_age = datetime.now(timezone.utc) - timedelta(hours=cfg.get("max_entry_age_hours", 36))
    max_fail = cfg.get("max_failures_per_entry", 5)
    new = [
        e for e in entries
        if e.id not in state["seen"] and e.published >= max_age and state["failures"].get(e.id, 0) < max_fail
    ]
    new.sort(key=lambda e: e.published)
    new = new[: cfg.get("max_new_per_run", 30)]
    log(f"신규 {len(new)}건: " + ", ".join(e.id for e in new))

    if args.dry_run:
        for e in new:
            log(f"\n--- {e.id} {e.published:%Y-%m-%d %H:%M}Z {e.headline}\n{e.text[:300]}\n posts={e.posts}")
        return 0

    state_changed = not STATE.exists() or bool(redo)
    added = []
    if new:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat(timespec="seconds")
        waited = {}
        for e in new:
            if e.id not in state["pending_since"]:
                state["pending_since"][e.id] = now
                state_changed = True
            waited[e.id] = (now_dt - datetime.fromisoformat(state["pending_since"][e.id])).total_seconds() / 60
        live = {e.id for e in new}
        for i, since in list(state["pending_since"].items()):  # 원문에서 사라진 오래된 대기 항목 정리
            if i not in live and datetime.fromisoformat(since) < max_age:
                del state["pending_since"][i]
        results, rejected = translate(new, cfg["providers"], cfg.get("batch_size", 3), log=log, waited=waited,
                                      deadline=started + cfg.get("time_budget_seconds", 600))
        for e in new:
            if e.id in results:
                added.append(to_item(e, results[e.id]))
                state["seen"][e.id] = now
                state["failures"].pop(e.id, None)
                state["pending_since"].pop(e.id, None)
                state_changed = True
            elif e.id in rejected:  # 응답은 받았으나 품질 검증 탈락한 경우만 센다
                state["failures"][e.id] = state["failures"].get(e.id, 0) + 1
                state_changed = True

    if added:
        ensure_ts(news)
        merge(news, added)
        news["updated"] = datetime.now(KST).isoformat(timespec="seconds")
        write_news(news)

    state["meta"] = {**state.get("meta", {}), **meta}
    if state_changed:
        STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    log(f"반영 {len(added)}건 / 번역 실패 {len(new) - len(added)}건 / 총 {len(news['items'])}건")
    write_outputs(added=len(added), failed=len(new) - len(added))
    if new and not added:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
