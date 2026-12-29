import 'dart:async';
import 'dart:io';
import 'dart:ui' as ui;

import 'package:flutter/foundation.dart';
import 'package:flutter/widgets.dart';
import 'package:fvp/mdk.dart' as mdk;
// ignore: implementation_imports
import 'package:fvp/src/extensions.dart' show PlatformEx;

import 'mesh_player.dart';

/// Moteur fvp (libmdk), par son API bas niveau : pistes, sous-titres externes et décodeurs, que l'API
/// video_player n'expose pas. Sous-titres rendus par libass dans l'image.
class FvpMeshPlayer implements MeshPlayer {
  FvpMeshPlayer() {
    // Sur émulateur Android, fvp garde le logiciel : le décodeur « goldfish » bloque les sauts.
    final decoders = _hardwareFirst[Platform.operatingSystem];
    if (decoders != null && !PlatformEx.isAndroidEmulator()) _player.videoDecoders = decoders;
    _events = _player.onEvent.listen((e) {
      if (e.category.startsWith('decoder.')) {
        _decoders[e.category] = '${e.detail} (code ${e.error})';
      }
    });
    _states = _player.onStateChanged.listen((_) => _poll());
    _timer = Timer.periodic(const Duration(milliseconds: 200), (_) => _poll());
  }

  /// Décodeurs matériels d'abord, logiciel ensuite : la liste que l'intégration video_player de fvp applique
  /// d'elle-même, et que l'API bas niveau n'applique pas (sans elle : tout en logiciel FFmpeg).
  static const _hardwareFirst = {
    'macos': ['VT', 'hap', 'FFmpeg', 'dav1d'],
    'ios': ['VT', 'FFmpeg', 'dav1d'],
    'android': ['AMediaCodec', 'FFmpeg', 'dav1d'],
    'windows': ['MFT:d3d=11', 'D3D11', 'DXVA', 'CUDA', 'hap', 'FFmpeg', 'dav1d'],
    'linux': ['VAAPI', 'CUDA', 'VDPAU', 'hap', 'FFmpeg', 'dav1d'],
  };

  final mdk.Player _player = mdk.Player();
  final _status = ValueNotifier(const MeshPlayerStatus());
  final _decoders = <String, String>{};
  final _externalSubs = <MeshTrack>[];
  late final StreamSubscription<mdk.MediaEvent> _events;
  late final StreamSubscription<Object?> _states;
  late final Timer _timer;
  Completer<void> _firstFrame = Completer<void>();
  int _openedAt = 0;
  bool _externalLoaded = false;

  void _poll() {
    if (_player.media.isEmpty) return;
    final info = _player.mediaInfo;
    final st = _player.mediaStatus;
    final pos = _player.position;
    final v = info.video?.isNotEmpty == true ? info.video!.first.codec : null;
    _status.value = _status.value.copyWith(
      position: Duration(milliseconds: pos),
      duration: Duration(milliseconds: info.duration),
      playing: _player.state == mdk.PlaybackState.playing,
      buffering: st.test(mdk.MediaStatus.buffering) && !st.test(mdk.MediaStatus.buffered),
      completed: st.test(mdk.MediaStatus.end),
      videoSize: v != null && v.width > 0 ? Size(v.width.toDouble(), v.height.toDouble()) : null,
      error: st.test(mdk.MediaStatus.invalid) ? 'média illisible' : null,
    );
    // Première image : la position avance au-delà du point d'ouverture et la texture existe.
    if (!_firstFrame.isCompleted && (_player.textureId.value ?? -1) >= 0 && pos > _openedAt) {
      _firstFrame.complete();
    }
  }

  @override
  String get engineName => 'fvp / libmdk';

  @override
  ValueListenable<MeshPlayerStatus> get status => _status;

  @override
  Future<void> open(Uri uri, {Duration start = Duration.zero}) async {
    _firstFrame = Completer<void>();
    _externalSubs.clear();
    _externalLoaded = false;
    _decoders.clear();
    _openedAt = start.inMilliseconds;
    _player.media = uri.toString();
    final r = await _player.prepare(position: start.inMilliseconds);
    if (r < 0) {
      _status.value = _status.value.copyWith(error: 'ouverture impossible (code $r)');
      return;
    }
    await _player.updateTexture();
    _player.state = mdk.PlaybackState.playing;
  }

  @override
  Future<void> play() async => _player.state = mdk.PlaybackState.playing;

  @override
  Future<void> pause() async => _player.state = mdk.PlaybackState.paused;

  @override
  Future<void> seek(Duration position) async {
    // Borné : un décodeur bloqué ne doit jamais figer l'appelant.
    await _player.seek(position: position.inMilliseconds).timeout(const Duration(seconds: 10), onTimeout: () => -1);
  }

  static String? _meta(Map<String, String> m, String k) => m[k] ?? m[k.toUpperCase()];

  @override
  List<MeshTrack> get audioTracks => [
        for (final (i, a) in (_player.mediaInfo.audio ?? const <mdk.AudioStreamInfo>[]).indexed)
          MeshTrack(id: '$i', language: _meta(a.metadata, 'language'), title: _meta(a.metadata, 'title'), codec: a.codec.codec),
      ];

  @override
  List<MeshTrack> get subtitleTracks => [
        for (final (i, s) in (_player.mediaInfo.subtitle ?? const <mdk.SubtitleStreamInfo>[]).indexed)
          MeshTrack(id: '$i', language: _meta(s.metadata, 'language'), title: _meta(s.metadata, 'title'), codec: s.codec.codec),
        ..._externalSubs,
      ];

  @override
  String? get activeAudioId => _player.activeAudioTracks.isEmpty ? null : '${_player.activeAudioTracks.first}';

  @override
  String? get activeSubtitleId => _player.activeSubtitleTracks.isEmpty ? null : '${_player.activeSubtitleTracks.first}';

  @override
  Future<void> selectAudio(MeshTrack track) async => _player.activeAudioTracks = [int.parse(track.id)];

  @override
  Future<void> selectSubtitle(MeshTrack? track) async {
    if (track == null) {
      _player.activeSubtitleTracks = [];
    } else if (track.external) {
      _player.setMedia(track.id.substring('ext:'.length), mdk.MediaType.subtitle);
      _externalLoaded = true;
      _player.activeSubtitleTracks = [0];
    } else {
      // Ne vider le média de sous-titres que s'il y en a un : setMedia('', subtitle) sans fichier externe chargé
      // bloque ensuite la libération du lecteur (constaté avec fvp 0.41 / macOS).
      if (_externalLoaded) {
        _player.setMedia('', mdk.MediaType.subtitle);
        _externalLoaded = false;
      }
      _player.activeSubtitleTracks = [int.parse(track.id)];
    }
  }

  @override
  Future<void> addExternalSubtitle(Uri uri, {String? language, String? title}) async {
    final t = MeshTrack(id: 'ext:$uri', language: language, title: title, codec: uri.path.split('.').last, external: true);
    _externalSubs.add(t);
    await selectSubtitle(t);
  }

  @override
  Future<void> get firstFrame => _firstFrame.future;

  @override
  Future<Map<String, String>> diagnostics() async {
    final v = mdk.version();
    final info = _player.mediaInfo;
    return {
      'moteur': engineName,
      'libmdk': '${v ~/ 10000}.${(v ~/ 100) % 100}.${v % 100}',
      'video-codec': info.video?.isNotEmpty == true ? info.video!.first.codec.codec : '?',
      'audio-codec': info.audio?.isNotEmpty == true ? info.audio!.first.codec.codec : '?',
      'decodeurs-par-defaut': _player.videoDecoders.join(','),
      for (final e in _decoders.entries) e.key: e.value,
    };
  }

  @override
  Future<Uint8List?> snapshot() async {
    final size = _status.value.videoSize;
    final rgba = await _player.snapshot();
    if (rgba == null || size == null) return null;
    final done = Completer<ui.Image>();
    ui.decodeImageFromPixels(rgba, size.width.toInt(), size.height.toInt(), ui.PixelFormat.rgba8888, done.complete);
    final image = await done.future;
    final png = await image.toByteData(format: ui.ImageByteFormat.png);
    image.dispose();
    return png?.buffer.asUint8List();
  }

  @override
  Widget buildView({BoxFit fit = BoxFit.contain}) => ValueListenableBuilder<int?>(
        valueListenable: _player.textureId,
        builder: (context, id, _) {
          final size = _status.value.videoSize;
          if (id == null || id < 0 || size == null) return const SizedBox.expand();
          return SizedBox.expand(
            child: FittedBox(
              fit: fit,
              child: SizedBox(width: size.width, height: size.height, child: Texture(textureId: id)),
            ),
          );
        },
      );

  @override
  Future<void> dispose() async {
    _timer.cancel();
    await _events.cancel();
    await _states.cancel();
    await _player.disposeAsync();
    _status.dispose();
  }
}
