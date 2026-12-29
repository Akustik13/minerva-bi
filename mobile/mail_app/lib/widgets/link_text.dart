// Текст листа з посиланнями, на які можна натиснути: довга адреса — коротко («amazon.de/gp/css…»), «[Назва](https://…)»
// з текстової частини розсилок — лише назвою. Напис, схожий на адресу іншого сайту, ніж веде посилання, показує
// справжній сайт у дужках (як ⚠️ у пошті Minerva).
import 'package:flutter/gestures.dart';
import 'package:flutter/material.dart';

/// Шматок тексту: url порожній — звичайний текст.
typedef TextPiece = ({String text, String url});

final _link = RegExp(r'\[([^\]\n]{1,120})\]\((https?://[^)\s]+)\)|<?(https?://[^\s<>"]+)>?', caseSensitive: false);
final _tail = RegExp(r'[.,;:!?)\]]+$');
final _imageMark = RegExp(r'!?\[(?:image|bild|cid)[^\]\n]*\](?!\()', caseSensitive: false);
final _domain = RegExp(r'([a-z0-9-]+\.)+[a-z]{2,}', caseSensitive: false);

String _host(String url) => (Uri.tryParse(url)?.host ?? '').replaceFirst(RegExp(r'^www\.'), '');

/// Адреса для показу: без https:// і www., довша за max — з «…».
String shortUrl(String url, {int max = 38}) {
  final s = url.replaceFirst(RegExp(r'^https?://(www\.)?', caseSensitive: false), '').replaceFirst(RegExp(r'/$'), '');
  return s.length <= max ? s : '${s.substring(0, max - 1)}…';
}

String _label(String label, String url) {
  final host = _host(url).toLowerCase();
  final shown = _domain.firstMatch(label)?.group(0)?.toLowerCase().replaceFirst(RegExp(r'^www\.'), '');
  final foreign = shown != null && host.isNotEmpty && shown != host && !host.endsWith('.$shown') && !shown.endsWith('.$host');
  return foreign ? '$label ($host)' : label;
}

List<TextPiece> textPieces(String text) {
  final src = text.replaceAll(_imageMark, '').replaceAll(RegExp(r'[ \t]+\n'), '\n').replaceAll(RegExp(r'\n{4,}'), '\n\n\n');
  final out = <TextPiece>[];
  var at = 0;
  void plain(String s) {
    if (s.isEmpty) return;
    final before = out.isNotEmpty && out.last.url.isEmpty ? out.removeLast().text : '';
    out.add((text: before + s, url: ''));
  }

  for (final m in _link.allMatches(src)) {
    plain(src.substring(at, m.start));
    if (m.group(2) != null) {
      out.add((text: _label(m.group(1)!.trim(), m.group(2)!), url: m.group(2)!));
      at = m.end;
      continue;
    }
    // «…/seite.» — крапка в кінці речення не частина адреси
    final raw = m.group(3)!;
    final url = raw.replaceFirst(_tail, '');
    out.add((text: shortUrl(url), url: url));
    plain(raw.substring(url.length));
    at = m.end;
  }
  plain(src.substring(at));
  return out;
}

/// Текст — здебільшого адреси: текстова частина сповіщень Amazon, DHL, магазинів. Такий лист показуємо з оформленням.
bool linkHeavy(String text) {
  final t = text.trim();
  if (t.isEmpty || _imageMark.hasMatch(t)) return true;
  final urls = RegExp(r'https?://\S+', caseSensitive: false).allMatches(t);
  final chars = urls.fold<int>(0, (sum, m) => sum + m.end - m.start);
  return urls.length >= 2 && chars / t.length > 0.3;
}

class LinkText extends StatefulWidget {
  const LinkText(this.text, {super.key, required this.onOpen, this.style});

  final String text;
  final void Function(String url) onOpen;
  final TextStyle? style;

  @override
  State<LinkText> createState() => _LinkTextState();
}

class _LinkTextState extends State<LinkText> {
  final List<TapGestureRecognizer> _taps = [];
  List<TextPiece> _pieces = const [];

  @override
  void initState() {
    super.initState();
    _parse();
  }

  @override
  void didUpdateWidget(LinkText old) {
    super.didUpdateWidget(old);
    if (old.text != widget.text) _parse();
  }

  void _parse() {
    _clear();
    _pieces = textPieces(widget.text);
    for (final p in _pieces) {
      if (p.url.isNotEmpty) _taps.add(TapGestureRecognizer()..onTap = () => widget.onOpen(p.url));
    }
  }

  void _clear() {
    for (final t in _taps) {
      t.dispose();
    }
    _taps.clear();
  }

  @override
  void dispose() {
    _clear();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final link = TextStyle(color: Theme.of(context).colorScheme.primary, decoration: TextDecoration.underline);
    var i = 0;
    return SelectableText.rich(
      TextSpan(children: [
        for (final p in _pieces)
          p.url.isEmpty ? TextSpan(text: p.text) : TextSpan(text: p.text, style: link, recognizer: _taps[i++]),
      ]),
      style: widget.style,
    );
  }
}
