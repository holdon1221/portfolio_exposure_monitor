# Portfolio Exposure Monitor — PRD

개인용, 읽기 전용

## 1. 목적과 범위

여러 증권 계좌와 암호화폐 계좌의 잔고와 포지션을 매 UTC 분마다 수집하여 전체 순자산과 섹터·기업별 실질 익스포저를 저장하고 스마트폰에서 조회한다. 모든 하위 계좌를 개별 식별한다. 주문, 출금, 투자 추천은 범위 밖이다. 무료 운영을 우선한다.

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
- ETF-of-ETF는 재귀 분해, 순환 참조 및 중복 방지. 레버리지/인버스 ETF는 실제 파생 노출을 확보하면 우선 사용하고 아니면 기초지수×목표 일간 배율로 근사한다. 담보 현금과 기초지수 노출을 이중 계상하지 않는다.
- 펀드 기준가만 존재하면 최신 공식 기준가 사용, 실시간 시세로 가장하지 않는다.

## 5. 분류 규칙

주식은 11개 섹터(IT, Health Care, Financials, Communication Services, Consumer Discretionary, Consumer Staples, Industrials, Energy, Materials, Utilities, Real Estate)를 기본으로 산업군/산업/하위산업까지 가능한 모든 종목을 분류한다. 공식 GICS 라이선스가 확보되지 않으면 공개 분류 기반 자체 taxonomy를 사용하고 GICS 공식 데이터라고 표시하지 않는다. 반도체·제약·사이버보안 등은 하위 계층 또는 별도 테마 태그로 관리하며 동일 집계 레벨에서 중복 합산하지 않는다.

별도 자산군: Cryptocurrency(개별 코인), Fixed Income(발행자·만기·신용), Commodities(개별 원자재), Cash(통화별), Stablecoins(개별 토큰), Other(상품은 확인되나 끝까지 분류 불가), Unknown data(조회/구성/가격 누락). 현금은 Other가 아니다. ETF 내부 현금과 계좌 현금은 구분한다. 미분류 자산은 자동 재분류 큐에 넣고 근거·분류 버전·신뢰도를 저장한다. 분류 가능한 모든 소액 종목 포함; 잔여 비중을 임의 분배하거나 100%로 강제 정규화하지 않는다.

## 6. 계산 명세

기준 통화 KRW(설정으로 USD 전환), 모든 금액은 Decimal 또는 정밀도 보장 방식. NAV = 계좌별 순자산의 KRW 환산 합계. 증권사 제공 총평가액의 포함 범위를 검증하고 현금·미결제·미실현손익을 중복 가산하지 않는다. OKX equity에 포함된 증거금과 미실현손익을 다시 더하지 않는다. 내부 이체 및 subaccount 집계 중복 방지. USDT/USDC는 USD와 동일하다고 가정하지 않고 실제 환율 사용.

직접 현물 노출 = 수량 × 가격 × 환율. 선물 노출 = 방향 × 계약수 × 계약 명세에 따른 기초자산 명목가치(선형/역선형 구분) × 환율. 옵션 등 비선형 상품은 delta-adjusted exposure와 명목가치를 구분하며 지원하지 않는 경우 Unknown data로 표시한다. 레버리지 설정값이나 증거금 자체를 선물 명목가치로 사용하지 않는다.

ETF 노출 E(i,s) = ETF 평가액 × 기초자산 유효 노출계수 × 섹터 비중. 실제 파생 노출을 사용하는 경우 배율을 다시 곱하지 않는다. 모든 기초자산 leaf에서 부호를 보존한다. 섹터별 Long = 양의 leaf 합, Short = 음의 leaf 절댓값 합, Net = Long − Short, Gross = Long + Short. 비율 = 해당 금액 / 전체 NAV × 100. NAV가 0 이하이면 비율 미정의. 현금은 위험자산 Gross/Net에서 제외하고 별도 표시한다. Gross는 상쇄 전 기준이며 기업별 상쇄 후 gross가 필요하면 별도 지표로 표시한다.

자본 배분은 순자산 기준으로 표시하며 위험 노출과 혼합하지 않는다. 선물 증거금은 담보 상태로 별도 표시한다. 자본 배분 합계와 익스포저 합계는 서로 같을 필요 없다. 분류 커버리지는 절대 위험 노출 기준으로 계산하고 분모/미확인 노출을 명시한다. 계좌 누락 시 전체 커버리지를 확정하지 않는다.

예시 테스트: NAV 6,000만원, QQQ 1,000만원(반도체 25%, SW 30%, 인터넷 20%, 나머지 분류 미확인 25%), SMH 500만원, USD 500만원(2x), RXL 500만원(2x), ETH 선물 short 300만원. 반도체 1,750만원, 헬스케어 1,000만원, SW 300만원, 인터넷 200만원, Unknown data 250만원, ETH short 300만원. Gross 3,800만원(63.333%), Net 3,200만원(53.333%). 나머지 NAV의 자산 구성이 주어지지 않았으므로 이 값은 해당 포지션 기여분이지 전체 포트폴리오 노출이 아니다.

## 8. 모바일 UI 및 API

FastAPI + 반응형 HTML/JS + ECharts + PWA manifest/service worker. API와 금융 응답은 service worker 캐시 금지, 오프라인 시 오래된 값임을 표시한다. 로그인/접근제어 적용. 화면 활성 중 5~10초 polling 또는 SSE; 실제 데이터는 60초 간격. 홈 화면 아이콘 설치 지원. 네이티브 홈 위젯은 선택 사항이며 OS 정책상 1분 갱신 보장하지 않는다.

- Overview: 전체 NAV, 현금, 스테이블코인, Gross/Net, 계좌 커버리지, 마지막 정상 갱신 시각, 기간별 NAV 차트.
- Exposure: 자산군/섹터/산업군/산업/기업 계층 drill-down, Long/Short/Net/Gross 전환, 계좌 및 기간 필터, Other와 Unknown data 별도.
- Accounts: 모든 하위 계좌, 잔고/포지션/현금, 인증 및 조회 상태, 데이터 기준 시각.
- ETF: 보유 ETF별 전체 구성, 공식/추정 비중, 레버리지 방법, 다음 리밸런싱, 실제 반영 상태 및 출처.
- History: 1분 이력, 장기간 조회는 서버에서 집계. 입출금 자료가 충분할 때만 현금흐름 조정 수익률/MDD 제공.

API: GET /v1/portfolio/latest, /history?from=&to=&resolution=, /exposures?level=&account=, /accounts, /accounts/{id}/positions, /etfs, /etfs/{id}/holdings, /rebalance-events, /health. 응답 공통: as_of, retrieved_at, revision, quality, missing_accounts, stale_sources. 페이지네이션 및 입력 범위 검증. 주문/출금 endpoint 없음.
