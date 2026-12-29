import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:flutter/widgets.dart';
import 'package:media_kit/media_kit.dart';
import 'package:media_kit_video/media_kit_video.dart';

import 'mesh_player.dart';

/// Moteur media_kit (libmpv). Sous-titres rendus par libass (styles ASS conservés).
class MediaKitMeshPlayer implements MeshPlayer {
  MediaKitMeshPlayer() {
    _subs = [
      _player.stream.position.listen((p) => _set(_status.value.copyWith(position: p))),
      _player.stream.duration.listen((d) => _set(_status.value.copyWith(duration: d))),
      _player.stream.playing.listen((p) => _set(_status.value.copyWith(playing: p))),
      _player.stream.buffering.listen((b) => _set(_status.value.copyWith(buffering: b))),
      _player.stream.completed.listen((c) => _set(_status.value.copyWith(completed: c))),
      _player.stream.error.listen((e) => _set(_status.value.copyWith(error: e))),
      _player.stream.width.listen((_) => _updateSize()),
      _player.stream.height.listen((_) => _updateSize()),
    ];
  }

  final Player _player = Player(configuration: const PlayerConfiguration(libass: true));
  late final VideoController _controller = VideoController(_player);
  final _status = ValueNotifier(const MeshPlayerStatus());
  late final List<StreamSubscription<Object?>> _subs;

  void _set(MeshPlayerStatus s) => _status.value = s;

  void _updateSize() {
    final w = _player.state.width, h = _player.state.height;
    if (w != null && h != null && w > 0 && h > 0) {
      _set(_status.value.copyWith(videoSize: Size(w.toDouble(), h.toDouble())));
    }
  }

  @override
  String get engineName => 'media_kit / libmpv';

  @override
  ValueListenable<MeshPlayerStatus> get status => _status;

  @override
  Future<void> open(Uri uri, {Duration start = Duration.zero}) =>
      _player.open(Media(uri.toString(), start: start > Duration.zero ? start : null));

  @override
  Future<void> play() => _player.play();

  @override
  Future<void> pause() => _player.pause();

  @override
  Future<void> seek(Duration position) => _player.seek(position);

  static bool _real(String id) => id != 'auto' && id != 'no';

  @override
  List<MeshTrack> get audioTracks => [
        for (final t in _player.state.tracks.audio)
          if (_real(t.id)) MeshTrack(id: t.id, language: t.language, title: t.title, codec: t.codec),
      ];

  @override
  List<MeshTrack> get subtitleTracks => [
        for (final t in _player.state.tracks.subtitle)
          if (_real(t.id))
            MeshTrack(id: t.id, language: t.language, title: t.title, codec: t.codec, external: t.uri),
      ];

  @override
  String? get activeAudioId => _real(_player.state.track.audio.id) ? _player.state.track.audio.id : null;

  @override
  String? get activeSubtitleId => _real(_player.state.track.subtitle.id) ? _player.state.track.subtitle.id : null;

  @override
  Future<void> selectAudio(MeshTrack track) =>
      _player.setAudioTrack(_player.state.tracks.audio.firstWhere((t) => t.id == track.id));

  @override
  Future<void> selectSubtitle(MeshTrack? track) => _player.setSubtitleTrack(
        track == null ? SubtitleTrack.no() : _player.state.tracks.subtitle.firstWhere((t) => t.id == track.id),
      );

  @override
  Future<void> addExternalSubtitle(Uri uri, {String? language, String? title}) =>
      _player.setSubtitleTrack(SubtitleTrack.uri(uri.toString(), title: title, language: language));

  @override
  Future<void> get firstFrame => _controller.waitUntilFirstFrameRendered;

  @override
  Future<Map<String, String>> diagnostics() async {
    final native = _player.platform;
    final out = <String, String>{'moteur': engineName};
    if (native is NativePlayer) {
      for (final p in [
        'mpv-version',
        'ffmpeg-version',
        'hwdec-current',
        'video-codec',
        'video-params/pixelformat',
        'audio-codec-name',
        'current-vo',
        'frame-drop-count',
        'decoder-frame-drop-count',
      ]) {
        try {
          out[p] = await native.getProperty(p);
        } catch (_) {
          out[p] = '?';
        }
      }
    }
    return out;
  }

  @override
  Future<Uint8List?> snapshot() => _player.screenshot(format: 'image/png', includeLibassSubtitles: true);

  @override
  Widget buildView({BoxFit fit = BoxFit.contain}) =>
      Video(controller: _controller, controls: NoVideoControls, fit: fit);

  @override
  Future<void> dispose() async {
    for (final s in _subs) {
      await s.cancel();
    }
    await _player.dispose();
    _status.dispose();
  }
}
