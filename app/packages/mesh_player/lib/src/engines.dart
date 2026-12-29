import 'package:media_kit/media_kit.dart' as mk;

import 'fvp_engine.dart';
import 'media_kit_engine.dart';
import 'mesh_player.dart';

enum MeshEngine {
  mediaKit('media_kit / libmpv'),
  fvp('fvp / libmdk');

  const MeshEngine(this.label);
  final String label;
}

/// À appeler une fois au démarrage de l'app, avant de créer un lecteur.
void initMeshPlayer() {
  mk.MediaKit.ensureInitialized();
}

MeshPlayer createMeshPlayer(MeshEngine engine) => switch (engine) {
      MeshEngine.mediaKit => MediaKitMeshPlayer(),
      MeshEngine.fvp => FvpMeshPlayer(),
    };
