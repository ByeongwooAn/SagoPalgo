import 'package:flutter/material.dart';

import '../models/paper_trading.dart';
import '../repositories/paper_trading_repository.dart';

class AutomatedPaperReportsScreen extends StatefulWidget {
  const AutomatedPaperReportsScreen({
    super.key,
    required this.repository,
    required this.runId,
    required this.stockName,
  });

  final AutomatedPaperTradingRepository repository;
  final String? runId;
  final String? stockName;

  @override
  State<AutomatedPaperReportsScreen> createState() =>
      _AutomatedPaperReportsScreenState();
}

class _AutomatedPaperReportsScreenState
    extends State<AutomatedPaperReportsScreen> {
  bool _shared = false;
  bool _sharedEnabled = false;
  late Future<AutomatedPaperReportIndex> _index;

  @override
  void initState() {
    super.initState();
    _index = _loadIndex();
  }

  Future<AutomatedPaperReportIndex> _loadIndex() async {
    final index = await widget.repository.fetchAutomatedReportIndex(
      runId: _shared ? null : widget.runId,
      shared: _shared,
    );
    _sharedEnabled = index.sharedEnabled;
    return index;
  }

  void _reload({bool? shared}) {
    setState(() {
      _shared = shared ?? _shared;
      _index = _loadIndex();
    });
  }

  void _open(String reportId) {
    final shared = _shared;
    final String? runId = shared ? null : widget.runId;
    Navigator.of(context).push<void>(
      MaterialPageRoute<void>(
        builder: (_) => _AutomatedPaperReportScreen(
          reportId: reportId,
          fetch: (id) => widget.repository.fetchAutomatedReport(
            id,
            runId: runId,
            shared: shared,
          ),
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(
      title: const Text('모의매매 보고서'),
      actions: [
        IconButton(
          onPressed: _reload,
          icon: const Icon(Icons.refresh_rounded),
          tooltip: '보고서 새로고침',
        ),
      ],
    ),
    body: FutureBuilder<AutomatedPaperReportIndex>(
      future: _index,
      builder: (context, snapshot) {
        final index = snapshot.data;
        return _ReportPageBody(
          children: [
            if (_sharedEnabled)
              Wrap(
                spacing: 8,
                children: [
                  ChoiceChip(
                    label: Text(widget.stockName ?? '기본 종목'),
                    selected: !_shared,
                    onSelected: (selected) {
                      if (selected) _reload(shared: false);
                    },
                  ),
                  ChoiceChip(
                    label: const Text('공유 계좌'),
                    selected: _shared,
                    onSelected: (selected) {
                      if (selected) _reload(shared: true);
                    },
                  ),
                ],
              ),
            if (snapshot.connectionState != ConnectionState.done)
              const Padding(
                padding: EdgeInsets.symmetric(vertical: 24),
                child: Center(child: CircularProgressIndicator()),
              )
            else if (index == null) ...[
              const Text('보고서 목록을 불러오지 못했습니다.'),
              Align(
                alignment: Alignment.centerLeft,
                child: TextButton(
                  onPressed: _reload,
                  child: const Text('다시 시도'),
                ),
              ),
            ] else ...[
              const SizedBox(height: 12),
              Card(
                child: ListTile(
                  leading: const Icon(Icons.summarize_outlined),
                  title: const Text('테스트 최종 보고서'),
                  subtitle: index.finalAvailable
                      ? null
                      : const Text('테스트 종료 후 생성 예정'),
                  enabled: index.finalAvailable,
                  trailing: index.finalAvailable
                      ? const Icon(Icons.chevron_right)
                      : null,
                  onTap: index.finalAvailable ? () => _open('final') : null,
                ),
              ),
              const SizedBox(height: 20),
              Text('일별 보고서', style: Theme.of(context).textTheme.titleMedium),
              if (index.tradingDays.isEmpty)
                const Padding(
                  padding: EdgeInsets.symmetric(vertical: 12),
                  child: Text('저장된 일별 보고서가 없습니다.'),
                ),
              for (final day in index.tradingDays)
                ListTile(
                  contentPadding: EdgeInsets.zero,
                  title: Text(day),
                  leading: const Icon(Icons.calendar_today_outlined),
                  trailing: const Icon(Icons.chevron_right),
                  onTap: () => _open(day),
                ),
            ],
          ],
        );
      },
    ),
  );
}

class _AutomatedPaperReportScreen extends StatefulWidget {
  const _AutomatedPaperReportScreen({
    required this.reportId,
    required this.fetch,
  });

  final String reportId;
  final Future<String> Function(String) fetch;

  @override
  State<_AutomatedPaperReportScreen> createState() =>
      _AutomatedPaperReportScreenState();
}

class _AutomatedPaperReportScreenState
    extends State<_AutomatedPaperReportScreen> {
  late Future<String> _report;

  @override
  void initState() {
    super.initState();
    _report = widget.fetch(widget.reportId);
  }

  void _openDailyReport(String day) => Navigator.of(context).push<void>(
    MaterialPageRoute<void>(
      builder: (_) =>
          _AutomatedPaperReportScreen(reportId: day, fetch: widget.fetch),
    ),
  );

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(
      title: Text(widget.reportId == 'final' ? '테스트 최종 보고서' : widget.reportId),
    ),
    body: FutureBuilder<String>(
      future: _report,
      builder: (context, snapshot) {
        if (snapshot.connectionState != ConnectionState.done) {
          return const Center(child: CircularProgressIndicator());
        }
        final markdown = snapshot.data;
        if (markdown == null) {
          return Center(
            child: Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                const Text('보고서를 불러오지 못했습니다.'),
                TextButton(
                  onPressed: () =>
                      setState(() => _report = widget.fetch(widget.reportId)),
                  child: const Text('다시 시도'),
                ),
              ],
            ),
          );
        }
        return SelectionArea(
          child: _ReportPageBody(
            children: [
              for (final block in markdown.trim().split(
                RegExp(r'\r?\n[ \t]*\r?\n'),
              ))
                if (block.isNotEmpty)
                  Padding(
                    padding: const EdgeInsets.only(bottom: 16),
                    child: _ReportBlock(
                      block: block,
                      openDaily: _openDailyReport,
                    ),
                  ),
            ],
          ),
        );
      },
    ),
  );
}

class _ReportPageBody extends StatelessWidget {
  const _ReportPageBody({required this.children});

  final List<Widget> children;

  @override
  Widget build(BuildContext context) => Align(
    alignment: Alignment.topCenter,
    child: ConstrainedBox(
      constraints: const BoxConstraints(maxWidth: 960),
      child: ListView(
        padding: const EdgeInsets.fromLTRB(16, 16, 16, 24),
        children: children,
      ),
    ),
  );
}

class _ReportBlock extends StatelessWidget {
  const _ReportBlock({required this.block, required this.openDaily});

  final String block;
  final ValueChanged<String> openDaily;

  static final _dailyLink = RegExp(
    r'^\[(\d{4}-\d{2}-\d{2})\]\(daily/\1\.md\)$',
  );

  @override
  Widget build(BuildContext context) {
    final lines = block.split(RegExp(r'\r?\n'));
    if (lines.length > 1 &&
        lines.every(
          (line) =>
              line.length > 1 && line.startsWith('|') && line.endsWith('|'),
        )) {
      final rows = lines
          .map(
            (line) => line
                .substring(1, line.length - 1)
                .split('|')
                .map((value) => value.trim())
                .toList(),
          )
          .toList();
      final headers = rows.first;
      if (headers.isNotEmpty &&
          rows.every((row) => row.length == headers.length)) {
        return SingleChildScrollView(
          scrollDirection: Axis.horizontal,
          child: DataTable(
            columns: [
              for (final header in headers) DataColumn(label: Text(header)),
            ],
            rows: [
              for (final row in rows.skip(2))
                DataRow(
                  cells: [for (final value in row) DataCell(_cell(value))],
                ),
            ],
          ),
        );
      }
    }
    final theme = Theme.of(context).textTheme;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        for (final line in lines)
          Padding(
            padding: const EdgeInsets.only(bottom: 3),
            child: switch (line) {
              _ when line.startsWith('# ') => Text(
                line.substring(2),
                style: theme.headlineSmall,
              ),
              _ when line.startsWith('## ') => Text(
                line.substring(3),
                style: theme.titleLarge,
              ),
              _ when line.startsWith('### ') => Text(
                line.substring(4),
                style: theme.titleMedium,
              ),
              _ when line.startsWith('- ') => _text('• ${line.substring(2)}'),
              _ => _text(line),
            },
          ),
      ],
    );
  }

  Widget _cell(String value) {
    final day = _dailyLink.firstMatch(value)?.group(1);
    return day == null
        ? _text(value)
        : TextButton(onPressed: () => openDaily(day), child: Text(day));
  }

  Widget _text(String value) => Text.rich(
    TextSpan(
      children: value
          .replaceAll(RegExp(r'\x60'), '')
          .split('**')
          .asMap()
          .entries
          .map(
            (part) => TextSpan(
              text: part.value,
              style: part.key.isOdd
                  ? const TextStyle(fontWeight: FontWeight.bold)
                  : null,
            ),
          )
          .toList(),
    ),
  );
}
