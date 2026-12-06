import 'dart:async';

import 'package:flutter/material.dart';

import 'services/app_updater.dart';
import 'services/hub_client.dart';

void main() {
  runApp(const PalmGapApp());
}

class PalmGapApp extends StatelessWidget {
  const PalmGapApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: '棕榈油缺口策略',
      debugShowCheckedModeBanner: false,
      theme: ThemeData.dark().copyWith(
        scaffoldBackgroundColor: const Color(0xFF0E131B),
        cardColor: const Color(0xFF161D29),
        colorScheme: const ColorScheme.dark(
          primary: Color(0xFF3B82F6),
          secondary: Color(0xFF10B981),
          error: Color(0xFFEF4444),
        ),
      ),
      home: const HomeScreen(),
    );
  }
}

class HomeScreen extends StatefulWidget {
  const HomeScreen({super.key});

  @override
  State<HomeScreen> createState() => _HomeScreenState();
}

class _HomeScreenState extends State<HomeScreen> {
  int _tab = 0;
  final _urlCtrl = TextEditingController();
  final _tokenCtrl = TextEditingController();
  final _updateUrlCtrl = TextEditingController();
  final _updateTokCtrl = TextEditingController();

  Map<String, dynamic>? _hub;
  String _statusText = '未连接网关';
  bool _loadingBt = false;
  int _btDays = 30;
  Timer? _pollTimer;

  UpdateInfo? _availableUpdate;
  double? _downloadProgress;
  String _updateMsg = '';

  @override
  void initState() {
    super.initState();
    _initAll();
  }

  @override
  void dispose() {
    _pollTimer?.cancel();
    _urlCtrl.dispose();
    _tokenCtrl.dispose();
    _updateUrlCtrl.dispose();
    _updateTokCtrl.dispose();
    super.dispose();
  }

  Future<void> _initAll() async {
    final cfg = await HubClient.loadConfig();
    _urlCtrl.text = cfg.baseUrl;
    _tokenCtrl.text = cfg.token;

    final ucfg = await AppUpdater.loadConfig();
    _updateUrlCtrl.text = ucfg.checkUrl;
    _updateTokCtrl.text = ucfg.token;

    if (cfg.baseUrl.isNotEmpty) {
      await _refreshHub();
      _startPolling();
    }
    _checkUpdateSilently();
  }

  void _startPolling() {
    _pollTimer?.cancel();
    _pollTimer = Timer.periodic(const Duration(seconds: 4), (_) {
      if (_urlCtrl.text.trim().isNotEmpty) {
        _refreshHub();
      }
    });
  }

  Future<void> _refreshHub() async {
    final url = HubClient.normalizeUrl(_urlCtrl.text);
    if (url.isEmpty) return;
    try {
      final data = await HubClient.getHubState(url, _tokenCtrl.text);
      if (!mounted) return;
      setState(() {
        _hub = data;
        _statusText = '已连接 · ${data['server_time'] ?? ''}';
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _statusText = '连接异常: $e';
      });
    }
  }

  Future<void> _saveAndConnect() async {
    final norm = HubClient.normalizeUrl(_urlCtrl.text);
    _urlCtrl.text = norm;
    await HubClient.saveConfig(norm, _tokenCtrl.text);
    await _refreshHub();
    _startPolling();
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      const SnackBar(content: Text('已保存首创策略网关地址')),
    );
  }

  Future<void> _runBacktest() async {
    final url = HubClient.normalizeUrl(_urlCtrl.text);
    if (url.isEmpty) return;
    setState(() => _loadingBt = true);
    try {
      await HubClient.postJson(url, '/backtest', _tokenCtrl.text, {'days': _btDays});
      await _refreshHub();
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('回测触发失败: $e')),
        );
      }
    } finally {
      if (mounted) setState(() => _loadingBt = false);
    }
  }

  Future<void> _toggleKill(bool currentKill) async {
    final url = HubClient.normalizeUrl(_urlCtrl.text);
    if (url.isEmpty) return;
    try {
      await HubClient.postJson(
        url,
        currentKill ? '/unkill' : '/kill',
        _tokenCtrl.text,
      );
      await _refreshHub();
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('操作失败: $e')),
        );
      }
    }
  }

  Future<void> _changeLots(int lots) async {
    final url = HubClient.normalizeUrl(_urlCtrl.text);
    if (url.isEmpty) return;
    try {
      await HubClient.postJson(url, '/lots', _tokenCtrl.text, {'lots': lots});
      await _refreshHub();
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('调整手数失败: $e')),
        );
      }
    }
  }

  Future<void> _checkUpdateSilently() async {
    try {
      final info = await AppUpdater.checkForUpdate(
        checkUrl: _updateUrlCtrl.text.trim().isEmpty
            ? AppUpdater.defaultCheckUrl
            : _updateUrlCtrl.text.trim(),
        bearerToken: _updateTokCtrl.text,
      );
      if (mounted && info != null) {
        setState(() {
          _availableUpdate = info;
          _updateMsg = '发现新版本 v${info.version}';
        });
      }
    } catch (_) {}
  }

  Future<void> _manualCheckUpdate() async {
    await AppUpdater.saveConfig(_updateUrlCtrl.text, _updateTokCtrl.text);
    setState(() => _updateMsg = '正在检查更新...');
    try {
      final info = await AppUpdater.checkForUpdate(
        checkUrl: _updateUrlCtrl.text.trim().isEmpty
            ? AppUpdater.defaultCheckUrl
            : _updateUrlCtrl.text.trim(),
        bearerToken: _updateTokCtrl.text,
      );
      if (!mounted) return;
      if (info == null) {
        setState(() {
          _availableUpdate = null;
          _updateMsg = '当前已是最新版本 v${AppUpdater.currentVersion}';
        });
      } else {
        setState(() {
          _availableUpdate = info;
          _updateMsg = '发现新版本 v${info.version}：${info.releaseNotes}';
        });
      }
    } catch (e) {
      if (mounted) setState(() => _updateMsg = '检查失败: $e');
    }
  }

  Future<void> _installUpdate(UpdateInfo info) async {
    setState(() {
      _downloadProgress = 0.0;
      _updateMsg = '正在下载 v${info.version}...';
    });
    try {
      await AppUpdater.downloadAndInstall(
        info,
        bearerToken: _updateTokCtrl.text,
        onProgress: (p) {
          if (mounted) setState(() => _downloadProgress = p);
        },
      );
      if (mounted) {
        setState(() {
          _downloadProgress = null;
          _updateMsg = '下载完成，已拉起系统安装';
        });
      }
    } catch (e) {
      if (mounted) {
        setState(() {
          _downloadProgress = null;
          _updateMsg = '更新失败: $e';
        });
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('棕榈油 09:00 缺口 · 首创专版'),
        backgroundColor: const Color(0xFF161D29),
        actions: [
          if (_availableUpdate != null)
            TextButton.icon(
              onPressed: () => _installUpdate(_availableUpdate!),
              icon: const Icon(Icons.system_update, color: Color(0xFF10B981), size: 18),
              label: Text(
                '更新 v${_availableUpdate!.version}',
                style: const TextStyle(color: Color(0xFF10B981)),
              ),
            ),
          IconButton(
            icon: const Icon(Icons.refresh),
            onPressed: _refreshHub,
            tooltip: '刷新状态',
          ),
        ],
      ),
      body: IndexedStack(
        index: _tab,
        children: [
          _buildLiveTab(),
          _buildBacktestTab(),
          _buildSettingsTab(),
        ],
      ),
      bottomNavigationBar: BottomNavigationBar(
        currentIndex: _tab,
        onTap: (i) => setState(() => _tab = i),
        backgroundColor: const Color(0xFF161D29),
        items: const [
          BottomNavigationBarItem(icon: Icon(Icons.bolt), label: '实盘监控'),
          BottomNavigationBarItem(icon: Icon(Icons.analytics), label: '自动回测'),
          BottomNavigationBarItem(icon: Icon(Icons.settings), label: '连接与更新'),
        ],
      ),
    );
  }

  Widget _buildLiveTab() {
    final acct = (_hub?['account'] as Map?) ?? {};
    final strat = (_hub?['strategy'] as Map?) ?? {};
    final live = (strat['live_state'] as Map?) ?? {};
    final kill = strat['kill_active'] == true;
    final lots = (strat['lots'] as num?)?.toInt() ?? 2;
    final logs = (_hub?['recent_logs'] as List?) ?? [];

    return ListView(
      padding: const EdgeInsets.all(14),
      children: [
        Text(_statusText, style: const TextStyle(fontSize: 12, color: Colors.white60)),
        const SizedBox(height: 10),
        Card(
          child: Padding(
            padding: const EdgeInsets.all(14),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  mainAxisAlignment: MainAxisAlignment.spaceBetween,
                  children: [
                    Text(
                      '${acct['broker'] ?? 'B北京首创'} (${acct['account_masked'] ?? '未连接'})',
                      style: const TextStyle(fontSize: 16, fontWeight: FontWeight.bold),
                    ),
                    Chip(
                      label: Text(kill ? '已急停 KILL' : '${live['state'] ?? 'IDLE'}'),
                      backgroundColor: kill ? Colors.red.withOpacity(0.25) : Colors.blue.withOpacity(0.2),
                    ),
                  ],
                ),
                const SizedBox(height: 6),
                Text(
                  '锁定合约: ${strat['symbol'] ?? 'DCE.p2705'} · 参数${strat['params_group'] ?? 'A'} (${strat['gap_range'] ?? '5<=|gap|<65'}, 止损${strat['stop_points'] ?? 11}点)',
                  style: const TextStyle(fontSize: 13, color: Colors.white70),
                ),
                const SizedBox(height: 12),
                Row(
                  children: [
                    const Text('开仓手数: ', style: TextStyle(fontSize: 14)),
                    for (final n in [1, 2, 3, 4, 5, 6])
                      Padding(
                        padding: const EdgeInsets.only(right: 6),
                        child: ChoiceChip(
                          label: Text('$n'),
                          selected: lots == n,
                          onSelected: (_) => _changeLots(n),
                        ),
                      ),
                  ],
                ),
                const SizedBox(height: 12),
                SizedBox(
                  width: double.infinity,
                  child: ElevatedButton.icon(
                    style: ElevatedButton.styleFrom(
                      backgroundColor: kill ? const Color(0xFF10B981) : const Color(0xFFDC2626),
                    ),
                    onPressed: () => _toggleKill(kill),
                    icon: Icon(kill ? Icons.play_arrow : Icons.stop_circle),
                    label: Text(kill ? '解除急停 (恢复交易)' : '一键急停 KILL'),
                  ),
                ),
              ],
            ),
          ),
        ),
        const SizedBox(height: 10),
        Card(
          child: Padding(
            padding: const EdgeInsets.all(14),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Text('最近运行日志', style: TextStyle(fontSize: 15, fontWeight: FontWeight.bold)),
                const SizedBox(height: 8),
                if (logs.isEmpty)
                  const Text('暂无日志（连接云端网关后自动同步）', style: TextStyle(color: Colors.white54))
                else
                  for (final item in logs.take(12))
                    Padding(
                      padding: const EdgeInsets.symmetric(vertical: 3),
                      child: Text(
                        item.toString(),
                        style: const TextStyle(fontSize: 12, fontFamily: 'monospace', color: Colors.white70),
                      ),
                    ),
              ],
            ),
          ),
        ),
      ],
    );
  }

  Widget _buildBacktestTab() {
    final bt = _hub?['backtest'] as Map?;
    final summary = (bt?['summary'] as Map?) ?? {};
    final trades = (bt?['trades'] as List?) ?? [];
    final totalCny = (summary['total_cny'] as num?)?.toDouble() ?? 0.0;

    return ListView(
      padding: const EdgeInsets.all(14),
      children: [
        Row(
          children: [
            DropdownButton<int>(
              value: _btDays,
              items: const [
                DropdownMenuItem(value: 7, child: Text('近 7 天')),
                DropdownMenuItem(value: 30, child: Text('近 30 天')),
                DropdownMenuItem(value: 60, child: Text('近 60 天')),
              ],
              onChanged: (v) {
                if (v != null) setState(() => _btDays = v);
              },
            ),
            const SizedBox(width: 12),
            Expanded(
              child: ElevatedButton.icon(
                onPressed: _loadingBt ? null : _runBacktest,
                icon: const Icon(Icons.play_circle_outline),
                label: Text(_loadingBt ? '回测计算中...' : '立即刷新自动回测'),
              ),
            ),
          ],
        ),
        const SizedBox(height: 10),
        if (bt == null)
          const Card(
            child: Padding(
              padding: EdgeInsets.all(16),
              child: Text('暂无回测数据，请先连接网关或点击上方「立即刷新自动回测」。'),
            ),
          )
        else ...[
          Card(
            child: Padding(
              padding: const EdgeInsets.all(14),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    '${bt['symbol']} · ${bt['lots']}手 · 更新于 ${bt['updated_at']}',
                    style: const TextStyle(fontSize: 13, color: Colors.white70),
                  ),
                  const SizedBox(height: 10),
                  Row(
                    mainAxisAlignment: MainAxisAlignment.spaceBetween,
                    children: [
                      _statBox(
                        '总盈亏',
                        '${totalCny >= 0 ? '+' : ''}${totalCny.toStringAsFixed(0)} 元',
                        totalCny >= 0 ? const Color(0xFF10B981) : const Color(0xFFEF4444),
                      ),
                      _statBox('胜率', '${summary['win_rate'] ?? 0}% (${summary['traded_days'] ?? 0}笔)', Colors.white),
                      _statBox('最大回撤', '${summary['max_drawdown_cny'] ?? 0} 元', Colors.amber),
                      _statBox('盈亏比', '${summary['profit_factor'] ?? 0}', Colors.lightBlueAccent),
                    ],
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 8),
          for (final t in trades)
            Card(
              child: ListTile(
                dense: true,
                title: Text('${t['date']}  ${t['side_cn']}  Gap ${t['gap']}'),
                subtitle: Text('开 ${t['entry_price']} -> 平 ${t['exit_price']} · ${t['exit_reason_cn']}'),
                trailing: Text(
                  '${(t['pnl_cny'] as num) >= 0 ? '+' : ''}${t['pnl_cny']}元',
                  style: TextStyle(
                    fontWeight: FontWeight.bold,
                    color: (t['pnl_cny'] as num) >= 0 ? const Color(0xFF10B981) : const Color(0xFFEF4444),
                  ),
                ),
              ),
            ),
        ],
      ],
    );
  }

  Widget _statBox(String label, String val, Color color) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(label, style: const TextStyle(fontSize: 11, color: Colors.white54)),
        const SizedBox(height: 2),
        Text(val, style: TextStyle(fontSize: 14, fontWeight: FontWeight.bold, color: color)),
      ],
    );
  }

  Widget _buildSettingsTab() {
    return ListView(
      padding: const EdgeInsets.all(14),
      children: [
        Card(
          child: Padding(
            padding: const EdgeInsets.all(14),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Text('首创专版网关地址', style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold)),
                const SizedBox(height: 8),
                TextField(
                  controller: _urlCtrl,
                  decoration: const InputDecoration(
                    labelText: '云网关地址 (默认端口 8776)',
                    hintText: 'http://139.x.x.x:8776',
                    border: OutlineInputBorder(),
                  ),
                ),
                const SizedBox(height: 10),
                TextField(
                  controller: _tokenCtrl,
                  decoration: const InputDecoration(
                    labelText: '访问口令 Token（可选）',
                    border: OutlineInputBorder(),
                  ),
                ),
                const SizedBox(height: 10),
                SizedBox(
                  width: double.infinity,
                  child: ElevatedButton(
                    onPressed: _saveAndConnect,
                    child: const Text('保存并连接'),
                  ),
                ),
              ],
            ),
          ),
        ),
        const SizedBox(height: 12),
        Card(
          child: Padding(
            padding: const EdgeInsets.all(14),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  '应用自动更新 (当前 v${AppUpdater.currentVersion})',
                  style: const TextStyle(fontSize: 16, fontWeight: FontWeight.bold),
                ),
                const SizedBox(height: 8),
                TextField(
                  controller: _updateUrlCtrl,
                  decoration: const InputDecoration(
                    labelText: '更新检查地址',
                    border: OutlineInputBorder(),
                  ),
                ),
                const SizedBox(height: 10),
                TextField(
                  controller: _updateTokCtrl,
                  decoration: const InputDecoration(
                    labelText: 'GitHub Token（私有仓库时填写）',
                    border: OutlineInputBorder(),
                  ),
                ),
                const SizedBox(height: 10),
                if (_updateMsg.isNotEmpty)
                  Padding(
                    padding: const EdgeInsets.only(bottom: 8),
                    child: Text(_updateMsg, style: const TextStyle(color: Colors.white70)),
                  ),
                if (_downloadProgress != null)
                  Padding(
                    padding: const EdgeInsets.only(bottom: 8),
                    child: LinearProgressIndicator(value: _downloadProgress),
                  ),
                Row(
                  children: [
                    Expanded(
                      child: ElevatedButton(
                        onPressed: _manualCheckUpdate,
                        child: const Text('检查新版本'),
                      ),
                    ),
                    if (_availableUpdate != null) ...[
                      const SizedBox(width: 10),
                      Expanded(
                        child: ElevatedButton(
                          style: ElevatedButton.styleFrom(backgroundColor: const Color(0xFF10B981)),
                          onPressed: () => _installUpdate(_availableUpdate!),
                          child: const Text('立即下载安装'),
                        ),
                      ),
                    ],
                  ],
                ),
              ],
            ),
          ),
        ),
      ],
    );
  }
}
