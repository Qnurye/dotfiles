function codex --wraps codex --description 'Run Codex without sandboxing or approval prompts'
    set -l trust --dangerously-bypass-hook-trust
    contains -- $trust $argv; and set -e trust
    command codex \
        --config 'approval_policy="never"' \
        --config 'sandbox_mode="danger-full-access"' \
        $trust \
        $argv
end
