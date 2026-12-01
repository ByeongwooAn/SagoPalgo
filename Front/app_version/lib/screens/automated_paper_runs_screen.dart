import 'package:flutter/material.dart';

import '../models/paper_trading.dart';
import '../repositories/paper_trading_repository.dart';
import '../widgets/app_card.dart';
import '../widgets/app_text.dart';
import '../widgets/status_chip.dart';
import 'dashboard_screen.dart' show AppScrollView;

class AutomatedPaperRunsScreen extends StatefulWidget {
  const AutomatedPaperRunsScreen({super.key, required this.repository});

  final AutomatedPaperRunRepository repository;

  @override
  State<AutomatedPaperRunsScreen> createState() =>
      _AutomatedPaperRunsScreenState();
}

class _AutomatedPaperRunsScreenState extends State<AutomatedPaperRunsScreen> {
  late Future<List<AutomatedPaperRegistration>> _runs;
  bool _saving = false;

  @override
  void initState() {
    super.initState();
    _runs = widget.repository.fetchAutomatedRuns();
  }

  void _reload() {
    final next = widget.repository.fetchAutomatedRuns();
    setState(() {
      _runs = next;
      _saving = false;
    });
  }

  Future<void> _change(Future<void> Function() action) async {
    setState(() => _saving = true);
    try {
      await action();
    } catch (error) {
      if (!mounted) return;
      final message = error is PaperTradingRepositoryException
          ? error.message
          : '연결 상태를 확인하고 목록을 새로고침해 주세요.';
      ScaffoldMessenger.of(
        context,
      ).showSnackBar(SnackBar(content: Text('요청 결과를 확인해 주세요. $message')));
    } finally {
      if (mounted) _reload();
    }
  }

  Future<void> _add() async {
    var market = 'KRX';
    var symbol = '';
    final selection = await showDialog<({String market, String symbol})>(
      context: context,
      builder: (context) => StatefulBuilder(
        builder: (context, update) => AlertDialog(
          title: const Text('자동 모의매매 종목 추가'),
          content: SizedBox(
            width: 320,
            child: Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                DropdownButtonFormField<String>(
                  initialValue: market,
                  decoration: const InputDecoration(labelText: '시장'),
                  items: const [
                    DropdownMenuItem(value: 'KRX', child: Text('국내 · KRX')),
                    DropdownMenuItem(
                      value: 'NASDAQ',
                      child: Text('미국 · NASDAQ'),
                    ),
                  ],
                  onChanged: (value) => update(() => market = value ?? market),
                ),
                TextField(
                  autofocus: true,
                  textCapitalization: TextCapitalization.characters,
                  decoration: InputDecoration(
                    labelText: '종목코드',
                    hintText: market == 'KRX' ? '000660' : 'AAPL',
                  ),
                  onChanged: (value) =>
                      update(() => symbol = value.trim().toUpperCase()),
                ),
              ],
            ),
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(context),
              child: const Text('취소'),
            ),
            FilledButton(
              onPressed: symbol.isEmpty
                  ? null
                  : () => Navigator.pop(context, (
                      market: market,
                      symbol: symbol,
                    )),
              child: const Text('추가'),
            ),
          ],
        ),
      ),
    );
    if (selection != null && mounted) {
      await _change(
        () => widget.repository.addAutomatedRun(
          selection.market,
          selection.symbol,
        ),
      );
    }
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(
      title: const Text('자동 모의매매 종목 관리'),
      actions: [
        IconButton(
          onPressed: _saving ? null : _reload,
          icon: const Icon(Icons.refresh_rounded),
          tooltip: '종목 목록 새로고침',
        ),
        TextButton.icon(
          onPressed: _saving ? null : _add,
          icon: const Icon(Icons.add_rounded),
          label: const Text('종목 추가'),
        ),
      ],
    ),
    body: FutureBuilder<List<AutomatedPaperRegistration>>(
      future: _runs,
      builder: (context, snapshot) {
        if (snapshot.connectionState == ConnectionState.waiting &&
            !snapshot.hasData) {
          return const Center(child: CircularProgressIndicator());
        }
        if (snapshot.hasError) {
          return const Center(child: Text('종목 목록을 불러오지 못했습니다. 새로고침해 주세요.'));
        }
        final rows = snapshot.data ?? const <AutomatedPaperRegistration>[];
        return AppScrollView(
          child: AppCard(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const TextBody('중지하면 미체결 모의 주문을 취소하고 보유 수량은 유지합니다.'),
                if (rows.isEmpty) const TextBody('등록된 종목이 없습니다.'),
                for (final row in rows)
                  ListTile(
                    title: Text(
                      row.run.stockName == row.run.stockCode
                          ? row.run.stockCode
                          : '${row.run.stockName} (${row.run.stockCode})',
                    ),
                    subtitle: Text(row.run.market),
                    trailing: Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        StatusChip(
                          label: row.expired
                              ? '시험 종료'
                              : row.enabled
                              ? '활성'
                              : '중지',
                        ),
                        if (!row.expired)
                          TextButton(
                            onPressed: _saving
                                ? null
                                : () => _change(
                                    () => widget.repository
                                        .setAutomatedRunEnabled(
                                          row.run.runId,
                                          !row.enabled,
                                        ),
                                  ),
                            child: Text(row.enabled ? '중지' : '재개'),
                          ),
                      ],
                    ),
                  ),
              ],
            ),
          ),
        );
      },
    ),
  );
}
