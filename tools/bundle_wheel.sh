#!/bin/sh
# The wheel every GAIA bundle deploys (artifacts.gaia_wheel.build; runs from the repo root).
# GAIA_WHEEL set (make install WHEEL=...): that prebuilt wheel, normally the compiled release wheel, so the
# customer's workspace gets no readable source (D-156). Unset: a source wheel built from this checkout (dev).
set -e
mkdir -p dist
if [ -n "${GAIA_WHEEL:-}" ]; then
  rm -f dist/gaia-*.whl
  cp "$GAIA_WHEEL" dist/
else
  uv build --wheel -o dist
fi
