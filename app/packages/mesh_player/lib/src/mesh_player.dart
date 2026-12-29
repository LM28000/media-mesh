import 'package:flutter/foundation.dart';
import 'package:flutter/widgets.dart';

/// Une piste audio ou de sous-titres, telle que le moteur la voit.
@immutable
class MeshTrack {
  const MeshTrack({required this.id, this.language, this.title, this.codec, this.external = false});

  /// Identifiant propre au moteur (à repasser tel quel à [MeshPlayer.selectAudio] / [MeshPlayer.selectSubtitle]).
  final String id;
  final String? language;
  final String? title;
  final String? codec;

  /// Fichier de sous-titres à part (ajouté par [MeshPlayer.addExternalSubtitle]).
  final bool external;

  Map<String, Object?> toJson() =>
      {'id': id, 'langue': language, 'titre': title, 'codec': codec, if (external) 'externe': true};

  @override
  String toString() => 'MeshTrack($id, $language, $title, $codec${external ? ', externe' : ''})';
}

/// État instantané de la lecture.
@immutable
class MeshPlayerStatus {
  const MeshPlayerStatus({
    this.position = Duration.zero,
    this.duration = Duration.zero,
    this.playing = false,
    this.buffering = false,
    this.completed = false,
    this.videoSize,
    this.error,
  });

  final Duration position;
  final Duration duration;
  final bool playing;
  final bool buffering;
  final bool completed;
  final Size? videoSize;
  final String? error;

  MeshPlayerStatus copyWith({
    Duration? position,
    Duration? duration,
    bool? playing,
    bool? buffering,
    bool? completed,
    Size? videoSize,
    String? error,
  }) =>
      MeshPlayerStatus(
        position: position ?? this.position,
        duration: duration ?? this.duration,
        playing: playing ?? this.playing,
        buffering: buffering ?? this.buffering,
        completed: completed ?? this.completed,
        videoSize: videoSize ?? this.videoSize,
        error: error ?? this.error,
      );
}

/// Ce que l'app attend d'un moteur de lecture.
abstract class MeshPlayer {
  /// Nom du moteur et de sa bibliothèque (« media_kit / libmpv », « fvp / libmdk »).
  String get engineName;

  /// État de la lecture, mis à jour en continu.
  ValueListenable<MeshPlayerStatus> get status;

  /// Ouvre une URL (fichier direct avec Range, ou HLS) et lance la lecture à [start].
  Future<void> open(Uri uri, {Duration start = Duration.zero});

  Future<void> play();
  Future<void> pause();
  Future<void> seek(Duration position);

  List<MeshTrack> get audioTracks;
  List<MeshTrack> get subtitleTracks;

  /// Pistes actives (null : aucune / automatique).
  String? get activeAudioId;
  String? get activeSubtitleId;

  Future<void> selectAudio(MeshTrack track);

  /// null : pas de sous-titres.
  Future<void> selectSubtitle(MeshTrack? track);

  /// Ajoute un fichier de sous-titres à part (SRT, ASS, VTT) et l'active.
  Future<void> addExternalSubtitle(Uri uri, {String? language, String? title});

  /// Se termine quand la première image est affichée.
  Future<void> get firstFrame;

  /// Détails techniques (décodeur matériel ou logiciel, versions…), pour le diagnostic.
  Future<Map<String, String>> diagnostics();

  /// Image en cours, en PNG (sous-titres compris si le moteur les dessine dans l'image).
  Future<Uint8List?> snapshot();

  /// La surface vidéo, à placer dans l'arbre de widgets.
  Widget buildView({BoxFit fit = BoxFit.contain});

  Future<void> dispose();
}
