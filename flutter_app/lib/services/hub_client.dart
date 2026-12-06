import 'dart:convert';
import 'dart:io';

import 'package:path_provider/path_provider.dart';

class HubConfig {
  final String baseUrl;
  final String token;

  const HubConfig({required this.baseUrl, required this.token});
}

class HubClient {
  static Future<File> _cfgFile() async {
    final dir = await getApplicationSupportDirectory();
    return File('${dir.path}/hub_config.json');
  }

  static Future<HubConfig> loadConfig() async {
    try {
      final f = await _cfgFile();
      if (await f.exists()) {
        final j = jsonDecode(await f.readAsString()) as Map<String, dynamic>;
        return HubConfig(
          baseUrl: (j['base_url'] as String?) ?? '',
          token: (j['token'] as String?) ?? '',
        );
      }
    } catch (_) {}
    return const HubConfig(baseUrl: '', token: '');
  }

  static Future<void> saveConfig(String baseUrl, String token) async {
    final f = await _cfgFile();
    await f.writeAsString(jsonEncode({
      'base_url': normalizeUrl(baseUrl),
      'token': token.trim(),
    }));
  }

  static String normalizeUrl(String raw) {
    var s = raw.trim();
    if (s.isEmpty) return '';
    if (!s.startsWith('http://') && !s.startsWith('https://')) {
      s = 'http://$s';
    }
    final uri = Uri.parse(s);
    final port = uri.hasPort ? ':${uri.port}' : ':8776';
    return '${uri.scheme}://${uri.host}$port';
  }

  static Uri _buildUri(String baseUrl, String path, String token) {
    final clean = baseUrl.endsWith('/') ? baseUrl.substring(0, baseUrl.length - 1) : baseUrl;
    final tok = token.trim();
    if (tok.isEmpty) {
      return Uri.parse('$clean$path');
    }
    return Uri.parse('$clean$path?token=${Uri.encodeQueryComponent(tok)}');
  }

  static Future<Map<String, dynamic>> getHubState(String baseUrl, String token) async {
    final client = HttpClient()..connectionTimeout = const Duration(seconds: 6);
    try {
      final req = await client.getUrl(_buildUri(baseUrl, '/hubstate', token));
      final resp = await req.close();
      final body = await resp.transform(utf8.decoder).join();
      if (resp.statusCode != 200) {
        throw Exception('HTTP ${resp.statusCode}: $body');
      }
      return jsonDecode(body) as Map<String, dynamic>;
    } finally {
      client.close(force: true);
    }
  }

  static Future<Map<String, dynamic>> postJson(
    String baseUrl,
    String path,
    String token, [
    Map<String, dynamic>? payload,
  ]) async {
    final client = HttpClient()..connectionTimeout = const Duration(seconds: 25);
    try {
      final req = await client.postUrl(_buildUri(baseUrl, path, token));
      req.headers.set('Content-Type', 'application/json; charset=utf-8');
      if (payload != null) {
        req.write(jsonEncode(payload));
      }
      final resp = await req.close();
      final body = await resp.transform(utf8.decoder).join();
      if (resp.statusCode != 200) {
        throw Exception('HTTP ${resp.statusCode}: $body');
      }
      return jsonDecode(body) as Map<String, dynamic>;
    } finally {
      client.close(force: true);
    }
  }
}
