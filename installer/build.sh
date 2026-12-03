#!/usr/bin/env bash
# Сборка установщика TWAP_Radar_Setup.exe (на Linux: нужны curl, unzip, python3 с pip, makensis).
#   bash installer/build.sh [версия]
# Результат: dist/TWAP_Radar_Setup.exe
set -euo pipefail

VERSION="${1:-1.0.0}"
PYVER="3.13.13"
PYTAG="313"
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
BUILD="$ROOT/build"
STAGE="$BUILD/stage"
DIST="$ROOT/dist"

test -f "$ROOT/twapscan/model/predictor.json" || { echo "нет модели: сначала python tools/train_predictor.py"; exit 1; }

rm -rf "$STAGE"
mkdir -p "$STAGE/python" "$BUILD/cache" "$DIST"

# 1. встроенный Python для Windows x64
ZIP="$BUILD/cache/python-$PYVER-embed-amd64.zip"
[ -f "$ZIP" ] || curl -fsSL -o "$ZIP" "https://www.python.org/ftp/python/$PYVER/python-$PYVER-embed-amd64.zip"
unzip -q "$ZIP" -d "$STAGE/python"
cat > "$STAGE/python/python$PYTAG._pth" <<EOF
python$PYTAG.zip
.
Lib\\site-packages
..
import site
EOF

# 2. библиотеки — готовые колёса под Windows
python3 -m pip install -q --target "$STAGE/python/Lib/site-packages" --platform win_amd64 \
  --python-version "$PYVER" --implementation cp --only-binary=:all: -r "$ROOT/requirements.txt"
find "$STAGE/python/Lib/site-packages" -name "__pycache__" -type d -prune -exec rm -rf {} +

# 3. программа (без автотестов, инструментов обучения и соседнего OI_SCREENER)
cp "$ROOT/run.py" "$ROOT/requirements.txt" "$ROOT/README.md" "$ROOT/.env.example" "$STAGE/"
cp -r "$ROOT/twapscan" "$ROOT/web" "$STAGE/"
find "$STAGE/twapscan" -name "__pycache__" -type d -prune -exec rm -rf {} +
cp "$HERE/launch.py" "$HERE/twap_radar.ico" "$STAGE/"
sed 's/$/\r/' "$HERE/TWAP Radar.cmd" > "$STAGE/TWAP Radar.cmd"
printf 'TWAP Radar %s\r\nУстановлено из TWAP_Radar_Setup.exe. Запуск: ярлык "TWAP Radar" на рабочем столе.\r\n' "$VERSION" > "$STAGE/VERSION.txt"

# 4. установщик
OUT="$DIST/TWAP_Radar_Setup.exe"
(cd "$HERE" && makensis -V2 -DVERSION="$VERSION" -DSTAGE="$STAGE" -DOUTFILE="$OUT" installer.nsi)
ls -la "$OUT"
sha256sum "$OUT"
