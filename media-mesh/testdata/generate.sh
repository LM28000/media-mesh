#!/usr/bin/env bash
# Génère des vidéos de test synthétiques (mire + bip, aucun contenu protégé).
# Les noms reprennent des œuvres sous licence libre (films Blender, série Pioneer One, CC BY-NC-SA)
# pour que l'identification TMDB fonctionne.
set -euo pipefail
cd "$(dirname "$0")"
DUR="${DUR:-20}"

clip() {  # clip <fichier> <largeur> <hauteur> <args vidéo> <args audio>
  local out="$1" w="$2" h="$3" vargs="$4" aargs="$5"
  [ -f "$out" ] && return 0
  mkdir -p "$(dirname "$out")"
  ffmpeg -hide_banner -loglevel error -y \
    -f lavfi -i "testsrc2=size=${w}x${h}:rate=25:duration=${DUR}" \
    -f lavfi -i "sine=frequency=440:sample_rate=48000:duration=${DUR}" \
    $vargs $aargs -shortest "$out"
  echo "  + $out"
}

H264="-c:v libx264 -preset veryfast -profile:v high -pix_fmt yuv420p"
HEVC="-c:v libx265 -preset ultrafast -x265-params log-level=error -pix_fmt yuv420p10le -tag:v hvc1"
AAC="-c:a aac -b:a 128k"
AC3="-c:a ac3 -b:a 384k -ac 6"

echo "agent-1 :"
clip "agent-1/films/Big Buck Bunny (2008)/Big Buck Bunny (2008).mp4" 1280 720 "$H264" "$AAC"
clip "agent-1/films/Sintel (2010)/Sintel (2010).mkv" 1280 720 "$H264" "$AC3"
printf '1\n00:00:01,000 --> 00:00:04,000\nSous-titre de test\n' > "agent-1/films/Sintel (2010)/Sintel (2010).fr.srt"
clip "agent-1/series/Pioneer One (2010)/Season 01/Pioneer One - S01E01.mkv" 1280 720 "$H264" "$AAC"
clip "agent-1/series/Pioneer One (2010)/Season 01/Pioneer One - S01E02.mkv" 1280 720 "$H264" "$AAC"

echo "agent-2 :"
# Même film que sur agent-1, mais fichier différent (HEVC 1080p, nom « scène ») -> doit être dédupliqué.
clip "agent-2/films/Big.Buck.Bunny.2008.1080p.HEVC.mkv" 1920 1080 "$HEVC" "$AAC"
clip "agent-2/films/Tears of Steel (2012)/Tears of Steel (2012).mp4" 1280 720 "$H264" "$AAC"
clip "agent-2/series/Pioneer One (2010)/Season 01/Pioneer One - S01E02.mkv" 1920 1080 "$HEVC" "$AC3"
clip "agent-2/series/Pioneer One (2010)/Season 01/Pioneer One - S01E03.mkv" 1280 720 "$H264" "$AAC"
echo "ok"
