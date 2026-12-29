import 'package:flutter_test/flutter_test.dart';
import 'package:mesh_player/mesh_player.dart';

void main() {
  test('pistes : export JSON lisible', () {
    const t = MeshTrack(id: '1', language: 'fre', title: 'Français', codec: 'aac');
    expect(t.toJson(), {'id': '1', 'langue': 'fre', 'titre': 'Français', 'codec': 'aac'});
    expect(const MeshTrack(id: 'x', external: true).toJson()['externe'], true);
  });

  test('état : copie partielle', () {
    final s = const MeshPlayerStatus().copyWith(playing: true, position: const Duration(seconds: 3));
    expect((s.playing, s.position, s.buffering), (true, const Duration(seconds: 3), false));
  });

  test('deux moteurs', () => expect(MeshEngine.values.map((e) => e.label), ['media_kit / libmpv', 'fvp / libmdk']));
}
