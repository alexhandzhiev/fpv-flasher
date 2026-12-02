#!/bin/sh
# Build dist/fpv-flasher_<version>_all.deb from this source tree.
#
# The package holds fpv-flasher's own Python code and its command; everything else (Python,
# its libraries, dfu-util) comes from the distribution's packages, named in Depends below.
# Needs: python3 with pip, dpkg-deb. Run from anywhere:  tools/build-deb.sh
set -eu

root=$(cd "$(dirname "$0")/.." && pwd)
python=${PYTHON:-python3}
version=$(sed -n 's/^version = "\(.*\)"$/\1/p' "$root/pyproject.toml")
[ -n "$version" ] || { echo "no version found in pyproject.toml" >&2; exit 1; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
stage="$work/fpv-flasher_${version}_all"
site="$stage/usr/lib/python3/dist-packages"
mkdir -p "$site" "$stage/usr/bin" "$stage/usr/share/doc/fpv-flasher" "$stage/DEBIAN"

"$python" -m pip wheel --quiet --no-deps --wheel-dir "$work/wheel" "$root"
"$python" -m pip install --quiet --no-deps --no-compile --target "$site" "$work"/wheel/*.whl
rm -rf "$site/bin"
# Records where the build happened; of no use on the machine it is installed on.
rm -f "$site"/fpv_flasher-*.dist-info/direct_url.json "$site"/fpv_flasher-*.dist-info/REQUESTED
sed -i '/direct_url.json\|REQUESTED/d' "$site"/fpv_flasher-*.dist-info/RECORD
find "$site" -name __pycache__ -type d -prune -exec rm -rf {} +

cat > "$stage/usr/bin/fpv-flasher" <<'EOF'
#!/usr/bin/python3
from fpv_flasher.cli import main

main()
EOF
chmod 755 "$stage/usr/bin/fpv-flasher"
cp "$root/LICENSE" "$stage/usr/share/doc/fpv-flasher/copyright"
cp "$root/README.md" "$stage/usr/share/doc/fpv-flasher/README.md"

size=$(du -sk "$stage/usr" | cut -f1)
cat > "$stage/DEBIAN/control" <<EOF
Package: fpv-flasher
Version: $version
Section: electronics
Priority: optional
Architecture: all
Depends: python3 (>= 3.12), python3-typer (>= 0.12), python3-rich (>= 13), python3-serial (>= 3.5), python3-platformdirs (>= 4), dfu-util
Installed-Size: $size
Maintainer: fpv-flasher contributors <noreply@github.com>
Homepage: https://github.com/alexhandzhiev/fpv-flasher
Description: Safe command-line firmware flasher for Betaflight flight controllers
 Flashes Betaflight firmware over USB DFU. It checks everything before it
 writes anything, backs up the settings first, and verifies the result.
 Nothing about a particular board is built in.
EOF

find "$stage" -type d -exec chmod 755 {} +
find "$stage/usr/lib" "$stage/usr/share" -type f -exec chmod 644 {} +
mkdir -p "$root/dist"
dpkg-deb --root-owner-group --build "$stage" "$root/dist/fpv-flasher_${version}_all.deb" >/dev/null
echo "$root/dist/fpv-flasher_${version}_all.deb"
