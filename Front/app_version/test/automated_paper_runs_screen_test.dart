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
}

class _Runs implements AutomatedPaperRunRepository {
  String? lastMarket;
  String? stockCode;
  bool enabled = true;

  @override
  Future<void> addAutomatedRun(String market, String stockCode) async {
    lastMarket = market;
    this.stockCode = stockCode;
  }

  @override
  Future<List<AutomatedPaperRegistration>> fetchAutomatedRuns() async => [
    if (stockCode != null)
      AutomatedPaperRegistration.fromJson({
        'runId': 'auto-krx-$stockCode',
        'stockCode': stockCode,
        'stockName': stockCode,
        'market': lastMarket,
        'enabled': enabled,
        'expired': false,
      }),
  ];

  @override
  Future<void> setAutomatedRunEnabled(String runId, bool enabled) async {
    this.enabled = enabled;
  }
}
