/// Lecteur de Media Mesh : une interface commune, plusieurs moteurs.
///
/// L'app ne parle qu'à [MeshPlayer]. Changer de moteur ne touche que ce paquet (voir docs/app-architecture.md §3).
library;

export 'src/engines.dart' show MeshEngine, createMeshPlayer, initMeshPlayer;
export 'src/mesh_player.dart';
