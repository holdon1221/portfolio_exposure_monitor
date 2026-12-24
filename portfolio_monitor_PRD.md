# Portfolio Exposure Monitor — PRD

버전 1.0 | 2026-12-17 | 개인용, 읽기 전용 | 구현 전 요구사항 및 기술 설계

## 1. 목적과 범위

신한투자증권, 토스증권, 키움증권, 미래에셋 ISA 및 연금저축펀드, OKX Main/Sub1/Sub2의 실제 잔고와 포지션을 무인 수집하여 매 UTC 분마다 전체 순자산과 섹터·기업별 실질 익스포저를 저장하고 스마트폰에서 조회한다. 증권사 4곳과 OKX 3개 로그인/연동 단위는 실제 금융계좌 수와 다르다. 미래에셋 두 계좌를 포함하여 모든 하위 계좌를 개별 식별한다. 주문, 출금, 투자 추천은 범위 밖이다. 초기 인증 등록은 허용하되 일상적인 수동 입력·동기화는 허용하지 않는다. 무료 운영을 우선하되 유료 계약은 사용자 승인 전 금지한다.

## 2. 성공 조건 및 선행 검증 (Gate 0)

| 연동 | 우선 경로 | 검증 항목 |
|---|---|---|
| OKX 3계좌 | 공식 V5 REST, 읽기 전용 키 | 계좌 equity, 현물, 파생상품, funding/earn 포함 범위, 계약 단위, hedge mode, subaccount 중복 |
| 토스 | 공식 Open API | 국내/해외 보유량, 현금, 미결제, 토큰 갱신, 호출 한도 |
| 키움 | 공식 REST API | 실제 보유 계좌 유형 및 해외주식 지원 여부, 잔고/예수금, 인증 |
| 신한 | 공식 API 우선, Oh-My-Stock-MCP 대안 | 실제 계좌 종류, Windows 의존성, 무인 인증, 호출 정책 |
| 미래에셋 ISA | 공식/허가된 중계 API 우선, MCP 대안 | ISA 종목별 수량, 현금, 미결제, 인증 |
| 미래에셋 연금저축펀드 | 공식/허가된 중계 API 우선, MCP 확장 검토 | ETF 및 펀드 수량, 기준가, 현금, 연금계좌 식별, 인증 |

공급자별 연동 검증에는 세션 만료 및 재시작 시험, 증권사 화면과 잔고 대조, 호출 제한 및 이용약관 확인이 포함된다. MFA/CAPTCHA 우회 금지. 인증이 사용자 개입을 요구하면 완전 무인 요건 미충족으로 기록하고 대체 공급자를 검토한다. CODEF/쿠콘은 개인 계약, 연금/ISA 지원, 호출 비용, 자동 인증 확인 전 채택하지 않는다. 실패한 계좌를 제외한 합계를 전체 자산으로 표시하지 않는다.

## 3. 프로그램 흐름도

```mermaid
flowchart TD
 A[서비스 시작: 설정·DB·비밀정보 로드] --> B[계좌 및 상품 레지스트리 검증]
 B --> C[UTC 분 경계 스케줄러]
 C --> D[계좌별 병렬 조회: timeout·rate limit]
 C --> E[가격·환율 조회]
 D --> F{조회 및 정합성 검증}
 F -->|성공| G[원본 저장 및 정규화]
 F -->|실패| H[실패 기록·제한적 재시도·마지막 정상값 표시]
 G --> I[신규 상품 탐지]
 I --> J{ETF 또는 파생상품?}
 J -->|예| K[기초자산·ETF 구성 버전 조회]
 J -->|아니오| L[자산 분류 조회]
 K --> M[재귀 분해 및 레버리지 반영]
 M --> L
 E --> N[시점 정렬 및 평가]
 L --> N
 H --> N
 N --> O[순자산·Long·Short·Net·Gross 계산]
 O --> P{정합성·커버리지 검증}
 P -->|통과| Q[분 단위 snapshot 원자적 저장]
 P -->|불완전| R[부분/추정 snapshot 및 원인 저장]
 Q --> S[FastAPI 읽기 API]
 R --> S
 S --> T[모바일 PWA: 최신값·이력·상태]
 Q --> C
 R --> C
 U[독립 ETF 메타데이터 작업: 매일 및 이벤트 시] --> V[공식 구성·지수 방법론·공지 조회]
 V --> W[발표일·예정일·실제 적용일 구분]
 W --> X[검증 후 새 구성 버전 저장]
 X --> K
```

스케줄러는 이전 작업이 지연되더라도 중복 실행하지 않는다. 계좌별 독립 timeout 및 제한된 exponential backoff+jitter 적용. 매 분 마감 시점까지 수집된 데이터로 snapshot 생성, 늦게 도착한 데이터는 별도 revision으로 저장한다. 조회 실패는 0 잔고로 대체하지 않는다. 원본 응답은 민감정보를 제거한 뒤 저장하고 파싱 실패를 별도 기록한다.

## 4. ETF 구성 및 리밸런싱 흐름

```mermaid
flowchart TD
 A[신규 ETF 감지 또는 정기 작업] --> B[ISIN·거래소·운용사·추종지수 식별]
 B --> C[공식 holdings/PDF/PCF 및 지수 methodology 확보]
 C --> D{전체 구성 확보?}
 D -->|아니오| E[누락 비중 Unknown data 기록·재시도]
 D -->|예| F[구성 수량·비중·기준일 검증]
 F --> G[기업 ID 정규화 및 산업 분류]
 G --> H[버전 저장: effective_at·published_at·retrieved_at]
 H --> I[매일 공지 및 구성 변경 감시]
 I --> J{리밸런싱 예정 또는 비정기 변경?}
 J -->|예| K[예정/발표/시행/확인 상태 기록]
 K --> L[적용일 전후 공식 신규 구성 재조회]
 L --> F
 J -->|아니오| M[매분 가격으로 비중 추정]
 H --> M
 M --> N[ETF 재귀 분해·섹터 및 기업 노출 계산]
 E --> N
```

- 신규 ETF는 자동 등록한다. 식별 불확실 시 Unknown data로 표시하며 추측 매핑하지 않는다.
- 우선 출처: 운용사 전체 holdings, 공식 지수 구성/방법론, 국내 ETF KRX PCF 및 운용사 공시. PCF는 실제 보유 전체와 다를 수 있어 출처 유형을 명시한다. 상위 10개만 제공하는 자료로 전체 비중을 재구성하지 않는다.
- ETF별 정기 리밸런싱 규칙, 휴장일, 발표일, 적용일(장 마감 전후 포함), 재편입/편출, 비정기 변경을 관리한다. 액티브 ETF는 정기 일정이 없을 수 있으며 일별 holdings 변경을 감시한다.
- 매일 전체 구성 재조회 및 해시 비교. 예정일 전후에는 공급자 허용 범위 내 추가 조회. 신규 구성의 실제 적용일 및 공개 시점을 확인한 후 활성화한다. 예정일에 신규 자료가 없으면 pending/stale로 표시하고 기존 구성 기반 추정치를 유지한다. 소급 정정은 별도 revision이며 당시 알 수 있었던 값은 보존한다.
- 구성 수량이 있으면 수량×현재 가격×환율로 재평가한다. 비중만 있으면 기준 시점 가격 대비 수익률로 drift를 추정한다. 현금, 배당, 기업행동, 환율, 파생상품 변경을 고려하며 자료 부족 시 추정으로 표시한다. 장중 실제 운용사 포지션을 안다고 주장하지 않는다.
- ETF-of-ETF는 재귀 분해, 순환 참조 및 중복 방지. 레버리지·인버스·단일 섹터·대표 지수·커버드콜·채권 ETF는 13장 상품 기준 계산을 따른다(내부 스왑·선물·담보를 추가 합산하지 않는다).
- 펀드 기준가만 존재하면 최신 공식 기준가 사용, 실시간 시세로 가장하지 않는다.

## 5. 분류 규칙

주식은 11개 섹터(IT, Health Care, Financials, Communication Services, Consumer Discretionary, Consumer Staples, Industrials, Energy, Materials, Utilities, Real Estate)를 기본으로 산업군/산업/하위산업까지 가능한 모든 종목을 분류한다. 공식 GICS 라이선스가 확보되지 않으면 공개 분류 기반 자체 taxonomy를 사용하고 GICS 공식 데이터라고 표시하지 않는다. 반도체·제약·사이버보안 등은 하위 계층 또는 별도 테마 태그로 관리하며 동일 집계 레벨에서 중복 합산하지 않는다.

별도 자산군: Cryptocurrency(개별 코인), Fixed Income(발행자·만기·신용), Commodities(개별 원자재), Cash(통화별), Stablecoins(개별 토큰), Other(상품은 확인되나 끝까지 분류 불가), Unknown data(조회/구성/가격 누락). 현금은 Other가 아니다. ETF 내부 현금과 계좌 현금은 구분한다. 미분류 자산은 자동 재분류 큐에 넣고 근거·분류 버전·신뢰도를 저장한다. 분류 가능한 모든 소액 종목 포함; 잔여 비중을 임의 분배하거나 100%로 강제 정규화하지 않는다.

## 6. 계산 명세

기준 통화 KRW(설정으로 USD 전환), 모든 금액은 Decimal 또는 정밀도 보장 방식. NAV = 계좌별 순자산의 KRW 환산 합계. 증권사 제공 총평가액의 포함 범위를 검증하고 현금·미결제·미실현손익을 중복 가산하지 않는다. OKX equity에 포함된 증거금과 미실현손익을 다시 더하지 않는다. 내부 이체 및 subaccount 집계 중복 방지. USDT/USDC는 USD와 동일하다고 가정하지 않고 실제 환율 사용.

직접 현물 노출 = 수량 × 가격 × 환율. 무기한 선물(OKX SWAP) 노출 = 방향 × 계약수 × 계약 명세에 따른 기초자산 명목가치(선형/역선형 구분) × 환율. 직접 보유 옵션과 만기 선물은 지원 범위 밖이며 해당 포지션만 미지원·미평가로 표시하고 계좌 수집은 유지한다. 레버리지 설정값이나 증거금 자체를 선물 명목가치로 사용하지 않는다.

ETF 노출 E(i,s) = ETF 평가액 × 기초자산 유효 노출계수 × 섹터 비중. 실제 파생 노출을 사용하는 경우 배율을 다시 곱하지 않는다. 모든 기초자산 leaf에서 부호를 보존한다. 섹터별 Long = 양의 leaf 합, Short = 음의 leaf 절댓값 합, Net = Long − Short, Gross = Long + Short. 비율 = 해당 금액 / 전체 NAV × 100. NAV가 0 이하이면 비율 미정의. 현금은 위험자산 Gross/Net에서 제외하고 별도 표시한다. Gross는 상쇄 전 기준이며 기업별 상쇄 후 gross가 필요하면 별도 지표로 표시한다.

자본 배분은 순자산 기준으로 표시하며 위험 노출과 혼합하지 않는다. 선물 증거금은 담보 상태로 별도 표시한다. 자본 배분 합계와 익스포저 합계는 서로 같을 필요 없다. 분류 커버리지는 절대 위험 노출 기준으로 계산하고 분모/미확인 노출을 명시한다. 계좌 누락 시 전체 커버리지를 확정하지 않는다.

예시 테스트: NAV 6,000만원, QQQ 1,000만원(반도체 25%, SW 30%, 인터넷 20%, 나머지 분류 미확인 25%), SMH 500만원, USD 500만원(2x), RXL 500만원(2x), ETH 선물 short 300만원. 반도체 1,750만원, 헬스케어 1,000만원, SW 300만원, 인터넷 200만원, Unknown data 250만원, ETH short 300만원. Gross 3,800만원(63.333%), Net 3,200만원(53.333%). 나머지 NAV의 자산 구성이 주어지지 않았으므로 이 값은 해당 포지션 기여분이지 전체 포트폴리오 노출이 아니다.

## 7. 데이터 모델

SQLite WAL, 단일 writer, UTC timestamp, 외래키 및 unique key, schema migration. 원본과 정규화/계산 결과 분리. 계좌 식별자는 내부 UUID 사용.

| 테이블 | 주요 필드 |
|---|---|
| accounts | account_id, provider, account_type, parent_id, enabled |
| collection_runs | run_id, scheduled_at, source_at, received_at, status, error_code |
| raw_responses | run_id, endpoint, redacted_payload, hash |
| account_snapshots | account_id, as_of, equity, currency, cash, liabilities, status |
| position_snapshots | account_id, instrument_id, as_of, quantity, side, mark, notional, margin, pnl |
| instruments | instrument_id, ISIN, MIC, ticker, currency, type, underlying_id, contract_spec |
| prices / fx_rates | instrument_or_pair, as_of, value, source, quality |
| etf_metadata | instrument_id, issuer, index_id, leverage, source, rebalance_rule |
| etf_versions / etf_holdings | version_id, effective_at, published_at, retrieved_at, hash, component_id, quantity, weight, exposure_factor |
| rebalance_events | ETF/index ID, announced_at, scheduled_at, effective_at, confirmed_at, status, source |
| classifications | instrument_id, taxonomy_version, hierarchy, source, valid_from, confidence |
| portfolio_snapshots | minute, revision, NAV, gross, net, completeness, calculation_version |
| exposure_snapshots | snapshot_id, dimension, entity_id, long, short, net, gross, quality |
| cash_flows | account_id, external_id, timestamp, amount, currency, transfer_group |

인덱스: 계좌/종목+시각, snapshot minute+revision, ETF version effective/published. 동일 원본 이벤트 중복 저장 방지. 원본 보존 정책은 초기 90일, 정규화 1분 데이터 장기 보존을 제안하며 용량 측정 후 확정. 일별 Parquet 아카이브 선택. SQLite online backup API 사용, 암호화 백업 및 복구 시험.

## 8. 모바일 UI 및 API

FastAPI + 반응형 HTML/JS + ECharts + PWA manifest/service worker. HTTPS는 Tailscale Serve 등 사설 접속으로 제공. API와 금융 응답은 service worker 캐시 금지, 오프라인 시 오래된 값임을 표시한다. 로그인/접근제어 적용. 화면 활성 중 5~10초 polling 또는 SSE; 실제 데이터는 60초 간격. 홈 화면 아이콘 설치 지원. 네이티브 홈 위젯은 선택 사항이며 OS 정책상 1분 갱신 보장하지 않는다.

- Overview: 전체 NAV, 현금, 스테이블코인, Gross/Net, 계좌 커버리지, 마지막 정상 갱신 시각, 기간별 NAV 차트.
- Exposure: 자산군/섹터/산업군/산업/기업 계층 drill-down, Long/Short/Net/Gross 전환, 계좌 및 기간 필터, Other와 Unknown data 별도.
- Accounts: 모든 하위 계좌, 잔고/포지션/현금, 인증 및 조회 상태, 데이터 기준 시각.
- ETF: 보유 ETF별 전체 구성, 공식/추정 비중, 레버리지 방법, 다음 리밸런싱, 실제 반영 상태 및 출처.
- History: 1분 이력, 장기간 조회는 서버에서 집계. 입출금 자료가 충분할 때만 현금흐름 조정 수익률/MDD 제공.

API: GET /v1/portfolio/latest, /history?from=&to=&resolution=, /exposures?level=&account=, /accounts, /accounts/{id}/positions, /etfs, /etfs/{id}/holdings, /rebalance-events, /health. 응답 공통: as_of, retrieved_at, revision, quality, missing_accounts, stale_sources. 페이지네이션 및 입력 범위 검증. 주문/출금 endpoint 없음.

## 9. 구현 구조 및 운영

```text
portfolio_monitor/
  pyproject.toml
  config.example.toml
  src/portfolio_monitor/
    adapters/        # okx, toss, kiwoom, shinhan, mirae
    market/          # prices, fx, issuer/index sources
    classification/  # taxonomy, identifier resolution
    etf/             # registry, versions, rebalance, look-through
    exposure/        # valuation, aggregation, reconciliation
    storage/         # migrations, repositories, backup
    collector.py     # scheduling and orchestration
    api.py           # read-only FastAPI
    web/             # PWA static assets
  tests/             # fixtures, unit, integration, replay
  deploy/            # systemd units, backup timer
```

Python + uv + asyncio/httpx + SQLite + FastAPI. 기존 Linux 서버 우선. 신한 공식 API가 Windows 전용이면 별도 Windows bridge를 검토하되 항상 켜진 호스트가 필요하므로 Gate 0에서 비용/운영 승인. MCP는 필요한 adapter에만 격리하고 버전 고정, upstream 변경 시험. systemd collector/API 별도 서비스, 자동 재시작, 단일 인스턴스 lock. 비밀정보는 환경변수/권한 제한 파일 또는 secret manager, git 및 로그 금지. OKX read-only 및 IP allowlist, 최소 권한, 외부 공개 포트 금지. Tailscale ACL로 사용자 기기만 허용. 인증 실패·계좌 누락·ETF 미갱신·디스크 부족 알림은 중복 억제. 증권사 이용약관과 데이터 라이선스 준수.

## 10. 검증 및 출시 기준

로컬 출시 기준은 6항에 명시한다.

1. Gate 0: 실제 계좌별 잔고/인증/호출 정책 및 무료 시세·ETF 전체 구성 확보 가능성 검증. 실패 시 대체 경로 확정 전 완전 자동화 달성 주장 금지.
2. Collector는 파싱, 정규화, 중복, timeout 및 재시작을 시험한다. 정상 공급자의 분당 snapshot 성공률 99.5%, 지연 p95 15초 이내를 운영 목표로 삼고 외부 장애를 포함한 실제 커버리지를 별도로 보고한다.
3. Exposure: 현물, 선형/역선형 선물, hedge mode, 레버리지/인버스 ETF, ETF-of-ETF, 현금, 미분류, 누락, 환율, 기업행동, 내부 이체 테스트. 합계 불변식과 증권사 NAV 대조. 가격/시각 차이 설명 불가 시 오류 처리.
4. ETF: 신규 매수, 편입/편출, 정기/비정기 변경, 휴장일, 공시 지연, 과거 버전 재생, 순환 참조, 구성 누락 시험. 미래 정보 사용 금지.
5. UI: Android/iOS 브라우저 및 PWA 설치, 사설 접속, 네트워크 끊김, stale 표시, 장기 차트 성능, 계좌 누락 상태 확인.
6. 로컬 출시는 검증된 최신 `main`을 기존 실행 환경에 반영하고, 연결된 실제 계좌의 1분 수집과 데이터 보존, 로컬 대시보드의 브라우저 동작을 확인한 뒤 진행한다. 별도로 기록할 운영 검증에는 실행 환경 재부팅, DB 복구, 키 교체, 디스크 부족, 알림 시험이 포함된다. 장기 운영 및 추가 연동 검증 결과도 별도로 기록한다.

## 11. 비용 및 미확정 사항

기존 서버 및 무료 오픈소스 우선. 서버 증설, 실시간 주식/환율 공급자, 공식 산업분류 라이선스, CODEF/쿠콘, Windows bridge 비용은 검증 전 미확정. 비용 발생 시 사전 승인. 실제 계좌별 API 지원, 특히 미래에셋 ISA/연금저축펀드 및 신한의 무인 인증은 최대 blocker. 공식 문서 및 실제 테스트 없이 지원 확정 금지. 모든 상품의 리밸런싱 날짜를 공개 자료만으로 확정할 수 있다는 보장도 없다. 신규 상품 미지원 시 자동 탐지 및 오류 표시까지는 필수이며 임의 추정 금지.

설계 기본값으로 KRW 기준, UTC 분 경계, SQLite, FastAPI/PWA, Tailscale, 99.5% SLO, 90일 원본 보존을 제안한다. 사용자가 명시한 요구사항은 완전 자동화, 1분 이력, 스마트폰 조회, 전체 계좌, ETF 구성 및 리밸런싱 반영, 모든 분류 가능 자산 분류, 현금과 Other 분리이다. 나머지 기본값은 구현 전 조정 가능하다.

## 12. 참고 출처 후보 (구현 시 공식 문서 재검증)

- OKX V5: https://www.okx.com/docs-v5/en/
- 키움 REST: https://openapi.kiwoom.com/
- 토스 Open API: https://corp.tossinvest.com/ko/open-api
- Oh-My-Stock-MCP: https://github.com/rootnix/Oh-My-Stock-MCP
- CODEF: https://codef.io/
- KRX: https://data.krx.co.kr/

위 링크는 조사 출발점이며 이 문서 작성 과정에서 실제 API 호출, 로그인, 비용 및 계좌 지원 범위를 새로 검증하지 않았다.

## 13. 계산 원칙 개정 (2026-12-20, 앞선 장과 충돌하면 이 장이 우선)

목적은 ETF 내부 회계·계약의 복원이 아니라 보유 자산 전체가 어떤 시장·자산군·섹터·지수·통화에 노출됐는지를 간결하고 일관되게 보여주는 것이다.

- 기준 통화 KRW로 환산하되 원 통화와 금액을 보존한다. 매수는 양수, 공매도는 음수.
- 일반 주식: 평가액을 가장 구체적인 세부업종(상위 계층 유지)에 반영한다.
- 상품 기준 ETF(로컬 상품 파일, Git 제외, 근거 문서·인용문·문서일자 필수): 익스포져 = 부호 있는 평가액 × 부호 있는 목표 배수. 단일 섹터·섹터 지수는 해당 분류 수준에 한 번만 반영하고 지수명·국가/지역은 별도 분석 축(태그)이다. 광범위 시장지수는 지수로 묶는다. 커버드콜은 기초자산 기준(옵션 별도 합산 없음, 근사치). 채권 ETF는 잔존만기 구간(초단기 ≤3개월, 단기 ≤3년, 중기 ≤10년, 장기 >10년, 경계값 설정 가능)이며 초단기채·MMF·RP는 현금성 자산이다. 목표 배수는 확인 근거 없이 상품명으로 추정하지 않는다. 상품 파일도 구성 자료도 없는 ETF는 공급자가 제공한 공식 종목명과 부호 있는 배수를 근거로 한다. 국내 상장 ETF는 종목명의 모든 요소가 해석되고 배수와 일치할 때만 주식(명시된 섹터·업종까지)·채권·원자재·외환·광범위 지수·현금성 자산으로 분류하며 근사치로 표시한다. 테마·배당·그룹주처럼 섹터가 특정되지 않으면 주식(섹터 미분류)이다. 혼합형(채권혼합, TDF, 자산배분)은 비중을 추정해 나누지 않고 혼합자산으로 둔다. 기초지수는 자산군·섹터와 독립된 축이며 섹터·테마·채권·원자재·레버리지·인버스 ETF도 근거가 있으면 지수별 익스포져에 표시한다. 지수 근거는 종목명, 금융위원회 증권상품시세정보(공공데이터포털, 매 영업일)의 기초지수명, 검토된 근거 파일(문서·일자), 증권사의 기초지수명 순이며 원 지수명을 보존하고 벤치마크 계열로 묶는다. 커버드콜·환노출형처럼 실제 추종지수가 대표 지수와 다른 상품은 개별 지수에서 원 지수로 따로 표시하고 지수 그룹에서만 대표 지수와 함께 묶는다. 구성종목으로 분해되는 ETF도 지수 축에서는 가장 바깥 펀드의 기초지수에 전액(ETF 내부 현금 제외) 반영하며, 상품 파일의 지수명도 같은 벤치마크 계열로 묶는다. 지수가 없는 자산(직접 보유 종목, 액티브 ETF)은 "지수 대상 아님", 기초지수 근거가 없는 ETF는 "지수 미확인"으로 구분한다. 지수별 화면은 개별 지수를 경제적 투자 대상이 같은 지수 그룹(주식은 지역·섹터·테마·스타일, 채권은 지역·발행 주체·만기, 원자재·통화·혼합은 종류)으로 묶어 기본 표시하고 개별 지수를 펼쳐 볼 수 있게 한다. 그룹 값은 개별 지수 값의 합이며, 지수명과 기록된 상품 정보로 판단할 수 없는 지수는 "지수 그룹 미확정"으로 사유와 함께 둔다. 종목명과 모순되는 공급자 지수는 쓰지 않고, 액티브 ETF의 비교지수는 추종지수로 쓰지 않는다. 종목명으로 결정되지 않으면 공급자의 과세유형(매매차익 비과세 = 국내주식형)을 근거로 쓴다. 채권의 국가·발행 주체·만기는 종목명에 명시된 경우에만 지정한다. 현금성 자산은 배수 1이면서 머니마켓, 익일·CD 91일 금리 또는 3개월 이하가 명시된 경우만이며, 만기 근거가 없는 초단기채 ETF는 채권이다. 배수를 확인할 수 없는 ETF는 +1배로 간주하지 않고 미평가로 둔다. 종목명이 해석되지 않으면 검토된 근거 파일의 투자설명서 등록 유형으로 자산군만 정하고, 그 근거도 없는 ETF는 배수의 부호를 적용한 데이터 부족이다. 구성 자료가 있는 ETF는 기존 look-through를 사용하며 누락분은 데이터 부족으로 둔다. 상품 단위 분류, 구성종목 분해, 직접 보유의 비율은 따로 표시한다.
- 선물: 실제 명목금액(거래소 제공값 또는 계약 명세, 선형/역선형 구분), 설정 레버리지를 다시 곱하지 않는다. 포지션 실배율 = |명목| ÷ 실제 배정 증거금(격리 마진에서만, 교차 마진은 산출 불가). 계좌 실배율 = 계좌 Gross ÷ 계좌 NAV, 분모가 유효하지 않으면 산출 불가.
- 현금 및 현금성 자산(법정통화 현금, 스테이블코인 토큰, MMF, RP, 초단기채, ETF 내부 현금성)은 NAV와 현금 구성에 포함하되 시장 리스크 Long/Short/Gross/Net에서 제외한다. ETF 내부 현금은 사용 가능 현금과 구분한다. 스테이블코인 토큰은 관련 기업 주식과 다른 자산군이다.
- Long = 양수 합, Short = 음수 절댓값 합, Gross = Long + Short, Net = Long − Short. 동일 자산의 Long/Short는 상쇄하지 않는다. 전체 실배율 = 전체 Gross ÷ 전체 NAV. NAV 대비 합계는 레버리지로 100%를 넘을 수 있고 Gross 구성비는 평가된 익스포져 기준 100%다.
- 통화: 보유·표시 통화 기준 자산 구성(레버리지 배수 미적용)과 명시적 FX 포지션(양쪽 통화 leg, Gross에는 한 번)을 구분한다. 선물 명목금액을 결제통화 FX 노출로 보지 않는다. 경제적 통화 노출·환헤지 분석은 범위 밖이다.
- 상태 구분: 기타(확인됐으나 세부 분류 밖), 미분류(섹터 미결정), 데이터 부족(가격·구성·원본 누락), 미평가(익스포져 미확정).
- 계산 기준 변경은 스냅샷의 calculation 버전(현재 calc-2026.12)과 집계 method로 식별하며 과거 스냅샷은 덮어쓰지 않는다.
