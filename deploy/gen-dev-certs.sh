#!/bin/sh
# Creates a DEVELOPMENT certificate authority and a broker certificate in deploy/certs (or $1).
# Never use these files for a real installation.
set -eu
dir="${1:-$(dirname "$0")/certs}"
[ -f "$dir/server.crt" ] && [ -f "$dir/ca.crt" ] && { echo "certificates exist in $dir"; exit 0; }
umask 077
mkdir -p "$dir"
cat > "$dir/ca.cnf" <<EOF
[req]
prompt = no
distinguished_name = dn
x509_extensions = v3
[dn]
CN = CellWatch development CA
[v3]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
EOF
cat > "$dir/server.cnf" <<EOF
basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
subjectAltName = DNS:mosquitto, DNS:toxiproxy, DNS:localhost, DNS:host.docker.internal, IP:127.0.0.1
EOF
openssl ecparam -name prime256v1 -genkey -noout -out "$dir/ca.key"
openssl req -x509 -new -key "$dir/ca.key" -sha256 -days 825 -config "$dir/ca.cnf" -out "$dir/ca.crt"
openssl ecparam -name prime256v1 -genkey -noout -out "$dir/server.key"
openssl req -new -key "$dir/server.key" -subj "/CN=mosquitto" -out "$dir/server.csr"
openssl x509 -req -in "$dir/server.csr" -CA "$dir/ca.crt" -CAkey "$dir/ca.key" -CAcreateserial \
  -sha256 -days 825 -extfile "$dir/server.cnf" -out "$dir/server.crt"
rm -f "$dir/server.csr" "$dir/ca.cnf" "$dir/server.cnf"
# Containers run as other users and read these. The CA key stays private.
chmod 755 "$dir"; chmod 644 "$dir/ca.crt" "$dir/server.crt"
echo "created development certificates in $dir"
