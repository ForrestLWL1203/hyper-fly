#!/bin/sh
# Offline build. The checked-in browser assets run without Node on the operator's machine.
set -eu
cd "$(dirname "$0")"
../../../dashboard/node_modules/.bin/esbuild app.jsx --jsx=transform --format=iife --minify --charset=utf8 --outfile=app.js
