#!/usr/bin/env bash
# Start a throwaway Postgres test server for korpg, with TLS and four
# auth methods. Safe to run again: the old korpg-test container is replaced.
# KORPG_TEST_PG_VERSION picks the major version (default 18).
# Prints the export lines for KORPG_TEST_DSN and KORPG_TEST_CA.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NAME=korpg-test
PORT="${KORPG_TEST_PORT:-55432}"
IMAGE="postgres:${KORPG_TEST_PG_VERSION:-18}"
CERTS="$HERE/.certs"
CA="$CERTS/ca.crt"

# Write a throwaway CA and a server certificate for localhost into $CERTS.
make_certs() {
    rm -rf "$CERTS"
    mkdir -m 700 "$CERTS"
    cd "$CERTS"
    openssl req -x509 -newkey rsa:2048 -nodes -days 365 -keyout ca.key -out ca.crt \
        -subj "/CN=korpg test CA" \
        -addext "basicConstraints=critical,CA:TRUE" \
        -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null
    openssl req -newkey rsa:2048 -nodes -keyout server.key -out server.csr \
        -subj "/CN=localhost" 2>/dev/null
    printf '%s\n' "subjectAltName=DNS:localhost,IP:127.0.0.1" \
        "basicConstraints=CA:FALSE" "keyUsage=digitalSignature,keyEncipherment" \
        "extendedKeyUsage=serverAuth" > server.ext
    openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
        -days 365 -extfile server.ext -out server.crt 2>/dev/null
    rm -f ca.key ca.srl server.csr server.ext
    cd "$HERE"
}

# Replace any old container and start a new one. The server key is copied
# inside the container with owner postgres and mode 600, which Postgres requires.
start_container() {
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    docker run -d --name "$NAME" -p "$PORT:5432" \
        -e POSTGRES_PASSWORD=postgres \
        -v "$CERTS:/certs-src:ro" \
        -v "$HERE/pg_hba.conf:/etc/korpg/pg_hba.conf:ro" \
        -v "$HERE/init.sql:/docker-entrypoint-initdb.d/init.sql:ro" \
        --entrypoint /bin/sh "$IMAGE" -c \
        'install -d /etc/korpg &&
         install -o postgres -g postgres -m 600 /certs-src/server.key /etc/korpg/server.key &&
         install -o postgres -g postgres -m 644 /certs-src/server.crt /etc/korpg/server.crt &&
         exec docker-entrypoint.sh postgres -c ssl=on \
           -c ssl_cert_file=/etc/korpg/server.crt -c ssl_key_file=/etc/korpg/server.key \
           -c hba_file=/etc/korpg/pg_hba.conf' >/dev/null
}

# Wait until the final server answers on TCP (the init-time server listens on
# the socket only). Give up after 60 seconds and show the last log lines.
wait_ready() {
    local deadline=$((SECONDS + 60))
    until docker exec "$NAME" pg_isready -q -h 127.0.0.1 -p 5432; do
        if ((SECONDS >= deadline)); then
            echo "korpg-test was not ready after 60 s. Last logs:" >&2
            docker logs --tail 30 "$NAME" >&2
            exit 1
        fi
        sleep 1
    done
}

# Print the variables for the shell, and add them to $GITHUB_ENV in CI.
print_env() {
    local dsn="postgresql://k_scram:scram-pw@localhost:$PORT/korpg?sslmode=disable"
    echo "export KORPG_TEST_DSN=$dsn"
    echo "export KORPG_TEST_CA=$CA"
    if [[ -n "${GITHUB_ENV:-}" ]]; then
        printf 'KORPG_TEST_DSN=%s\nKORPG_TEST_CA=%s\n' "$dsn" "$CA" >>"$GITHUB_ENV"
    fi
}

make_certs
start_container
wait_ready
print_env
echo "note: $CERTS holds throwaway private keys. It is not in .gitignore." >&2
