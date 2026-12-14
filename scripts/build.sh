#!/bin/bash
# Build the single-file `upii` binary for this machine (macOS or Linux) from upii.spec,
# the same definition release.yml uses. Run from the repository root with the venv active.
set -euo pipefail

echo "Building the upii binary for $(uname -s) $(uname -m) from upii.spec..."

# Install PyInstaller, and pin setuptools<81: setuptools 81 removed
# pkg_resources.NullProvider, which PyInstaller's pyi_rth_pkgres runtime hook
# needs. PyInstaller bundles the build-env's pkg_resources into the binary, so a
# newer setuptools makes the frozen binary crash at launch. (setuptools' own
# deprecation warning recommends "pin to Setuptools<81".)
pip install "setuptools<81" pyinstaller

# Same build settings as CI: fixed hash seed, timestamps from the last commit.
export PYTHONHASHSEED=0
SOURCE_DATE_EPOCH=$(git log -1 --format=%ct 2>/dev/null || date +%s)
export SOURCE_DATE_EPOCH

# Clean previous builds (keep the committed upii.spec)
rm -rf build dist

pyinstaller --clean --noconfirm upii.spec

bin="$PWD/dist/upii"
echo "Build complete. Binary at dist/upii"

# Check: `upii doctor` in an empty folder with empty model caches, as in CI.
echo "Running upii doctor in a clean folder..."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
set +e
out=$(cd "$work" && HF_HOME="$work/hf" XDG_CACHE_HOME="$work/cache" \
      SENTENCE_TRANSFORMERS_HOME="$work/st" "$bin" doctor 2>&1)
rc=$?
set -e
echo "$out"
if [ "$rc" -ne 0 ] || echo "$out" | grep -q "FAIL"; then
    echo "upii doctor failed (rc=$rc)" >&2
    exit 1
fi

python -c "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest() + '  upii')" \
    "$bin" | tee dist/upii.sha256
