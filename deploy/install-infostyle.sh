#!/usr/bin/env bash
set -euo pipefail

src=$1 target=$2 root=$3 jump=${4:-}
opts=()
if [[ -n "$jump" ]]; then opts=(-J "$jump"); fi
if [[ "$root" != /* || "$root" == *[!a-zA-Z0-9_./-]* ]]; then
    printf '%s\n' 'Invalid deploy directory' >&2
    exit 2
fi
bundle=$(mktemp)
trap 'rm -f -- "$bundle"' EXIT
COPYFILE_DISABLE=1 tar --format ustar --no-xattrs -chf - -C "$src" SKILL.md references scripts | gzip -n > "$bundle"
sha=$(shasum -a 256 "$bundle" | cut -d' ' -f1)
# The validated directory and the local checksum must expand before SSH.
# shellcheck disable=SC2029
ssh "${opts[@]}" "$target" "mkdir -p '$root/skills'; cd '$root/skills' && bash -c '
    set -euo pipefail
    upload=\$(mktemp .infostyle-upload.XXXXXXXX)
    stage=\$(mktemp -d .infostyle-stage.XXXXXXXX)
    trap \"rm -f -- \$upload; rm -rf -- \$stage\" EXIT
    dd of=\"\$upload\" status=none
    [[ \$(sha256sum \"\$upload\" | cut -d\" \" -f1) == \"\$1\" ]]
    tar -xzf \"\$upload\" -C \"\$stage\"
    test -s \"\$stage/SKILL.md\"
    for ref in composition humanizer reviewer; do test -s \"\$stage/references/\$ref.md\"; done
    ../.venv/bin/python -I \"\$stage/scripts/sanitize.py\" --help >/dev/null
    ../.venv/bin/python -I \"\$stage/scripts/slopcheck.py\" --help >/dev/null
    test -s \"\$stage/scripts/rules.json\"
    printf \"%s\\n\" \"\$1\" > \"\$stage/.snapshot-sha256\"
    version=infostyle-\$1
    if [[ ! -d \"\$version\" ]]; then mv -T -- \"\$stage\" \"\$version\"; fi
    flock -w 30 ../.cron-main.lock bash -c \"ln -s -- \\\"\$version\\\" \\\"\$stage.link\\\" && mv -Tf -- \\\"\$stage.link\\\" infostyle\"
    printf \"infostyle: %s\\n\" \"\$1\"
' bash '$sha'" < "$bundle"
