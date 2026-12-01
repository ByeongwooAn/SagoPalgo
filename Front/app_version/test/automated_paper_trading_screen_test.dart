import 'dart:convert';

import 'package:app_version/config/api_config.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:app_version/repositories/spring_paper_trading_repository.dart';
import 'package:app_version/screens/automated_paper_trading_screen.dart';
import 'package:app_version/screens/paper_trading_screen.dart';

void main() {
  testWidgets('opens the automated ledger from the paper trading tab', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(1150, 1000);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    var dashboardRequests = 0;
    final repository = SpringPaperTradingRepository(
      accessToken: 'test',
      config: ApiConfig(baseUrl: 'https://example.test'),
      client: MockClient((request) async {
        final data = request.url.path.endsWith('/automated')
            ? _dashboard(online: ++dashboardRequests == 1)
            : null;
        return http.Response(
          jsonEncode({
            'success': data != null,
            'data': data,
            if (data == null) 'error': {'message': '수동 모의매매 확인 대기'},
          }),
          data == null ? 409 : 200,
          headers: {'content-type': 'application/json; charset=utf-8'},
        );
      }),
    );
    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: PaperTradingScreen(
            repository: repository,
            recommendation: null,
            active: true,
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text('AI 자동 모의매매'));
    await tester.pumpAndSettle();
    expect(find.text('SK하이닉스 (000660)'), findsOneWidget);
    expect(find.text('매수 기준가 1,053,000원 이하'), findsOneWidget);
    expect(find.text('자동 체결 1건'), findsOneWidget);
    expect(find.textContaining('0.0500주 × 1,050,000원'), findsOneWidget);
    expect(find.textContaining('2026-11-27 · 매수 0건'), findsOneWidget);
    expect(dashboardRequests, 1);

    await tester.pump(const Duration(seconds: 15));
    await tester.pumpAndSettle();
    expect(find.text('업데이트 지연'), findsOneWidget);
    expect(find.text('자동 체결 1건'), findsOneWidget);
    expect(dashboardRequests, 2);
    await tester.pumpWidget(const SizedBox.shrink());
  });

  test('returns an empty snapshot when the trial is unavailable', () async {
    final repository = SpringPaperTradingRepository(
      accessToken: 'test',
      config: ApiConfig(baseUrl: 'https://example.test'),
      client: MockClient((request) async {
        expect(request.method, 'GET');
        expect(request.url.path, '/api/v1/paper-trading/automated');
        return http.Response(
          '{"success":true,"data":{"available":false,"online":false}}',
          200,
        );
      }),
    );
    expect(await repository.fetchAutomatedSnapshot(), isNull);
  });

  testWidgets('opens saved daily and final reports in the correct scope', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(390, 850);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    const run = '2026-11-27-000660';
    const day = '2026-11-30';
    const reportsPath = '/api/v1/paper-trading/automated/reports';
    var sharedFinalPublished = false;
    final repository = SpringPaperTradingRepository(
      accessToken: 'test',
      config: ApiConfig(baseUrl: 'https://example.test'),
      client: MockClient((request) async {
        expect(request.method, 'GET');
        final path = request.url.path;
        final query = request.url.queryParameters;
        final shared = query['shared'] == 'true';
        if (path.startsWith(reportsPath)) {
          expect(query, shared ? {'shared': 'true'} : {'runId': run});
        }
        final data = switch (path) {
          '/api/v1/paper-trading/automated' => _dashboard(online: false),
          reportsPath => {
            'tradingDays': shared && !sharedFinalPublished ? [] : [day],
            'finalAvailable': shared && sharedFinalPublished,
            'sharedEnabled': true,
          },
          '$reportsPath/$day' => {
            'reportId': day,
            'markdown': shared
                ? '# 공유 계좌 일별 요약\n\n- **일일 순손익 300원**'
                : '# SK하이닉스 일별 요약\n\n## 주문과 체결\n\n'
                      '- 근거 최초 모의매수\n- 결과 0.0833주\n- **일일 순손익 -135원**',
          },
          '$reportsPath/final' when shared && sharedFinalPublished => {
            'reportId': 'final',
            'markdown':
                '# 공유 계좌 최종 보고서\n\n'
                '- **최종 순손익 300원**\n\n'
                '| 거래일 | 일일 순손익 | 마감 순자산 |\n'
                '| --- | ---: | ---: |\n'
                '| [$day](daily/$day.md) | 300원 | 2,000,300원 |',
          },
          _ => throw StateError('Unexpected report request $path'),
        };
        return http.Response(
          jsonEncode({'success': true, 'data': data}),
          200,
          headers: {'content-type': 'application/json; charset=utf-8'},
        );
      }),
    );
    await tester.pumpWidget(
      MaterialApp(home: AutomatedPaperTradingScreen(repository: repository)),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text('보고서'));
    await tester.pumpAndSettle();
    expect(find.text('테스트 종료 후 생성 예정'), findsOneWidget);
    expect(
      tester
          .widget<ListTile>(find.widgetWithText(ListTile, '테스트 최종 보고서'))
          .onTap,
      isNull,
    );
    await tester.tap(find.text(day));
    await tester.pumpAndSettle();
    expect(find.text('SK하이닉스 일별 요약'), findsOneWidget);
    expect(find.text('주문과 체결'), findsOneWidget);
    expect(find.textContaining('근거 최초 모의매수'), findsOneWidget);
    expect(find.textContaining('결과 0.0833주'), findsOneWidget);
    expect(find.textContaining('일일 순손익 -135원'), findsOneWidget);
    await tester.pageBack();
    await tester.pumpAndSettle();

    await tester.tap(find.text('공유 계좌'));
    await tester.pumpAndSettle();
    expect(find.text('저장된 일별 보고서가 없습니다.'), findsOneWidget);
    sharedFinalPublished = true;
    await tester.tap(find.byTooltip('보고서 새로고침'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('테스트 최종 보고서'));
    await tester.pumpAndSettle();
    expect(find.text('공유 계좌 최종 보고서'), findsOneWidget);
    expect(find.textContaining('최종 순손익 300원'), findsOneWidget);
    await tester.tap(find.widgetWithText(TextButton, day));
    await tester.pumpAndSettle();
    expect(find.text('공유 계좌 일별 요약'), findsOneWidget);
    await tester.pumpWidget(const SizedBox.shrink());
  });

  testWidgets('shows shared cash and a manual fill without a price threshold', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(1150, 1000);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    final repository = SpringPaperTradingRepository(
      accessToken: 'test',
      config: ApiConfig(baseUrl: 'https://example.test'),
      client: MockClient((_) async {
        final data = _dashboard(online: true);
        final snapshot = data['snapshot']! as Map<String, Object>;
        snapshot['sharedAccount'] = {
          'availableCash': '400113.82',
          'reservedCash': '200000',
          'paidInCapital': '2000000',
          'seedOrder': {
            'id': 1,
            'status': 'FILLED',
            'budget': '100000',
            'requestedAt': '2026-11-30T15:05:08+09:00',
            'spent': '99926.7',
            'filled': '0.0833',
          },
        };
        snapshot['fills'] = [
          {
            'id': 1,
            'at': '2026-11-30T15:05:10+09:00',
            'side': 'BUY',
            'rule': '요청에 따른 최초 모의매수',
            'threshold': null,
            'price': '1199000',
            'quantity': '0.0833',
            'fee': '50',
            'tax': '0',
            'realized': '0',
          },
        ];
        return http.Response(
          jsonEncode({'success': true, 'data': data}),
          200,
          headers: {'content-type': 'application/json; charset=utf-8'},
        );
      }),
    );
    await tester.pumpWidget(
      MaterialApp(home: AutomatedPaperTradingScreen(repository: repository)),
    );
    await tester.pumpAndSettle();
    expect(find.text('주문 가능 400,114원 · 예약 200,000원'), findsOneWidget);
    expect(find.textContaining('총 납입 자본금 2,000,000원'), findsOneWidget);
    expect(find.text('주문 1 · 체결 완료 · 예산 100,000원'), findsOneWidget);
    expect(find.text('요청에 따른 최초 모의매수'), findsOneWidget);
    await tester.pumpWidget(const SizedBox.shrink());
  });

  testWidgets(
    'selects a Nasdaq trial and shows its fixed currency conversion',
    (tester) async {
      const apple = '2026-11-30-aapl';
      final requests = <String?>[];
      final repository = SpringPaperTradingRepository(
        accessToken: 'test',
        config: ApiConfig(baseUrl: 'https://example.test'),
        client: MockClient((request) async {
          final selected = request.url.queryParameters['runId'];
          requests.add(selected);
          final data = _dashboard(online: true);
          final snapshot = data['snapshot']! as Map<String, Object>;
          snapshot['runId'] = selected ?? '2026-11-27-000660';
          data['runs'] = [
            {
              'runId': '2026-11-27-000660',
              'stockCode': '000660',
              'stockName': 'SK하이닉스',
              'market': 'KRX',
            },
            {
              'runId': apple,
              'stockCode': 'AAPL',
              'stockName': '애플',
              'market': 'NASDAQ',
            },
          ];
          if (selected == apple) {
            snapshot.addAll({
              'stockCode': 'AAPL',
              'stockName': '애플',
              'market': 'NASDAQ',
              'krwPerUsd': '1500',
            });
          }
          return http.Response(
            jsonEncode({'success': true, 'data': data}),
            200,
            headers: {'content-type': 'application/json; charset=utf-8'},
          );
        }),
      );
      await tester.pumpWidget(
        MaterialApp(home: AutomatedPaperTradingScreen(repository: repository)),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.byType(DropdownButton<String>));
      await tester.pumpAndSettle();
      await tester.tap(find.text('애플 (AAPL) · NASDAQ').last);
      await tester.pumpAndSettle();
      expect(requests, [null, apple]);
      expect(find.text('애플 (AAPL)'), findsOneWidget);
      expect(find.text('원화 환산 모의 잔고 · 1 USD = 1,500원 고정'), findsOneWidget);
      await tester.pumpWidget(const SizedBox.shrink());
    },
  );
}

Map<String, Object> _dashboard({required bool online}) => {
  'available': true,
  'online': online,
  'snapshot': {
    'runId': '2026-11-27-000660',
    'stockCode': '000660',
    'stockName': 'SK하이닉스',
    'status': '정규장 관측',
    'publishedAt': '2026-11-30T09:15:10+09:00',
    'lastMarketAt': '2026-11-30T09:15:09+09:00',
    'endDate': '2026-12-04',
    'entry': {
      'rule': '직전 5거래일 종가 평균의 98%와 전일 종가 중 낮은 가격 이하',
      'appliesOn': '2026-11-30',
      'eligible': true,
      'threshold': '1053000',
      'averageClose': '1087800',
      'previousClose': '1053000',
    },
    'portfolio': {
      'initialCash': '1000000',
      'cash': '947473',
      'quantity': '0.0500',
      'realizedProfit': '0',
      'unrealizedProfit': '-160',
      'netAsset': '999840',
      'markPrice': '1050000',
      'markSource': '장중 관측가',
    },
    'fillCount': 1,
    'fills': [
      {
        'id': 1,
        'at': '2026-11-30T09:15:09+09:00',
        'side': 'BUY',
        'rule': '최초 매수',
        'threshold': '1053000',
        'price': '1050000',
        'quantity': '0.0500',
        'fee': '27',
        'tax': '0',
        'realized': '0',
      },
    ],
    'closedDays': [
      {'date': '2026-11-27', 'profit': '0', 'buyCount': 0, 'sellCount': 0},
    ],
  },
};
