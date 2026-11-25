# aws-mcp setup: adds one profile per account to ~/.aws/config and ~/.aws/credentials, pointing at the proxy.
#   curl -s http://aws-mcp:8080 | sh                  asks which accounts when a terminal is attached, else installs all
#   curl -s http://aws-mcp:8080 | sh -s -- NAME...    installs only these accounts (names or numbers)
# Existing profiles with the same name are replaced; other profiles are kept.
# server.py puts ACCOUNTS ("name region account_id" lines), PROXY_URL and MULTIPART_THRESHOLD above this comment.
# Everything runs inside main, so sh has read the whole script before anything reads stdin.

# Remove section $2 (exact header line) from file $1, and make sure the file ends with a newline.
strip() {
    [ -f "$1" ] || return 0
    awk -v h="$2" '/^[[:space:]]*\[/ { skip = ($0 == h) } !skip' "$1" > "$1.tmp" && mv "$1.tmp" "$1"
    [ -z "$(tail -c 1 "$1")" ] || echo >> "$1"
}

install() {  # name region account_id
    strip "$config" "[profile $1]"
    strip "$creds" "[$1]"
    printf '[profile %s]\nregion = %s\nendpoint_url = %s\ns3 =\n  multipart_threshold = %s\n\n' \
        "$1" "$2" "$PROXY_URL" "$MULTIPART_THRESHOLD" >> "$config"
    printf '[%s]\naws_access_key_id = %s\naws_secret_access_key = unused\n\n' "$1" "$1" >> "$creds"
    echo "installed profile $1 (account $3, $2)"
}

main() {
    set -f
    umask 077
    config=${AWS_CONFIG_FILE:-$HOME/.aws/config}
    creds=${AWS_SHARED_CREDENTIALS_FILE:-$HOME/.aws/credentials}
    if [ -z "$ACCOUNTS" ]; then
        echo "aws-mcp has no accounts" >&2
        return 1
    fi
    names=$*
    if [ -z "$names" ] && (exec < /dev/tty) 2> /dev/null; then
        echo "$ACCOUNTS" | awk '{ printf "  %d) %s (%s, %s)\n", NR, $1, $3, $2 }'
        printf 'Accounts to install (numbers or names, empty for all): '
        read -r names < /dev/tty
    fi
    [ -n "$names" ] || names=$(echo "$ACCOUNTS" | awk '{ print $1 }')
    mkdir -p "$(dirname "$config")" "$(dirname "$creds")" || return 1
    rc=0
    for n in $names; do
        case $n in
            *[!0-9]*) line=$(echo "$ACCOUNTS" | awk -v n="$n" '$1 == n') ;;
            *) line=$(echo "$ACCOUNTS" | sed -n "${n}p") ;;
        esac
        if [ -z "$line" ]; then
            echo "unknown account: $n" >&2
            rc=1
            continue
        fi
        install $line
    done
    echo "use: aws --profile NAME sts get-caller-identity"
    return $rc
}

main "$@"
