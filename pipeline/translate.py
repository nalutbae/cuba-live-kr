"""LLM 번역: 무료 등급 공급자를 순서대로 시도한다 (실패·한도 초과·품질 검증 실패 시 다음으로).

공급자 종류
  gemini  Google AI Studio API (GEMINI_API_KEY).
          model 에 "auto:pro" / "auto:flash" / "auto:flash-lite" 를 주면 실행 시점에
          ListModels 로 해당 계열의 최신 정식 모델을 골라 쓴다(모델 세대가 바뀌어도 설정 수정 불필요).
  openai  OpenAI 호환 Chat Completions (base_url, key_env 지정). 선택 사항.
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


GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
_gemini_models: list[str] | None = None


_dead_models: set[str] = set()  # 이번 실행에서 404(사용 불가)가 난 모델


def gemini_candidates(model: str, key: str) -> list[str]:
    """'auto:<계열>' -> 해당 계열 후보 모델 id 목록(버전 높은 순, 같은 버전이면 정식 우선, 마지막에 -latest 별칭).

    ListModels 에는 신규 사용자가 쓸 수 없는 옛 모델도 남아 있으므로, 호출자가 앞에서부터 시도하며
    404 가 나면 다음 후보로 넘어간다.
    """
    global _gemini_models
    if not model.startswith("auto:"):
        return [model]
    tier = model[5:]
    if _gemini_models is None:
        r = requests.get(f"{GEMINI_BASE}/models", params={"pageSize": 1000},
                         headers={"x-goog-api-key": key}, timeout=30)
        if r.status_code != 200:
            raise ProviderError(f"모델 목록 조회 실패 HTTP {r.status_code}: {r.text[:200]}")
        _gemini_models = [m["name"].removeprefix("models/") for m in r.json().get("models", [])
                          if "generateContent" in m.get("supportedGenerationMethods", [])]
    cands = []
    for name in _gemini_models:
        m = re.fullmatch(rf"gemini-(\d+(?:\.\d+)?)-{re.escape(tier)}(-preview(?:-[\w-]+)?)?", name)
        if m:
            cands.append((float(m.group(1)), m.group(2) is None, name))
    out = [name for *_, name in sorted(cands, reverse=True)]
    alias = f"gemini-{tier}-latest"
    if alias in _gemini_models:
        out.append(alias)
    out = [m for m in out if m not in _dead_models]
    if not out:
        raise ProviderError(f"'{tier}' 계열에 사용 가능한 모델 없음")
    return out[:5]


def _call_gemini(p: dict, system: str, user: str) -> str:
    key = os.environ.get(p.get("key_env", "GEMINI_API_KEY"), "")
    if not key:
        raise ProviderError("API 키 없음 (저장소 Secrets 에 GEMINI_API_KEY 등록 필요)")
    last = None
    for model in gemini_candidates(p["model"], key):
        try:
            return _gemini_generate(p, model, key, system, user)
        except ModelUnavailable as ex:
            _dead_models.add(model)
            last = ex
            print(f"  · {model} 사용 불가 → 다음 후보", flush=True)
    raise ProviderError(f"사용 가능한 모델 없음 (마지막 오류: {last})")


class ModelUnavailable(ProviderError):
    pass


def _gemini_generate(p: dict, model: str, key: str, system: str, user: str) -> str:
    p["resolved"] = model
    url = f"{GEMINI_BASE}/models/{model}:generateContent"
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
    if r.status_code == 404:
        raise ModelUnavailable(f"HTTP 404: {r.text[:200]}")
    if r.status_code != 200:
        raise ProviderError(f"HTTP {r.status_code}: {r.text[:300]}")
    try:
        data = r.json()
        return "".join(part.get("text", "") for part in data["candidates"][0]["content"]["parts"])
    except (ValueError, KeyError, IndexError, TypeError):
        raise ProviderError(f"응답 형식 오류: {r.text[:300]}")


def _call_openai(p: dict, system: str, user: str) -> str:
    key = os.environ.get(p.get("key_env", "OPENAI_API_KEY"), "")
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


def _is_transient(ex: Exception) -> bool:
    """잠깐 뒤 다시 시도할 만한 오류(수요 과다·서버 오류). 타임아웃은 시간을 많이 쓰므로 재시도하지 않는다."""
    return isinstance(ex, ProviderError) and bool(re.match(r"HTTP (500|502|503|504)", str(ex)))


def translate(entries: list[Entry], providers: list[dict], batch_size: int = 3, log=print,
              waited: dict[str, float] | None = None,
              deadline: float | None = None) -> tuple[dict[str, dict], set[str]]:
    """entries -> ({id: 결과 dict}, 품질 검증에서 떨어진 id 집합).

    끝까지 실패한 항목은 결과에 없다(다음 실행에서 재시도). 공급자 오류(키 없음·한도 초과 등)만으로
    실패한 항목은 두 번째 집합에 들어가지 않는다 — 환경 문제로 항목이 영구 제외되지 않게 하기 위함.

    waited: 항목별 대기 시간(분). 공급자에 min_pending_minutes 가 있으면 그만큼 기다린 항목만 넘긴다
            (품질이 낮은 모델은 상위 모델이 계속 실패할 때만 쓰기 위함).
    deadline: 이 시각(time.time())이 지나면 새 묶음을 시작하지 않는다(남은 항목은 다음 실행).
    """
    system = _system_prompt()
    waited = waited or {}
    exhausted: set[int] = set()  # 이번 실행에서 한도 초과(429)가 난 공급자 — 다시 부르지 않는다
    done: dict[str, dict] = {}
    rejected: set[str] = set()
    for i in range(0, len(entries), batch_size):
        if deadline and time.time() > deadline:
            log(f"  · 시간 예산 초과 — 남은 {len(entries) - i}건은 다음 실행에서 처리")
            break
        pending = entries[i:i + batch_size]
        for pi, p in enumerate(providers):
            if not pending:
                break
            if pi in exhausted:
                continue
            min_wait = p.get("min_pending_minutes", 0)
            batch = [e for e in pending if waited.get(e.id, 0) >= min_wait]
            if not batch:
                log(f"  · {p['kind']}:{p['model']} 건너뜀 (대기 {min_wait}분 미만 — 다음 실행에서 상위 모델 재시도)")
                continue
            name = f"{p['kind']}:{p['model']}"
            items = None
            for attempt in (1, 2):
                try:
                    t0 = time.time()
                    raw = CALLERS[p["kind"]](p, system, _user_prompt(batch))
                    name = f"{p['kind']}:{p.get('resolved', p['model'])}"
                    items = json.loads(re.sub(r"^```(?:json)?|```$", "", raw.strip()))["items"]
                    break
                except (ProviderError, requests.RequestException, json.JSONDecodeError, KeyError, TypeError) as ex:
                    log(f"  ✗ {name}: {str(ex)[:200]}")
                    if str(ex).startswith("HTTP 429") or "사용 가능한 모델 없음" in str(ex):
                        exhausted.add(pi)
                        log("    한도 초과/사용 불가 — 이번 실행에서는 이 공급자를 건너뜀")
                        break
                    if attempt == 1 and _is_transient(ex):
                        log("    10초 뒤 재시도")
                        time.sleep(10)
                        continue
                    break
            if items is None:
                continue
            by_id = {it.get("id"): it for it in items if isinstance(it, dict)}
            ok = 0
            for e in batch:
                r = by_id.get(e.id)
                reason = "응답 누락" if r is None else validate(e, r)
                if reason:
                    log(f"  ✗ {name} {e.id}: {reason}")
                    rejected.add(e.id)
                else:
                    r["model"] = name
                    done[e.id] = r
                    ok += 1
            log(f"  ✓ {name}: {ok}/{len(batch)}건 ({time.time() - t0:.1f}s)")
            pending = [e for e in pending if e.id not in done]
    return done, rejected - done.keys()
