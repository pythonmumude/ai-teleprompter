#!/usr/bin/env bash
# 生成自签 CA + 服务器证书（SAN 里带公网 IP）。
# CA 证书必须带 basicConstraints=critical,CA:TRUE 与 keyUsage=keyCertSign，
# 否则 iOS / Android 会拒绝信任，WSS 校验也会失败。
#
# 用法：sudo bash deploy/gen-certs.sh <公网IP> /opt/ai-teleprompter/certs
# 已有证书时：CA 扩展合法则跳过；旧版缺扩展的 CA 会自动备份到 old-<时间戳>/ 后重签。
set -euo pipefail
IP="${1:?usage: gen-certs.sh <public-ip> <out-dir>}"
OUT="${2:-/opt/ai-teleprompter/certs}"
mkdir -p "$OUT"
cd "$OUT"

ca_is_valid() {
  [ -f ca.crt ] || return 1
  local text
  text=$(openssl x509 -in ca.crt -noout -text 2>/dev/null) || return 1
  printf '%s' "$text" | grep -q "CA:TRUE" || return 1
  printf '%s' "$text" | grep -q "Certificate Sign" || return 1
  return 0
}

if [ -f server.crt ] && [ -f ca.crt ] && ca_is_valid; then
  echo "already exists and CA has valid extensions: $OUT"; exit 0
fi

# 旧证书缺 CA 扩展（或不完整）：备份后重签
if ls ca.crt server.crt ca.key server.key >/dev/null 2>&1; then
  backup="old-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$backup"
  mv ca.crt server.crt ca.key server.key "$backup"/
  echo "backed up old certs to $OUT/$backup"
fi

umask 077
cat > ca.cnf <<'CA'
[req]
distinguished_name = dn
x509_extensions = v3_ca
prompt = no

[dn]
CN = AI Teleprompter Local CA

[v3_ca]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
CA
openssl genrsa -out ca.key 4096 >/dev/null 2>&1
openssl req -x509 -new -nodes -key ca.key -sha256 -days 3650 \
  -config ca.cnf -out ca.crt

openssl genrsa -out server.key 2048 >/dev/null 2>&1
openssl req -new -key server.key -subj "/CN=${IP}" -out server.csr
cat > san.cnf <<SAN
subjectAltName=IP:${IP}
extendedKeyUsage=serverAuth
keyUsage=digitalSignature,keyEncipherment
basicConstraints=critical,CA:FALSE
SAN
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -out server.crt -days 825 -sha256 -extfile san.cnf >/dev/null 2>&1
rm -f server.csr san.cnf ca.cnf
chmod 600 ca.key server.key
chmod 644 ca.crt server.crt
echo "created: $OUT/(ca.crt server.crt server.key ca.key)"
echo "CA extensions:"
openssl x509 -in ca.crt -noout -text \
  | grep -A2 -E "X509v3 Basic Constraints|X509v3 Key Usage" || true
