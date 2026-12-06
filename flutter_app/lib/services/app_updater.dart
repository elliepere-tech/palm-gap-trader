import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:open_filex/open_filex.dart';
import 'package:path_provider/path_provider.dart';

class UpdateInfo {
  final String version;
  final int buildNumber;
  final String apkUrl;
  final bool isGitHubApiAsset;
  final String releaseNotes;

  const UpdateInfo({
    required this.version,
    required this.buildNumber,
    required this.apkUrl,
    this.isGitHubApiAsset = false,
    required this.releaseNotes,
  });
}

class SavedUpdateConfig {
  final String checkUrl;
  final String token;

  const SavedUpdateConfig({required this.checkUrl, required this.token});
}

class AppUpdater {
  static const String currentVersion = '0.1.1';
  static const int currentBuild = 2;

  static const String defaultCheckUrl =
      'https://api.github.com/repos/elliepere-tech/palm-gap-trader/releases/latest';

  static Future<File> _configFile() async {
    final dir = await getApplicationSupportDirectory();
    return File('${dir.path}/update_config.json');
  }

  static Future<SavedUpdateConfig> loadConfig() async {
    try {
      final f = await _configFile();
      if (await f.exists()) {
        final j = jsonDecode(await f.readAsString()) as Map<String, dynamic>;
        return SavedUpdateConfig(
          checkUrl: (j['check_url'] as String?) ?? defaultCheckUrl,
          token: (j['token'] as String?) ?? '',
        );
      }
    } catch (_) {}
    return const SavedUpdateConfig(checkUrl: defaultCheckUrl, token: '');
  }

  static Future<void> saveConfig(String checkUrl, String token) async {
    try {
      final f = await _configFile();
      await f.writeAsString(jsonEncode({
        'check_url': checkUrl.trim(),
        'token': token.trim(),
      }));
    } catch (_) {}
  }

  static Future<UpdateInfo?> checkForUpdate({
    String checkUrl = defaultCheckUrl,
    String? bearerToken,
  }) async {
    final client = HttpClient()..connectionTimeout = const Duration(seconds: 12);
    final hasToken = bearerToken != null && bearerToken.trim().isNotEmpty;
    try {
      final req = await client.getUrl(Uri.parse(checkUrl));
      req.headers.set('User-Agent', 'PalmGapTrader/$currentVersion');
      req.headers.set('Accept', 'application/vnd.github+json');
      if (hasToken) {
        req.headers.set('Authorization', 'Bearer ${bearerToken.trim()}');
      }
      final resp = await req.close();
      final body = await resp.transform(utf8.decoder).join();
      if (resp.statusCode == 404) {
        throw Exception('未找到 Release（私有仓库请在设置中填写 GitHub Token）');
      }
      if (resp.statusCode != 200) {
        throw Exception('HTTP ${resp.statusCode}');
      }
      final data = jsonDecode(body) as Map<String, dynamic>;

      if (data.containsKey('apk_url')) {
        final remoteBuild = (data['build'] as num?)?.toInt() ?? 0;
        final remoteVer = (data['version'] as String?) ?? '0.0.0';
        if (remoteBuild > currentBuild || _isNewerVersion(remoteVer, currentVersion)) {
          return UpdateInfo(
            version: remoteVer,
            buildNumber: remoteBuild,
            apkUrl: data['apk_url'] as String,
            isGitHubApiAsset: false,
            releaseNotes: (data['notes'] as String?) ?? '修复与功能优化',
          );
        }
        return null;
      }

      final tag = ((data['tag_name'] as String?) ?? '').replaceFirst(RegExp(r'^v'), '');
      final notes = (data['body'] as String?) ?? '新版本可用';
      final assets = (data['assets'] as List?) ?? const [];
      String? apkUrl;
      bool useApiAsset = false;
      for (final a in assets) {
        final name = (a['name'] as String?) ?? '';
        if (name.endsWith('.apk')) {
          if (hasToken && a['url'] != null) {
            apkUrl = a['url'] as String?;
            useApiAsset = true;
          } else {
            apkUrl = a['browser_download_url'] as String?;
          }
          break;
        }
      }
      if (apkUrl == null || tag.isEmpty) return null;
      if (_isNewerVersion(tag, currentVersion)) {
        return UpdateInfo(
          version: tag,
          buildNumber: currentBuild + 1,
          apkUrl: apkUrl,
          isGitHubApiAsset: useApiAsset,
          releaseNotes: notes,
        );
      }
      return null;
    } finally {
      client.close(force: true);
    }
  }

  static Future<String> downloadAndInstall(
    UpdateInfo info, {
    String? bearerToken,
    void Function(double progress)? onProgress,
  }) async {
    final dir = await getTemporaryDirectory();
    final file = File('${dir.path}/palm_gap_trader_${info.version}.apk');
    if (await file.exists()) {
      await file.delete();
    }

    final client = HttpClient()..connectionTimeout = const Duration(seconds: 20);
    try {
      final req = await client.getUrl(Uri.parse(info.apkUrl));
      req.headers.set('User-Agent', 'PalmGapTrader/$currentVersion');
      if (info.isGitHubApiAsset) {
        req.headers.set('Accept', 'application/octet-stream');
      }
      if (bearerToken != null && bearerToken.trim().isNotEmpty) {
        req.headers.set('Authorization', 'Bearer ${bearerToken.trim()}');
      }
      final resp = await req.close();
      if (resp.statusCode != 200) {
        throw Exception('下载失败 HTTP ${resp.statusCode}');
      }
      final total = resp.contentLength;
      int received = 0;
      final sink = file.openWrite();
      await for (final chunk in resp) {
        sink.add(chunk);
        received += chunk.length;
        if (total > 0 && onProgress != null) {
          onProgress((received / total).clamp(0.0, 1.0));
        }
      }
      await sink.flush();
      await sink.close();
    } finally {
      client.close(force: true);
    }

    final result = await OpenFilex.open(file.path);
    if (result.type != ResultType.done) {
      throw Exception('打开安装包失败: ${result.message}');
    }
    return file.path;
  }

  static bool _isNewerVersion(String remote, String local) {
    final r = remote.split('.').map((e) => int.tryParse(e) ?? 0).toList();
    final l = local.split('.').map((e) => int.tryParse(e) ?? 0).toList();
    final len = r.length > l.length ? r.length : l.length;
    for (int i = 0; i < len; i++) {
      final rv = i < r.length ? r[i] : 0;
      final lv = i < l.length ? l[i] : 0;
      if (rv > lv) return true;
      if (rv < lv) return false;
    }
    return false;
  }
}
