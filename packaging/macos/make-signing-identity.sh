#!/bin/bash
# Makes the free, self-made code-signing identity that gives every Mac release the same signature, so the
# Keychain and the macOS firewall remember Headstart across updates (docs/mac-app-design.md, 9.2). To
# Gatekeeper it is the same as unsigned: friends still use "Open Anyway" once per version.
#
# Run once, by the owner, on their own Mac:
#   packaging/macos/make-signing-identity.sh [folder]          (default: ~/.headstart-signing)
# It writes, in a folder only you can read:
#   headstart-signing.p12        certificate + private key (never commit it, never put it in Job Search/)
#   headstart-signing.password   the .p12 password
#   headstart-signing.cer        the certificate alone (public; its SHA-256 is printed)
# Then add the two GitHub Actions secrets it prints (MACOS_SIGNING_P12, MACOS_SIGNING_P12_PASSWORD).
# Refuses to overwrite an existing identity: a new one means one more Keychain prompt for every friend.
set -euo pipefail

DIR="${1:-$HOME/.headstart-signing}"
NAME="Headstart Self-Signed Code Signing"
OPENSSL=/usr/bin/openssl          # LibreSSL: its .p12 files import with macOS's `security` everywhere

if [[ -e "$DIR/headstart-signing.p12" ]]; then
  echo "An identity already exists in $DIR; not replacing it." >&2
  exit 1
fi
umask 077
mkdir -p "$DIR"
chmod 700 "$DIR"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

cat > "$WORK/cert.cnf" <<EOF
[req]
distinguished_name = dn
prompt = no
x509_extensions = ext
[dn]
CN = $NAME
O = Headstart contributors
[ext]
basicConstraints = critical, CA:false
keyUsage = critical, digitalSignature
extendedKeyUsage = critical, codeSigning
subjectKeyIdentifier = hash
EOF

"$OPENSSL" req -x509 -newkey rsa:3072 -nodes -sha256 -days 7300 -config "$WORK/cert.cnf" \
  -keyout "$WORK/key.pem" -out "$WORK/cert.pem" 2>/dev/null
PASS="$("$OPENSSL" rand -hex 24)"
"$OPENSSL" pkcs12 -export -inkey "$WORK/key.pem" -in "$WORK/cert.pem" -name "$NAME" \
  -passout "pass:$PASS" -out "$DIR/headstart-signing.p12"
printf '%s' "$PASS" > "$DIR/headstart-signing.password"
"$OPENSSL" x509 -in "$WORK/cert.pem" -outform der -out "$DIR/headstart-signing.cer"
chmod 600 "$DIR"/*

echo "Made $NAME in $DIR"
echo "Certificate SHA-256: $(shasum -a 256 "$DIR/headstart-signing.cer" | cut -d' ' -f1)"
echo
echo "Add it to GitHub (from the repository folder):"
echo "  base64 -i \"$DIR/headstart-signing.p12\" | gh secret set MACOS_SIGNING_P12"
echo "  gh secret set MACOS_SIGNING_P12_PASSWORD < \"$DIR/headstart-signing.password\""
echo
echo "Keep a copy of the folder somewhere safe (a password manager). If it is lost, the next release has a"
echo "new signature and every friend's Mac asks once more about the Keychain."
