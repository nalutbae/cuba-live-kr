"""LLM 번역: 무료 등급 공급자를 순서대로 시도한다 (실패·한도 초과·품질 검증 실패 시 다음으로).

공급자 종류
  gemini  Google AI Studio API (GEMINI_API_KEY)
  openai  OpenAI 호환 Chat Completions. GitHub Models 는
          base_url=https://models.github.ai/inference, 토큰은 Actions 의 GITHUB_TOKEN.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import requests

from sources import Entry

HERE = Path(__file__).parent
TAGS = ["속보", "쿠바정부", "미국정부", "미국정치", "국제반응", "현장", "분석", "경제", "항공/물류", "시민사회"]

ITEM_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "id": {"type": "STRING"},
                    "title_src": {"type": "STRING"},
                    "title_ko": {"type": "STRING"},
                    "body_ko": {"type": "STRING"},
                    "tag": {"type": "STRING", "enum": TAGS},
                    "x_post": {"type": "STRING", "nullable": True},
                },
                "required": ["id", "title_src", "title_ko", "body_ko", "tag"],
            },
        }
    },
    "required": ["items"],
}


class ProviderError(Exception):
    pass


def _system_prompt() -> str:
    guide = (HERE / "style_guide.md").read_text(encoding="utf-8")
    examples = json.loads((HERE / "examples.json").read_text(encoding="utf-8"))
    ex = "\n".join(json.dumps(e, ensure_ascii=False) for e in examples)
    return (
        f"{guide}\n\n## 문체 예시 (기존 게시물에서 고른 좋은 예)\n{ex}\n\n"
        "## 출력 형식\n"
        'JSON 객체 하나만 출력한다: {"items": [{"id", "title_src", "title_ko", "body_ko", "tag", "x_post"}]}. '
        "입력의 모든 항목에 대해 같은 id 로 하나씩, 입력 순서대로 출력한다."
    )


def _user_prompt(entries: list[Entry]) -> str:
    payload = [
        {
            "id": e.id,
            "source": {"aljazeera": "Al Jazeera (영어)", "cubadebate": "Cubadebate (스페인어, 쿠바 국영)",
                       "rt": "RT (영어, 러시아 국영)"}[e.src],
            "published_utc": e.published.strftime("%Y-%m-%d %H:%M"),
            "headline": e.headline,
            "text": e.text[:6000],
            "posts": e.posts[:2],
        }
        for e in entries
    ]
    return "다음 라이브블로그 항목들을 번역하라.\n" + json.dumps(payload, ensure_ascii=False, indent=1)


def _call_gemini(p: dict, system: str, user: str) -> str:
    key = os.environ.get(p.get("key_env", "GEMINI_API_KEY"), "")
    if not key:
        raise ProviderError("API 키 없음")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{p['model']}:generateContent"
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {
            "temperature": p.get("temperature", 0.3),
            "responseMimeType": "application/json",
            "responseSchema": ITEM_SCHEMA,
        },
    }
    r = requests.post(url, json=body, headers={"x-goog-api-key": key}, timeout=p.get("timeout", 180))
    if r.status_code != 200:
        raise ProviderError(f"HTTP {r.status_code}: {r.text[:300]}")
    try:
        data = r.json()
        return "".join(part.get("text", "") for part in data["candidates"][0]["content"]["parts"])
    except (ValueError, KeyError, IndexError, TypeError):
        raise ProviderError(f"응답 형식 오류: {r.text[:300]}")


def _call_openai(p: dict, system: str, user: str) -> str:
    key = os.environ.get(p.get("key_env", "GITHUB_TOKEN"), "")
    if not key:
        raise ProviderError("토큰 없음")
    r = requests.post(
        p["base_url"].rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={
            "model": p["model"],
            "temperature": p.get("temperature", 0.3),
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        },
        timeout=p.get("timeout", 180),
    )
    if r.status_code != 200:
        raise ProviderError(f"HTTP {r.status_code}: {r.text[:300]}")
    try:
        return r.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise ProviderError(f"응답 형식 오류: {r.text[:300]}")


CALLERS = {"gemini": _call_gemini, "openai": _call_openai}


def _hangul_ratio(s: str) -> float:
    letters = re.findall(r"[A-Za-z\uac00-\ud7a3]", s)
    return sum(1 for c in letters if "\uac00" <= c <= "\ud7a3") / max(1, len(letters))


def validate(e: Entry, r: dict) -> str | None:
    """품질 검증. 문제가 있으면 사유 문자열."""
    title, body = (r.get("title_ko") or "").strip(), (r.get("body_ko") or "").strip()
    if not title or not body:
        return "빈 제목/본문"
    if r.get("tag") not in TAGS:
        return f"태그 오류: {r.get('tag')}"
    if _hangul_ratio(body) < 0.6 or _hangul_ratio(title) < 0.4:
        return "한국어 비율 낮음"
    min_len = min(60, int(len(e.text) * 0.15))
    if len(body) < min_len:
        return f"본문 너무 짧음({len(body)}자)"
    if len(body) > max(900, len(e.text)):
        return f"본문 너무 김({len(body)}자)"
    if not e.headline and not (r.get("title_src") or "").strip():
        return "원문 제목 없음"
    if e.posts and not r.get("x_post"):
        return "X 게시물 번역 누락"
    return None


def translate(entries: list[Entry], providers: list[dict], batch_size: int = 6, log=print) -> dict[str, dict]:
    """entries -> {id: 결과 dict}. 끝까지 실패한 항목은 결과에 없다(다음 실행에서 재시도)."""
    system = _system_prompt()
    done: dict[str, dict] = {}
    for i in range(0, len(entries), batch_size):
        pending = entries[i:i + batch_size]
        for p in providers:
            if not pending:
                break
            name = f"{p['kind']}:{p['model']}"
            try:
                t0 = time.time()
                raw = CALLERS[p["kind"]](p, system, _user_prompt(pending))
                items = json.loads(re.sub(r"^```(?:json)?|```$", "", raw.strip()))["items"]
            except (ProviderError, requests.RequestException, json.JSONDecodeError, KeyError, TypeError) as ex:
                log(f"  ✗ {name}: {ex}")
                continue
            by_id = {it.get("id"): it for it in items if isinstance(it, dict)}
            still = []
            for e in pending:
                r = by_id.get(e.id)
                reason = "응답 누락" if r is None else validate(e, r)
                if reason:
                    log(f"  ✗ {name} {e.id}: {reason}")
                    still.append(e)
                else:
                    r["model"] = name
                    done[e.id] = r
            log(f"  ✓ {name}: {len(pending) - len(still)}/{len(pending)}건 ({time.time() - t0:.1f}s)")
            pending = still
    return done
