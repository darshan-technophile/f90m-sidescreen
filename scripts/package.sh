#!/usr/bin/env bash
# Build two packages in dist/:
#
#   f90m-sidescreen.zip           Plain app ZIP (manifest.webapp at the archive ROOT).
#                           Use with WebIDE ("Open Packaged App" / gdeploy) or
#                           extract it and point WebIDE at the folder.
#
#   f90m-sidescreen-gerdapkg.zip  GerdaPKG / GerdaOS file manager / GAB / OmniSD /
#                           Wallace-Toolbox wrapper. These installers expect an
#                           OmniSD package: a ZIP containing application.zip,
#                           metadata.json and update.webapp. Feeding them the
#                           plain app ZIP fails with "missing metadata file".
#
# Neither ZIP may wrap the app in an extra folder.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "${here}/.." && pwd)"
src="${root}/sidescreen"
out_dir="${root}/dist"
out="${out_dir}/f90m-sidescreen.zip"
wrap_out="${out_dir}/f90m-sidescreen-gerdapkg.zip"

# App origin used inside the OmniSD metadata.json (must be a hostname-style id).
app_id="sidescreen.local"

if [[ ! -f "${src}/manifest.webapp" ]]; then
  echo "error: ${src}/manifest.webapp not found" >&2
  exit 1
fi

for required in index.html css/app.css js/app.js icons/icon-56.png icons/icon-84.png icons/icon-112.png; do
  if [[ ! -f "${src}/${required}" ]]; then
    echo "error: missing ${src}/${required}" >&2
    exit 1
  fi
done

# Refuse to ship macOS metadata or editor junk.
if find "${src}" -name '.DS_Store' -o -name '*~' | grep -q .; then
  echo "error: remove .DS_Store / backup files from f90m-sidescreen/ before packaging" >&2
  exit 1
fi

mkdir -p "${out_dir}"
rm -f "${out}" "${wrap_out}"

# Staging dir on the same filesystem so the final mv is atomic. Temp archives
# must end in .zip and must not exist yet (zip would try to append to them).
stage="$(mktemp -d "${out_dir}/.stage.XXXXXX")"
trap 'rm -rf "${stage}"' EXIT

raw_tmp="${stage}/f90m-sidescreen.zip"
wrap_tmp="${stage}/f90m-sidescreen-gerdapkg.zip"

# --- 1. Plain WebIDE-format app package -------------------------------------
# Run from inside sidescreen/ so every entry is stored relative to the app root.
( cd "${src}" && zip -q -r -X "${raw_tmp}" manifest.webapp index.html css js icons )

# Sanity check: manifest.webapp must be at the zip root, never nested.
if ! unzip -Z1 "${raw_tmp}" | grep -qx 'manifest.webapp'; then
  echo "error: manifest.webapp is not at the zip root" >&2
  exit 1
fi
if unzip -Z1 "${raw_tmp}" | grep -Eq '(^|/)\.DS_Store$|(^|/)__MACOSX/'; then
  echo "error: archive contains macOS junk" >&2
  exit 1
fi
mv "${raw_tmp}" "${out}"

# --- 2. GerdaPKG / OmniSD wrapper -------------------------------------------
# Layout the phone-side installers expect at the wrapper's root:
#   application.zip   the plain app package above (byte-identical)
#   metadata.json     {"version": 1, "manifestURL": "app://<app id>/manifest.webapp"}
#   update.webapp     required by OmniSD; may be empty
wrap_stage="${stage}/wrap"
mkdir -p "${wrap_stage}"
cp "${out}" "${wrap_stage}/application.zip"
: > "${wrap_stage}/update.webapp"
printf '{"version": 1, "manifestURL": "app://%s/manifest.webapp"}\n' "${app_id}" > "${wrap_stage}/metadata.json"

( cd "${wrap_stage}" && zip -q -X "${wrap_tmp}" application.zip update.webapp metadata.json )

entries="$(unzip -Z1 "${wrap_tmp}" | sort | tr '\n' ' ')"
if [[ "${entries}" != "application.zip metadata.json update.webapp " ]]; then
  echo "error: unexpected GerdaPKG wrapper entries: ${entries}" >&2
  exit 1
fi
if ! unzip -p "${wrap_tmp}" application.zip | cmp -s - "${out}"; then
  echo "error: application.zip inside the GerdaPKG wrapper differs from ${out}" >&2
  exit 1
fi
meta="$(unzip -p "${wrap_tmp}" metadata.json)"
if [[ "${meta}" != *'"version": 1'* || "${meta}" != *"\"manifestURL\": \"app://${app_id}/manifest.webapp\""* ]]; then
  echo "error: unexpected metadata.json in GerdaPKG wrapper: ${meta}" >&2
  exit 1
fi
if ! unzip -Z1 "${wrap_tmp}" | grep -qx 'update.webapp'; then
  echo "error: update.webapp missing from GerdaPKG wrapper" >&2
  exit 1
fi
mv "${wrap_tmp}" "${wrap_out}"

echo "Built ${out}  (WebIDE / plain app package: manifest.webapp at ZIP root)"
unzip -Z1 "${out}" | sed 's/^/  /'
echo "Built ${wrap_out}  (GerdaPKG / OmniSD / Wallace package for the phone file manager)"
unzip -Z1 "${wrap_out}" | sed 's/^/  /'
