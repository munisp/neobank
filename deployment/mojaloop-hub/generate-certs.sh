#!/usr/bin/env bash
# Generate development mTLS + JWS key material for the Mojaloop DFSP adapter.
# Output lands in the paths MojaloopConfig expects (/etc/mojaloop/*, or
# override with MOJALOOP_CERT_DIR). NOT for production — production certs come
# from the hub operator's PKI; this unblocks lab/staging interop testing.
set -euo pipefail

OUT_DIR="${MOJALOOP_CERT_DIR:-/etc/mojaloop}"
mkdir -p "$OUT_DIR"
cd "$OUT_DIR"

DAYS="${CERT_DAYS:-825}"
SUBJ_BASE="/C=NG/L=Lagos/O=NeoBank"

echo "==> CA"
openssl genrsa -out ca.key 4096
openssl req -x509 -new -nodes -key ca.key -sha256 -days "$DAYS" \
  -subj "$SUBJ_BASE/CN=NeoBank Mojaloop Dev CA" -out ca.crt

echo "==> DFSP client certificate (mTLS)"
openssl genrsa -out client.key 2048
openssl req -new -key client.key -subj "$SUBJ_BASE/CN=neobank-dfsp" -out client.csr
openssl x509 -req -in client.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -days "$DAYS" -sha256 -out client.crt

echo "==> Hub certificate placeholder (signed by same dev CA)"
openssl genrsa -out hub.key 2048
openssl req -new -key hub.key -subj "$SUBJ_BASE/CN=mojaloop-hub" -out hub.csr
openssl x509 -req -in hub.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -days "$DAYS" -sha256 -out hub.crt

echo "==> JWS signing keypair (RSA)"
openssl genrsa -out private.pem 2048
openssl rsa -in private.pem -pubout -out public.pem
# The "hub public key" for signature verification (dev: self-pair)
openssl rsa -in hub.key -pubout -out hub_public.pem

chmod 600 *.key private.pem
rm -f *.csr ca.srl

echo "Done. Material in $OUT_DIR:"
ls -1 "$OUT_DIR"
echo
echo "Point the app at it with:"
echo "  MOJALOOP_PRIVATE_KEY_PATH=$OUT_DIR/private.pem"
echo "  MOJALOOP_PUBLIC_KEY_PATH=$OUT_DIR/public.pem"
echo "  MOJALOOP_HUB_PUBLIC_KEY_PATH=$OUT_DIR/hub_public.pem"
echo "  MOJALOOP_CLIENT_CERT_PATH=$OUT_DIR/client.crt"
echo "  MOJALOOP_CLIENT_KEY_PATH=$OUT_DIR/client.key"
echo "  MOJALOOP_CA_CERT_PATH=$OUT_DIR/ca.crt"
