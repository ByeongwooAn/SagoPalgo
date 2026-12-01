import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:app_version/models/paper_trading.dart';
import 'package:app_version/repositories/paper_trading_repository.dart';
import 'package:app_version/screens/automated_paper_runs_screen.dart';

void main() {
  test('초기 매수 예약 없이 공유 계좌 요약을 읽는다', () {
    final account = AutomatedPaperSharedAccount.fromJson({
      'availableCash': '1000',
      'reservedCash': '0',
      'paidInCapital': '1000',
      'seedOrder': null,
    });
    expect(account.availableCash, 1000);
    expect(account.seedOrder, isNull);
  });

  testWidgets('종목 등록과 중지·재개가 서버 목록에 반영된다', (tester) async {
    final repository = _Runs();
    await tester.pumpWidget(
      MaterialApp(home: AutomatedPaperRunsScreen(repository: repository)),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text('종목 추가'));
    await tester.pumpAndSettle();
    await tester.enterText(find.byType(TextField), '035420');
    await tester.pump();
    await tester.tap(find.text('추가'));
    await tester.pumpAndSettle();
    expect(find.text('035420'), findsOneWidget);
    expect(repository.lastMarket, 'KRX');

    await tester.tap(find.widgetWithText(TextButton, '중지'));
    await tester.pumpAndSettle();
    expect(repository.enabled, isFalse);
    await tester.tap(find.widgetWithText(TextButton, '재개'));
    await tester.pumpAndSettle();
    expect(repository.enabled, isTrue);
  });

  testWidgets('종목별 매수 원화와 매도 주수를 따로 저장하고 예상 수량을 갱신한다', (tester) async {
    final repository = _Runs()
      ..stockCode = 'AAPL'
      ..lastMarket = 'NASDAQ'
      ..referencePriceKrw = '240000.00';
    await tester.pumpWidget(
      MaterialApp(home: AutomatedPaperRunsScreen(repository: repository)),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text('거래 설정'));
    await tester.pumpAndSettle();

    final modes = find.byType(DropdownButtonFormField<AutomatedPaperOrderMode>);
    await tester.tap(modes.first);
    await tester.pumpAndSettle();
    await tester.tap(find.text('소수점 거래').last);
    await tester.pumpAndSettle();
    final buy = find.byKey(const ValueKey('매수-krw'));
    await tester.enterText(buy, '1.5');
    await tester.pump();
    expect(
      tester
          .widget<FilledButton>(find.widgetWithText(FilledButton, '저장'))
          .onPressed,
      isNull,
    );
    await tester.enterText(buy, '100000');
    await tester.pump();
    expect(find.text('약 0.4166주'), findsOneWidget);
    await tester.enterText(buy, '120000');
    await tester.pump();
    expect(find.text('약 0.5000주'), findsOneWidget);

    await tester.tap(modes.last);
    await tester.pumpAndSettle();
    await tester.tap(find.text('주당 거래').last);
    await tester.pumpAndSettle();
    await tester.enterText(find.byKey(const ValueKey('매도-shares')), '2');
    await tester.pump();
    await tester.tap(find.text('저장'));
    await tester.pumpAndSettle();
    expect(repository.updatedRunId, 'auto-nasdaq-AAPL');
    expect(repository.orderSizing.toJson(), {
      'buy': {'mode': 'KRW', 'value': '120000'},
      'sell': {'mode': 'SHARES', 'value': '2'},
    });
    expect(find.text('NASDAQ · 매수 120000원 · 매도 2주'), findsOneWidget);
    await tester.tap(find.text('거래 설정'));
    await tester.pumpAndSettle();
    expect(find.text('약 0.5000주'), findsOneWidget);
    expect(find.text('2'), findsOneWidget);
  });
}

class _Runs implements AutomatedPaperRunRepository {
  String? lastMarket;
  String? stockCode;
  bool enabled = true;
  String? referencePriceKrw;
  String? updatedRunId;
  AutomatedPaperOrderSizing orderSizing = const AutomatedPaperOrderSizing();

  @override
  Future<void> addAutomatedRun(String market, String stockCode) async {
    lastMarket = market;
    this.stockCode = stockCode;
  }

  @override
  Future<List<AutomatedPaperRegistration>> fetchAutomatedRuns() async => [
    if (stockCode != null)
      AutomatedPaperRegistration.fromJson({
        'runId': 'auto-${lastMarket?.toLowerCase()}-$stockCode',
        'stockCode': stockCode,
        'stockName': stockCode,
        'market': lastMarket,
        'enabled': enabled,
        'expired': false,
        'referencePriceKrw': referencePriceKrw,
        'orderSizing': orderSizing.toJson(),
      }),
  ];

  @override
  Future<void> setAutomatedRunEnabled(String runId, bool enabled) async {
    this.enabled = enabled;
  }

  @override
  Future<void> setAutomatedRunOrderSizing(
    String runId,
    AutomatedPaperOrderSizing sizing,
  ) async {
    updatedRunId = runId;
    orderSizing = sizing;
  }
}
