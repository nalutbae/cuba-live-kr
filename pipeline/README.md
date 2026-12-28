# 자동 동기화 파이프라인

AI 에이전트 없이 15분마다 실행되는 고정 스크립트입니다. LLM은 **신규 항목 번역에만** 쓰고, 신규 항목이 없으면 호출하지 않습니다.

```
GitHub Actions (*/15)
 └ pipeline/sync.py
    ├ sources.py   AJ(AMP JSON-LD) · Cubadebate(section.mam-article) · RT(card-list) 파싱
    ├ state.json   이미 처리한 항목 id → 중복 번역 방지
    ├ translate.py 무료 공급자를 순서대로 시도 + 품질 검증 (style_guide.md, examples.json)
    └ news.json / news.js 갱신 → 변경 있을 때만 commit/push → GitHub Pages
```

## 처음 설정
1. Google AI Studio(https://aistudio.google.com/apikey)에서 무료 API 키를 발급받아 저장소 Settings → Secrets and variables → Actions에 `GEMINI_API_KEY`로 등록합니다. 결제 정보를 연결하지 않은 프로젝트의 키를 쓰면 과금되지 않습니다.
2. Settings → Pages → Source를 "Deploy from a branch", `main` / `(root)`로 설정합니다.
3. Settings → Actions → General → Workflow permissions를 "Read and write"로 설정합니다.
4. Actions 탭에서 `sync` → Run workflow로 한 번 실행해 결과를 확인합니다.

## 자주 하는 작업
| 작업 | 방법 |
|---|---|
| 새 사건·새 라이브블로그 추적 | `config.json`의 `urls` 교체 (AJ는 `discover`가 `/where/cuba/`에서 최근 라이브블로그를 자동 탐색) |
| 번역 문체·용어 수정 | `style_guide.md`의 원칙과 용어집 수정 |
| 모델 변경·순서 조정 | `config.json`의 `providers` (위에서부터 시도). `auto:pro`·`auto:flash`·`auto:flash-lite`는 실행할 때 해당 계열의 최신 정식 모델로 자동 선택. 특정 모델 고정은 `"model": "gemini-x.y-flash"`. 다른 OpenAI 호환 API는 `{"kind": "openai", "base_url": ..., "model": ..., "key_env": ...}` 추가 |
| 로컬 점검 | `pip install -r requirements.txt && python pipeline/sync.py --dry-run` |
| 수집 중단 | Actions 탭에서 `sync` 워크플로우 Disable |

## 동작 규칙
- 번역 결과는 한국어 비율, 길이, 태그 목록, X 게시물 번역 누락을 검사합니다. 검사에 실패하면 다음 공급자에게 넘깁니다.
- 모든 공급자가 실패한 항목은 게시하지 않고 다음 실행에서 다시 시도합니다. 응답은 받았지만 품질 검증에서 5회 떨어진 항목만 영구 제외하고, 키 없음·한도 초과 같은 환경 문제는 횟수에 넣지 않습니다. 번역이 전부 실패하면 워크플로우가 실패로 표시되어 GitHub가 메일로 알려 줍니다.
- Gemini 무료 등급은 계열(모델)마다 한도가 따로라서 Pro → Flash → Flash-Lite 순으로 넘어가며 한도를 나눠 씁니다. 무료 등급 입력은 Google 제품 개선에 쓰일 수 있습니다(공개 뉴스라 문제없음).
- 본문 끝의 출처·시각 표기, `AJ:`/`RT:` 접두사, KST 변환, 정렬은 코드가 처리합니다(LLM에 맡기지 않음).
- 무료 등급 한도는 공급자 정책에 따라 바뀝니다. 한도를 넘으면 다음 공급자로 넘어가므로, Actions 로그의 `✗ ... HTTP 429`를 보고 순서를 조정하면 됩니다.
