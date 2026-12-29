#!/usr/bin/env bash
# Banc du lecteur de l'app (jalon A1) : fichiers synthétiques (mire + bips, aucun contenu protégé) qui couvrent les
# cas difficiles pour un lecteur natif, servis en HTTP avec Range (comme la gateway en lecture directe).
#
#   bash testdata/banc-lecteur.sh <dossier>            génère les fichiers (une seule fois)
#   bash testdata/banc-lecteur.sh <dossier> servir IP  les sert sur http://IP:28090/ (conteneur nginx, lecture seule)
#   bash testdata/banc-lecteur.sh <dossier> arreter    arrête le service
#
# Repères pour juger à l'œil : l'image affiche le temps écoulé (vérifie les sauts), la piste anglaise sonne à 440 Hz et
# la française à 660 Hz ; un sous-titre est affiché en permanence (5 s chacun, sans trou) et dit son origine
# (« SRT intégré FR », « ASS intégré EN », « SRT externe »).
set -euo pipefail
OUT="${1:?dossier de sortie}"; ACTION="${2:-generer}"
mkdir -p "$OUT"; cd "$OUT"

case "$ACTION" in
  servir)
    IP="${3:?IP manquante}"
    docker rm -f banc-lecteur >/dev/null 2>&1 || true
    docker run -d --name banc-lecteur --restart no -p "$IP:28090:80" -v "$PWD:/usr/share/nginx/html:ro" nginx:alpine >/dev/null
    echo "servi sur http://$IP:28090/"; exit 0 ;;
  arreter) docker rm -f banc-lecteur >/dev/null && echo arrêté; exit 0 ;;
esac

TC="drawtext=text='%{pts\:hms}':fontsize=72:fontcolor=white:box=1:boxcolor=black@0.6:x=(w-tw)/2:y=h*0.12"
video() {  # video <largeur> <hauteur> <durée>
  echo "-f lavfi -i testsrc2=size=$1x$2:rate=25:duration=$3"
}
tone() { echo "-f lavfi -i sine=frequency=$1:sample_rate=48000:duration=$2"; }

srt() {  # srt <fichier> <texte> <durée>
  : > "$1"; local n=1
  for ((s=0; s<$3; s+=5)); do
    printf '%d\n00:%02d:%02d,000 --> 00:%02d:%02d,000\n%s (%d s)\n\n' "$n" $((s/60)) $((s%60)) $(((s+5)/60)) $(((s+5)%60)) "$2" "$s" >> "$1"
    n=$((n+1))
  done
}
ass() {  # ass <fichier> <durée> : jaune, en haut, italique (vérifie que le style ASS est rendu)
  cat > "$1" <<'EOF'
[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,64,&H0000FFFF,&H000000FF,&H00000000,&H64000000,0,1,0,0,100,100,0,0,1,3,0,8,40,40,60,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
EOF
  for ((s=0; s<$2; s+=5)); do
    printf 'Dialogue: 0,0:%02d:%02d.00,0:%02d:%02d.00,Default,,0,0,0,,ASS intégré EN, en haut en jaune (%d s)\n' \
      $((s/60)) $((s%60)) $(((s+5)/60)) $(((s+5)%60)) "$s" >> "$1"
  done
}

ff() { ffmpeg -hide_banner -loglevel error -y "$@"; }
H264="-c:v libx264 -preset veryfast -profile:v high -pix_fmt yuv420p"
HEVC10="-c:v libx265 -preset ultrafast -x265-params log-level=error -pix_fmt yuv420p10le -tag:v hvc1"

[[ -f 01-h264-aac-1080p.mp4 ]] || ff $(video 1920 1080 60) $(tone 440 60) -vf "$TC" $H264 -c:a aac -b:a 160k \
  -movflags +faststart -shortest 01-h264-aac-1080p.mp4

if [[ ! -f 02-mkv-multipistes.mkv ]]; then
  srt sous-fr.srt "SRT intégré FR" 60; ass sous-en.ass 60
  ff $(video 1920 1080 60) $(tone 440 60) $(tone 660 60) -i sous-fr.srt -i sous-en.ass -vf "$TC" \
    -map 0:v -map 1:a -map 2:a -map 3 -map 4 $H264 \
    -c:a:0 ac3 -b:a:0 448k -ac:a:0 6 -c:a:1 aac -b:a:1 128k -ac:a:1 2 -c:s:0 srt -c:s:1 ass \
    -metadata:s:a:0 language=eng -metadata:s:a:0 title="Anglais 5.1 (AC3)" -disposition:a:0 default \
    -metadata:s:a:1 language=fre -metadata:s:a:1 title="Français stéréo (AAC)" -disposition:a:1 0 \
    -metadata:s:s:0 language=fre -metadata:s:s:0 title="Français (SRT)" \
    -metadata:s:s:1 language=eng -metadata:s:s:1 title="English (ASS)" -disposition:s 0 \
    -shortest 02-mkv-multipistes.mkv
  rm -f sous-fr.srt sous-en.ass
  srt 02-mkv-multipistes.fr.srt "SRT externe" 60
fi

[[ -f 03-hevc10-eac3-1080p.mkv ]] || ff $(video 1920 1080 60) $(tone 440 60) -vf "$TC" $HEVC10 \
  -c:a eac3 -b:a 384k -ac 6 -shortest 03-hevc10-eac3-1080p.mkv

[[ -f 04-hevc10-2160p.mkv ]] || ff $(video 3840 2160 30) $(tone 440 30) -vf "$TC" $HEVC10 -b:v 20M \
  -c:a aac -b:a 160k -shortest 04-hevc10-2160p.mkv

[[ -f 05-av1-1080p.mkv ]] || ff $(video 1920 1080 30) $(tone 440 30) -vf "$TC" -c:v libsvtav1 -preset 10 \
  -pix_fmt yuv420p10le -c:a aac -b:a 160k -shortest 05-av1-1080p.mkv

# HLS fMP4, comme le remux de la gateway (lecture « remux » des navigateurs et repli iOS).
if [[ ! -f 06-hls/index.m3u8 ]]; then
  mkdir -p 06-hls
  ff $(video 1920 1080 60) $(tone 440 60) -vf "$TC" $H264 -g 50 -keyint_min 50 -sc_threshold 0 -c:a aac -b:a 160k -shortest \
    -f hls -hls_time 4 -hls_playlist_type vod -hls_segment_type fmp4 -hls_fmp4_init_filename init.mp4 \
    -hls_segment_filename '06-hls/seg-%03d.m4s' 06-hls/index.m3u8
fi

ls -la
