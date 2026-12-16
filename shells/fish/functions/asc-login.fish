function asc-login --description 'Store the App Store Connect API key from 1Password in the asc keychain profile'
    set -l vault Personal
    set -l item 'App Store Connect API Key'
    set -l ref "op://$vault/$item"

    set -l key_id (op read "$ref/key id"); or return 1
    set -l issuer_id (op read "$ref/issuer id"); or return 1
    set -l p8_name (op item get $item --vault $vault --format json | jq -r '[.files[]?.name | select(endswith(".p8"))][0] // empty')
    if test -z "$p8_name"
        echo "asc-login: attach the AuthKey_*.p8 file to the 1Password item '$item'" >&2
        return 1
    end

    set -l tmp (mktemp -d)
    chmod 700 $tmp
    set -l key_file $tmp/AuthKey_$key_id.p8
    op read --out-file $key_file "$ref/$p8_name" >/dev/null
    and chmod 600 $key_file
    and asc auth login --name personal --key-id $key_id --issuer-id $issuer_id --private-key $key_file --network
    set -l result $status
    rm -rf $tmp
    return $result
end
