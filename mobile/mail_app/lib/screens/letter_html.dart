// Лист з оформленням просто в екрані листа (DHL, Amazon, магазини, розсилки): WebView на всю висоту листа, гортає його
// сам екран. Ширший за телефон лист (таблиці по 600–700 px) зменшується цілком, як у Gmail. Повний розмір зі
// збільшенням пальцями — «На весь екран» (html_screen.dart).
//
// JavaScript тут увімкнено лише для _fit — виміряти висоту й підігнати ширину; скрипти самого листа не діють:
// сервер віддає його з Content-Security-Policy script-src 'none', а сесії Minerva у WebView немає.
import 'dart:async';

import 'package:flutter/material.dart';
import 'package:webview_flutter/webview_flutter.dart';
import 'package:webview_flutter_android/webview_flutter_android.dart';

import '../api.dart';
import 'html_screen.dart';

const _maxHeight = 12000.0; // дуже довгий лист — початок, решта «На весь екран»
const _maxMeasures = 16; // min-height:100vh у листі ріс би з кожним вимірюванням

const _fit = '''
(function () {
  var d = document.documentElement, b = document.body;
  if (!b) return 0;
  b.style.removeProperty('transform'); b.style.removeProperty('width');
  var w = d.clientWidth, s = Math.max(d.scrollWidth, b.scrollWidth), k = 1;
  if (w && s > w + 6) {
    k = Math.max(w / s, 0.4);
    b.style.setProperty('transform-origin', '0 0', 'important');
    b.style.setProperty('width', (w / k) + 'px', 'important');
    b.style.setProperty('box-sizing', 'border-box', 'important');
    b.style.setProperty('margin', '0', 'important');
    b.style.setProperty('transform', 'scale(' + k + ')', 'important');
  }
  var h = b.getBoundingClientRect().bottom;
  for (var i = 0; i < b.children.length; i++) h = Math.max(h, b.children[i].getBoundingClientRect().bottom);
  return Math.ceil(h + window.pageYOffset + 8);
})();
''';

class LetterHtml extends StatefulWidget {
  const LetterHtml({super.key, required this.api, required this.messageId, required this.onFailed});

  final Api api;
  final int messageId;
  final void Function(String error) onFailed; // немає зв'язку / сервер не віддав — показати текст

  @override
  State<LetterHtml> createState() => _LetterHtmlState();
}

class _LetterHtmlState extends State<LetterHtml> with AutomaticKeepAliveClientMixin {
  late final WebViewController controller;
  final List<Timer> _timers = [];
  double height = 0;
  bool loading = true;
  bool failed = false;
  int _measures = 0;
  DateTime _last = DateTime.fromMillisecondsSinceEpoch(0);

  @override
  bool get wantKeepAlive => true; // прогортали далі й назад — лист не вантажиться знову

  @override
  void initState() {
    super.initState();
    final url = widget.api.uri('messages/${widget.messageId}/html/', {'view': 'inline'});
    controller = WebViewController()
      ..setJavaScriptMode(JavaScriptMode.unrestricted)
      ..setBackgroundColor(Colors.white)
      ..enableZoom(false)
      ..setNavigationDelegate(letterNavigation(
        page: url,
        onProgress: (p) {
          // картинки ще вантажаться, а текст уже видно — не чекати кінця
          if (p >= 40 && DateTime.now().difference(_last).inMilliseconds > 500) _measure();
        },
        onFinished: () {
          _measure();
          for (final ms in const [400, 1500, 4000]) {
            _timers.add(Timer(Duration(milliseconds: ms), _measure));
          }
        },
        onError: _fail,
      ))
      ..loadRequest(url, headers: widget.api.headers);
  }

  void _fail(String error) {
    if (failed || !mounted) return;
    failed = true;
    widget.onFailed(error);
  }

  Future<void> _measure() async {
    if (!mounted || failed || _measures >= _maxMeasures) return;
    _measures++;
    _last = DateTime.now();
    try {
      final raw = await controller.runJavaScriptReturningResult(_fit);
      final h = raw is num ? raw.toDouble() : double.tryParse('$raw'.replaceAll('"', '')) ?? 0;
      if (!mounted || h < 20) return;
      setState(() {
        height = h;
        loading = false;
      });
    } catch (_) {}
  }

  @override
  void dispose() {
    for (final t in _timers) {
      t.cancel();
    }
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    super.build(context);
    return Column(children: [
      if (loading) const LinearProgressIndicator(minHeight: 2),
      Container(
        color: Colors.white,
        height: height == 0 ? 240 : height.clamp(40, _maxHeight),
        // «гібридний» показ: лист заввишки в кілька екранів не малюється однією текстурою (на частині телефонів
        // вона обмежена 8192 px — низ листа був би порожній)
        child: WebViewWidget.fromPlatformCreationParams(
          params: AndroidWebViewWidgetCreationParams(controller: controller.platform, displayWithHybridComposition: true),
        ),
      ),
    ]);
  }
}
