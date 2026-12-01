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

  Future<void> _editOrderSizing(AutomatedPaperRegistration row) async {
    final sizing = await showDialog<AutomatedPaperOrderSizing>(
      context: context,
      builder: (_) => _OrderSizingDialog(row: row),
    );
    if (sizing != null && mounted) {
      await _change(
        () =>
            widget.repository.setAutomatedRunOrderSizing(row.run.runId, sizing),
      );
    }
  }

  String _sizeLabel(AutomatedPaperOrderSize? size) {
    if (size == null) return '기본값';
    return size.mode == AutomatedPaperOrderMode.shares
        ? '${size.value}주'
        : '${size.value}원';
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
                    subtitle: Text(
                      '${row.run.market} · 매수 ${_sizeLabel(row.orderSizing.buy)}'
                      ' · 매도 ${_sizeLabel(row.orderSizing.sell)}',
                    ),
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
                        TextButton(
                          onPressed: _saving
                              ? null
                              : () => _editOrderSizing(row),
                          child: const Text('거래 설정'),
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

typedef _OrderSizeDraft = ({AutomatedPaperOrderMode mode, String input});

class _OrderSizingDialog extends StatefulWidget {
  const _OrderSizingDialog({required this.row});

  final AutomatedPaperRegistration row;

  @override
  State<_OrderSizingDialog> createState() => _OrderSizingDialogState();
}

class _OrderSizingDialogState extends State<_OrderSizingDialog> {
  late _OrderSizeDraft _buy = _draft(widget.row.orderSizing.buy);
  late _OrderSizeDraft _sell = _draft(widget.row.orderSizing.sell);

  static _OrderSizeDraft _draft(AutomatedPaperOrderSize? size) => (
    mode: size?.mode ?? AutomatedPaperOrderMode.strategyDefault,
    input: size?.value.toString() ?? '',
  );

  int? _value(_OrderSizeDraft draft) {
    final input = draft.input.trim();
    if (!RegExp(r'^[0-9]{1,12}$').hasMatch(input)) return null;
    final value = int.parse(input);
    return value > 0 ? value : null;
  }

  bool _valid(_OrderSizeDraft draft) =>
      draft.mode == AutomatedPaperOrderMode.strategyDefault ||
      _value(draft) != null;

  AutomatedPaperOrderSize? _size(_OrderSizeDraft draft) =>
      draft.mode == AutomatedPaperOrderMode.strategyDefault
      ? null
      : AutomatedPaperOrderSize(draft.mode, _value(draft)!);

  String _estimate(int? amount) {
    final price = widget.row.referencePriceKrw;
    if (price == null) return '최근 시세 없음';
    if (amount == null) return '원화 입력 시 표시';
    final parts = price.split('.');
    final priceUnits = BigInt.tryParse(parts.join());
    if (priceUnits == null || priceUnits <= BigInt.zero) return '최근 시세 없음';
    final scale = parts.length == 2 ? parts[1].length : 0;
    final shareUnits =
        BigInt.from(amount) * BigInt.from(10).pow(scale + 4) ~/ priceUnits;
    final unitsPerShare = BigInt.from(10000);
    if (shareUnits == BigInt.zero) return '0.0001주 미만';
    final fraction = (shareUnits % unitsPerShare).toString().padLeft(4, '0');
    return '약 ${shareUnits ~/ unitsPerShare}.$fraction주';
  }

  Widget _editor(
    String side,
    _OrderSizeDraft draft,
    ValueChanged<_OrderSizeDraft> onChanged,
  ) {
    final fractional = draft.mode == AutomatedPaperOrderMode.krw;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        DropdownButtonFormField<AutomatedPaperOrderMode>(
          initialValue: draft.mode,
          decoration: InputDecoration(labelText: '$side 거래 방식'),
          items: const [
            DropdownMenuItem(
              value: AutomatedPaperOrderMode.strategyDefault,
              child: Text('전략 기본값'),
            ),
            DropdownMenuItem(
              value: AutomatedPaperOrderMode.shares,
              child: Text('주당 거래'),
            ),
            DropdownMenuItem(
              value: AutomatedPaperOrderMode.krw,
              child: Text('소수점 거래'),
            ),
          ],
          onChanged: (mode) {
            if (mode != null && mode != draft.mode) {
              onChanged((mode: mode, input: ''));
            }
          },
        ),
        if (draft.mode != AutomatedPaperOrderMode.strategyDefault) ...[
          const SizedBox(height: 8),
          Row(
            children: [
              Expanded(
                child: TextFormField(
                  key: ValueKey('$side-${draft.mode.name}'),
                  initialValue: draft.input,
                  keyboardType: TextInputType.number,
                  decoration: InputDecoration(
                    labelText: fractional ? '1회 $side 금액' : '1회 $side 수량',
                    suffixText: fractional ? '원' : '주',
                    errorText: draft.input.isNotEmpty && !_valid(draft)
                        ? '1 이상 12자리 이하의 정수'
                        : null,
                  ),
                  onChanged: (value) =>
                      onChanged((mode: draft.mode, input: value)),
                ),
              ),
              if (fractional) ...[
                const SizedBox(width: 12),
                Flexible(child: Text(_estimate(_value(draft)))),
              ],
            ],
          ),
        ],
      ],
    );
  }

  @override
  Widget build(BuildContext context) => AlertDialog(
    title: Text('${widget.row.run.stockName} 거래 설정'),
    scrollable: true,
    content: SizedBox(
      width: 420,
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          _editor('매수', _buy, (draft) => setState(() => _buy = draft)),
          const SizedBox(height: 16),
          _editor('매도', _sell, (draft) => setState(() => _sell = draft)),
          if (_buy.mode == AutomatedPaperOrderMode.krw ||
              _sell.mode == AutomatedPaperOrderMode.krw) ...[
            const SizedBox(height: 12),
            const TextBody('예상 수량은 최근 모의매매 시세 기준이며 수수료와 세금은 제외합니다.'),
          ],
        ],
      ),
    ),
    actions: [
      TextButton(
        onPressed: () => Navigator.pop(context),
        child: const Text('취소'),
      ),
      FilledButton(
        onPressed: _valid(_buy) && _valid(_sell)
            ? () => Navigator.pop(
                context,
                AutomatedPaperOrderSizing(buy: _size(_buy), sell: _size(_sell)),
              )
            : null,
        child: const Text('저장'),
      ),
    ],
  );
}
