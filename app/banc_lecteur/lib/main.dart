// Banc du lecteur (jalon A1) : lit les mêmes fichiers avec chaque moteur de MeshPlayer et mesure ce qui compte pour
// l'app. Jetable : il sert à choisir le moteur. Fichiers : testdata/banc-lecteur.sh (servis en HTTP avec Range).
//
//   flutter run -d macos --dart-define=BANC_BASE=http://192.168.0.75:28090 [--dart-define=MOTEURS=fvp]
//
// Chaque résultat est écrit sur la sortie (« BANC {json} »), les captures dans le dossier temporaire de l'app
// (« CAPTURE <chemin> »), et le tout dans banc-resultats.json à la fin (« BANC_FIN <chemin> »).
import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:ui' as ui;

import 'package:material_ui/material_ui.dart';
import 'package:flutter/rendering.dart';
import 'package:mesh_player/mesh_player.dart';

const base = String.fromEnvironment('BANC_BASE', defaultValue: 'http://192.168.0.75:28090');
const moteurs = String.fromEnvironment('MOTEURS', defaultValue: 'mediaKit,fvp');
const filtreCas = String.fromEnvironment('CAS', defaultValue: '');
const sousTitres = String.fromEnvironment('SOUS_TITRES', defaultValue: 'tous'); // aucun, integres, externe, tous

class Cas {
  const Cas(this.id, this.chemin, {this.multipistes = false, this.mesureImages = false});
  final String id;
  final String chemin;
  final bool multipistes;
  final bool mesureImages;
}

const tousLesCas = [
  Cas('h264-aac-mp4', '01-h264-aac-1080p.mp4'),
  Cas('mkv-multipistes', '02-mkv-multipistes.mkv', multipistes: true),
  Cas('hevc10-eac3', '03-hevc10-eac3-1080p.mkv'),
  Cas('hevc10-4k', '04-hevc10-2160p.mkv', mesureImages: true),
  Cas('av1', '05-av1-1080p.mkv'),
  Cas('hls-fmp4', '06-hls/index.m3u8'),
];

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  initMeshPlayer();
  runApp(const MaterialApp(debugShowCheckedModeBanner: false, home: Banc()));
}

class Banc extends StatefulWidget {
  const Banc({super.key});
  @override
  State<Banc> createState() => _BancState();
}

class _BancState extends State<Banc> {
  final _cadre = GlobalKey();
  final _journal = <String>[];
  final _resultats = <Map<String, Object?>>[];
  MeshPlayer? _lecteur;
  String _etape = 'démarrage';
  late final Directory _dossier;

  @override
  void initState() {
    super.initState();
    unawaited(_lancer());
  }

  void _log(String s) {
    debugPrint(s);
    setState(() {
      _journal.add(s);
      if (_journal.length > 12) _journal.removeAt(0);
    });
  }

  Future<void> _lancer() async {
    _dossier = await Directory('${Directory.systemTemp.path}/banc-lecteur').create(recursive: true);
    await Future<void>.delayed(const Duration(seconds: 1));
    final cas = tousLesCas.where((c) => filtreCas.isEmpty || filtreCas.split(',').contains(c.id));
    for (final m in moteurs.split(',')) {
      final moteur = MeshEngine.values.byName(m);
      for (final c in cas) {
        await _cas(moteur, c);
      }
    }
    final f = File('${_dossier.path}/banc-resultats.json');
    await f.writeAsString(const JsonEncoder.withIndent(' ').convert({
      'plateforme': '${Platform.operatingSystem} ${Platform.operatingSystemVersion}',
      'resultats': _resultats,
    }));
    setState(() => _etape = 'terminé');
    debugPrint('BANC_FIN ${f.path}');
  }

  Future<bool> _attendre(bool Function() ok, Duration max) async {
    final fin = DateTime.now().add(max);
    while (DateTime.now().isBefore(fin)) {
      if (ok()) return true;
      await Future<void>.delayed(const Duration(milliseconds: 50));
    }
    return ok();
  }

  Future<void> _pause(int ms) => Future<void>.delayed(Duration(milliseconds: ms));

  Future<void> _capture(MeshPlayer p, String nom) async {
    final base = '${_dossier.path}/$nom';
    try {
      await _dossier.create(recursive: true); // Android peut vider code_cache en cours de route.
      final boundary = _cadre.currentContext!.findRenderObject()! as RenderRepaintBoundary;
      final image = await boundary.toImage();
      final png = await image.toByteData(format: ui.ImageByteFormat.png);
      image.dispose();
      await File('$base-ecran.png').writeAsBytes(png!.buffer.asUint8List());
      debugPrint('CAPTURE $base-ecran.png');
    } catch (e) {
      debugPrint('CAPTURE échec écran $nom : $e');
    }
    try {
      final png = await p.snapshot();
      if (png != null) {
        await File('$base-moteur.png').writeAsBytes(png);
        debugPrint('CAPTURE $base-moteur.png');
      }
    } catch (e) {
      debugPrint('CAPTURE échec moteur $nom : $e');
    }
  }

  Future<void> _cas(MeshEngine moteur, Cas c) async {
    final p = createMeshPlayer(moteur);
    final nom = '${moteur.name}-${c.id}';
    setState(() {
      _lecteur = p;
      _etape = '${moteur.label} — ${c.chemin}';
    });
    final r = <String, Object?>{'moteur': moteur.label, 'cas': c.id};
    Duration pos() => p.status.value.position;
    final sw = Stopwatch()..start();
    debugPrint('ETAPE $nom ouverture');
    try {
      await p.open(Uri.parse('$base/${c.chemin}')).timeout(const Duration(seconds: 20));
      debugPrint('ETAPE $nom ouvert');
      r['ouverture_ms'] = sw.elapsedMilliseconds;
      await p.firstFrame.timeout(const Duration(seconds: 20));
      r['premiere_image_ms'] = sw.elapsedMilliseconds;
      r['lecture_1s'] = await _attendre(() => pos() >= const Duration(seconds: 1), const Duration(seconds: 20));
      r['lecture_1s_ms'] = sw.elapsedMilliseconds;
      await _pause(1500);
      await _capture(p, '$nom-1-debut');
      r['pistes_audio'] = [for (final t in p.audioTracks) t.toJson()];
      r['sous_titres'] = [for (final t in p.subtitleTracks) t.toJson()];

      final duree = p.status.value.duration;
      r['duree_s'] = duree.inMilliseconds / 1000;
      final cible = duree * 0.6;
      final sw2 = Stopwatch()..start();
      await p.seek(cible);
      r['saut_ok'] = await _attendre(
          () => pos() >= cible + const Duration(milliseconds: 300) && pos() < cible + const Duration(seconds: 6),
          const Duration(seconds: 15));
      r['saut_ms'] = sw2.elapsedMilliseconds;
      r['saut_cible_s'] = cible.inMilliseconds / 1000;
      await _pause(1200);
      r['position_apres_saut_s'] = pos().inMilliseconds / 1000;
      await _capture(p, '$nom-2-apres-saut');

      if (c.multipistes) {
        final audio = p.audioTracks;
        r['audio_actif_avant'] = p.activeAudioId;
        if (audio.length >= 2) {
          await p.selectAudio(audio[1]);
          await _pause(1500);
          r['audio_actif_apres'] = p.activeAudioId;
          r['audio_bascule_ok'] = p.activeAudioId == audio[1].id && p.status.value.playing;
        }
        await p.seek(const Duration(seconds: 1));
        var n = 3;
        for (final t in p.subtitleTracks.where((t) => !t.external && (sousTitres == 'tous' || sousTitres == 'integres'))) {
          await p.selectSubtitle(t);
          await _pause(2000); // sous-titres de test continus : il y en a toujours un à l'écran
          r['sous_titre_${t.id}_actif'] = p.activeSubtitleId;
          await _capture(p, '$nom-${n++}-sous-titre-${t.codec}');
        }
        if (sousTitres == 'tous' || sousTitres == 'externe') {
          await p.addExternalSubtitle(Uri.parse('$base/02-mkv-multipistes.fr.srt'), language: 'fre', title: 'Externe');
          await _pause(2000); // sous-titres de test continus : il y en a toujours un à l'écran
          r['sous_titre_externe_actif'] = p.activeSubtitleId;
          await _capture(p, '$nom-${n++}-sous-titre-externe');
        }
        if (sousTitres != 'aucun') await p.selectSubtitle(null);
      }

      if (c.mesureImages) {
        await p.seek(const Duration(seconds: 2));
        await _pause(8000);
      }
      r['diagnostic'] = await p.diagnostics();
    } catch (e) {
      r['erreur'] = '$e';
    }
    r['erreur_moteur'] = p.status.value.error;
    debugPrint('BANC ${jsonEncode(r)}');
    _log('${moteur.name} ${c.id} : ${r['erreur'] ?? 'image ${r['premiere_image_ms']} ms, saut ${r['saut_ms']} ms'}');
    _resultats.add(r);
    setState(() => _lecteur = null);
    debugPrint('ETAPE $nom libération');
    try {
      await p.dispose().timeout(const Duration(seconds: 10));
      debugPrint('ETAPE $nom libéré');
    } on TimeoutException {
      debugPrint('ETAPE $nom LIBÉRATION BLOQUÉE (10 s)');
      _resultats.add({'moteur': moteur.label, 'cas': c.id, 'liberation_bloquee': true});
    }
    await _pause(500);
  }

  @override
  Widget build(BuildContext context) => Scaffold(
        backgroundColor: const Color(0xFF0D0D10),
        body: Column(children: [
          Padding(
            padding: const EdgeInsets.all(8),
            child: Text(_etape, style: const TextStyle(color: Colors.white, fontSize: 14)),
          ),
          Expanded(
            child: RepaintBoundary(
              key: _cadre,
              child: ColoredBox(color: Colors.black, child: _lecteur?.buildView() ?? const SizedBox.expand()),
            ),
          ),
          SizedBox(
            height: 150,
            child: ListView(
              padding: const EdgeInsets.all(8),
              children: [for (final l in _journal) Text(l, style: const TextStyle(color: Colors.white70, fontSize: 11))],
            ),
          ),
        ]),
      );
}
