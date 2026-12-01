import 'dart:io';

import 'package:flutter/material.dart';

/// Windows 사용자별로 마지막 테마 선택을 저장합니다.
class ThemePreference {
  const ThemePreference(this.file);

  static ThemePreference? forWindows() {
    final localAppData = Platform.environment['LOCALAPPDATA'];
    if (!Platform.isWindows || localAppData == null || localAppData.isEmpty) {
      return null;
    }
    final separator = Platform.pathSeparator;
    return ThemePreference(
      File('$localAppData${separator}SagoPalgo${separator}theme-mode'),
    );
  }

  final File file;

  ThemeMode load() {
    try {
      return switch (file.readAsStringSync().trim()) {
        'dark' => ThemeMode.dark,
        'light' => ThemeMode.light,
        _ => ThemeMode.system,
      };
    } on FileSystemException {
      return ThemeMode.system;
    }
  }

  void save(ThemeMode mode) {
    // 창을 바로 닫아도 저장을 마칠 수 있도록 버튼 처리 중에 한 단어를 기록합니다.
    // 먼저 임시 파일에 써서 기록 도중 실패해도 기존 설정을 유지합니다.
    final pendingFile = File('${file.path}.$pid.tmp');
    try {
      file.parent.createSync(recursive: true);
      pendingFile.writeAsStringSync(mode.name, flush: true);
      pendingFile.renameSync(file.path);
    } on FileSystemException {
      debugPrint('앱 테마 설정을 저장하지 못했습니다.');
    }
  }
}
