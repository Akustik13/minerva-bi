// Лист з оформленням на весь екран — як віконце листа в скриньці: WebView завантажує його з Minerva з ключем
// телефону у звичайному розмірі: гортати вбік, збільшувати пальцями. Скрипти листа не діють (CSP сервера й
// вимкнений JavaScript), посилання відкриваються в браузері.
import 'package:flutter/material.dart';
import 'package:url_launcher/url_launcher.dart';
import 'package:webview_flutter/webview_flutter.dart';

import '../l10n.dart';
import '../state.dart';
import '../widgets/common.dart';

/// Правила WebView листа (тут і в letter_html.dart): відкривається лише сама сторінка листа, будь-яке посилання —
/// у браузері телефона; помилка — лише коли не відкрився сам лист (картинка чи /favicon.ico — ні).
NavigationDelegate letterNavigation({
  required Uri page,
  required VoidCallback onFinished,
  required void Function(String error) onError,
  void Function(int progress)? onProgress,
}) =>
    NavigationDelegate(
      onNavigationRequest: (req) {
        if (req.url == page.toString()) return NavigationDecision.navigate;
        final u = Uri.tryParse(req.url);
        if (u != null && const ['http', 'https', 'mailto', 'tel'].contains(u.scheme)) {
          launchUrl(u, mode: LaunchMode.externalApplication);
        }
        return NavigationDecision.prevent;
      },
      onProgress: onProgress,
      onPageFinished: (_) => onFinished(),
      onHttpError: (e) {
        if (e.request?.uri.toString() == page.toString()) onError('HTTP ${e.response?.statusCode ?? ''}');
      },
      onWebResourceError: (e) {
        if (e.isForMainFrame != false) onError(e.description);
      },
    );

class HtmlScreen extends StatefulWidget {
  const HtmlScreen({super.key, required this.messageId, this.title = ''});

  final int messageId;
  final String title;

  @override
  State<HtmlScreen> createState() => _HtmlScreenState();
}

class _HtmlScreenState extends State<HtmlScreen> {
  late final WebViewController controller;
  bool loading = true;
  String error = '';

  @override
  void initState() {
    super.initState();
    final api = AppScope.read(context).api;
    final url = api?.uri('messages/${widget.messageId}/html/');
    controller = WebViewController()
      ..setJavaScriptMode(JavaScriptMode.disabled)
      ..setBackgroundColor(Colors.white)
      ..enableZoom(true);
    if (api == null || url == null) return;
    controller
      ..setNavigationDelegate(letterNavigation(
        page: url,
        onFinished: () {
          if (mounted) setState(() => loading = false);
        },
        onError: (e) {
          if (mounted) setState(() => error = e);
        },
      ))
      ..loadRequest(url, headers: api.headers);
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
          title: Text(widget.title.isEmpty ? context.t('original') : widget.title, maxLines: 1, overflow: TextOverflow.ellipsis)),
      body: error.isNotEmpty
          ? EmptyState(icon: Icons.cloud_off, text: '${context.t('err_offline')} ($error)')
          : Stack(children: [
              Positioned.fill(child: WebViewWidget(controller: controller)),
              if (loading) const LinearProgressIndicator(),
            ]),
    );
  }
}
