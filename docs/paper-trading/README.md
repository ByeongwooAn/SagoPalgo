# 모의매매 테스트

전략 문서와 실행 기간별 결과를 관리합니다. 2026년 11월 30일 전환 이후 여섯 종목이 **공유 가상 현금 100만 원**을 사용합니다. 각 종목의 체결과 보유는 기존 실행 ID로 기록하고 매수는 회당 최대 10만 원입니다. [공통 전략 규칙](strategies/sk-hynix-five-percent.md)

| 실행 | 종목 | 시험 거래일 | 결과 경로 |
| --- | --- | --- | --- |
| `2026-11-27-000660` | SK하이닉스 `000660` | 11월 27일 기동 이후 ~ 12월 4일 KRX 마감 | [일별](reports/2026-11-27-000660/daily/) · [최종](reports/2026-11-27-000660/final.md) |
| `2026-11-30-005930` | 삼성전자 `005930` | 11월 30일 기동 이후 ~ 12월 4일 KRX 마감 | [일별](reports/2026-11-30-005930/daily/) · [최종](reports/2026-11-30-005930/final.md) |
| `2026-11-30-005380` | 현대자동차 `005380` | 11월 30일 기동 이후 ~ 12월 4일 KRX 마감 | [일별](reports/2026-11-30-005380/daily/) · [최종](reports/2026-11-30-005380/final.md) |
| `2026-11-30-012330` | 현대모비스 `012330` | 11월 30일 기동 이후 ~ 12월 4일 KRX 마감 | [일별](reports/2026-11-30-012330/daily/) · [최종](reports/2026-11-30-012330/final.md) |
| `2026-11-30-nvda` | 엔비디아 `NVDA` | 11월 30일 ~ 12월 4일 NASDAQ 현지 거래일 | [일별](reports/2026-11-30-nvda/daily/) · [최종](reports/2026-11-30-nvda/final.md) |
| `2026-11-30-aapl` | 애플 `AAPL` | 11월 30일 ~ 12월 4일 NASDAQ 현지 거래일 | [일별](reports/2026-11-30-aapl/daily/) · [최종](reports/2026-11-30-aapl/final.md) |

이 기간 NASDAQ 정규장은 한국시간 23:30부터 다음 날 06:00까지입니다. 미국 종목의 보고서 파일명은 미국 현지 거래일이고, 체결 시각은 한국시간입니다. USD 시세는 이 시험에서 **1 USD = 1,500원**으로 고정 환산합니다. 환율 변동에 따른 손익은 모형 범위 밖입니다. [NASDAQ 거래 달력](https://www.nasdaq.com/holidayandtradinghours)

## 공유 계좌와 초기 주문

11월 30일 15:05 KST 사용자 요청으로 각 종목에 **최대 10만 원 모의매수 주문**을 한 번씩 등록했습니다. 이 초기 주문은 거래소 정규장의 유효한 다음 시세로 처리하며, 수수료와 소수점 수량 내림으로 실제 차감액이 10만 원보다 작을 수 있습니다. 예약 현금은 체결 또는 종료 시 정산합니다. 이후에는 종목별 자동 규칙을 적용하고, 매도 순수령액은 공유 현금으로 돌아갑니다.

같은 날 가상 현금 100만 원을 추가 납입해 **총 자본금 200만 원**으로 진행합니다. 입금은 공유 SQLite에 시각·금액·요청 번호로 기록되고 주문 가능 현금에 반영됩니다. 일별 순손익은 당일 입금분을 제외하고, 최종 순손익은 마감 순자산에서 총 납입 자본금을 차감합니다.

최초 전환은 여섯 작업자를 정지한 뒤 원장과 기존 예약을 검증한 상태에서 아래 순서로 진행합니다. 공유 SQLite 원장이 있는 상태에서 등록을 재호출하면 기존 주문을 이어갑니다. 서비스는 Docker 볼륨에서 현금·예약·종목 상태를 복원합니다.

```powershell
docker compose -f compose.paper-trading.yml stop trial samsung hyundai-motor hyundai-mobis nvidia apple
docker compose -f compose.paper-trading.yml run --rm --no-deps -T trial python shared_account.py --config trials/shared-2026-11-30.json
docker compose -f compose.paper-trading.yml up -d --no-build
```

이미 등록한 공유 계좌에 가상 현금을 추가할 때에는 작업자 이미지를 먼저 갱신하고 입금 관리 명령을 실행합니다. 같은 입금 요청 번호와 금액을 재전송하면 한 건으로 처리됩니다.

```powershell
docker compose -f compose.paper-trading.yml run --rm --no-deps -T trial python shared_account.py --deposit 1000000 --deposit-id 2026-11-30-capital-1000000-1
```

## 결과 파일

- `reports/<실행 ID>/status.json`에 최근 기동 상태, 수신 건수, 마지막 거래소 시각과 보류 이유를 기록합니다.
- `reports/<실행 ID>/dashboard.json`에 사고팔고 앱이 읽는 실행 상태, 최초 매수 기준, 가상 잔고, 손익과 최근 자동 체결을 기록합니다. 앱의 **모의 → AI 자동 모의매매**에서 종목을 선택하면 15초 간격으로 갱신합니다.
- `reports/<실행 ID>/daily/<거래일>.md`에 주문·체결별 근거와 결과, 마감 가상 현금과 보유 수량, 일일 순손익과 실현·미실현손익을 기록합니다. 주문이 없는 거래일에도 보고서를 저장합니다.
- `reports/shared-2026-11-30/daily/<거래일>.md`와 `final.md`에 공유 현금, 순자산과 일일·최종 손익을 집계합니다. 같은 거래일의 KRX와 NASDAQ 마감이 모두 기록된 뒤 생성합니다. 종목별 보고서는 공유 계좌의 종목 손익 기여를 보여줍니다.
- `reports/<실행 ID>/final.md`에 거래일별 요약, 총손익·수익률, 최대 보유 매입원가, 관측 기준 최대 낙폭, 잔여 보유를 기록합니다. 예정 시각은 종료일 장 마감 2분 후입니다. 가격 조회 실패 시 자료 대기로 표시하고 복구 후 갱신합니다.
- 보고서는 Windows 작업 폴더에 남는 로컬 실행 결과입니다. Docker 볼륨에는 실행별 원장과 KIS 시세 조회용 토큰 캐시가 별도로 저장됩니다.
- 앱의 **모의 → AI 자동 모의매매 → 보고서**에서 현재 선택한 종목과 공유 계좌의 보고서를 엽니다. 일별 목록에는 저장된 거래일이 최근 날짜부터 표시됩니다. 최종 보고서는 파일 생성까지 대기 상태로 표시되며, 생성 후 열면 표의 거래일에서 해당 일별 보고서로 이동할 수 있습니다. 목록의 새로고침 버튼으로 새 보고서를 확인할 수 있고, 이미 저장된 보고서는 모의매매 작업이 멈춰도 조회할 수 있습니다.

## Docker 실행과 재개

초기 등록 및 이후 Docker Desktop을 시작한 뒤 상태를 확인할 때 저장소 루트에서 실행합니다. 개발용 Compose 프로젝트와 모의매매용 Compose 프로젝트는 분리되어 있습니다.

```powershell
docker compose -f compose.paper-trading.yml build trial
docker compose -f compose.paper-trading.yml up -d --no-build
docker compose -f compose.paper-trading.yml ps
docker compose -f compose.paper-trading.yml logs --tail 30 trial
```

초기 등록 이후에는 Docker Desktop이 컨테이너를 다시 시작하면 기존 원장을 읽어 자동 재개합니다. Docker가 꺼진 구간에는 체결을 소급 생성하지 않고 일별 보고서에 관측 공백을 남깁니다. 마감 시점에 Docker가 꺼져 있으면 다시 켰을 때 날짜가 일치하는 종가를 조회해 보고서를 생성합니다. 컨테이너를 직접 중지하거나 제거했다면 위의 `up`으로 다시 등록합니다. 기존 원장을 이어가려면 `trial-state` 볼륨을 보존해야 합니다.

후속 테스트는 `docker/paper-trading/trials/`에 새 실행 ID와 세션 일정을 추가하고 `SAGOPALGO_PAPER_TRIAL_ID`로 선택합니다. 실행 ID는 `YYYY-MM-DD-종목코드`를 기본으로 하고 같은 날의 반복 실행에는 영문 또는 숫자 접미사를 붙입니다. 실행 ID마다 원장과 보고서가 생성됩니다.

두 Compose 프로젝트에 같은 `SAGOPALGO_PAPER_TRIAL_ID`를 사용하면 해당 실행이 앱의 기본값입니다. 앱에서 추가 실행을 선택하려면 Spring 쪽 `SAGOPALGO_PAPER_ADDITIONAL_TRIALS`에 해당 실행 ID를 쉼표로 연결합니다. `SAGOPALGO_PAPER_SMA_START`의 기본값은 2026-11-30입니다. 미국 실행 달력은 현재 2026년 NASDAQ 기준으로 검증합니다.

Spring의 `SAGOPALGO_PAPER_SHARED_REPORT_ID`는 앱에서 열 공유 계좌 보고서 폴더를 지정합니다. 공유 전환 거래일이 달라진 후속 실행은 `shared-YYYY-MM-DD`에 해당하는 값을 설정합니다. 이 값의 Compose 기본값은 `shared-2026-11-30`입니다.
