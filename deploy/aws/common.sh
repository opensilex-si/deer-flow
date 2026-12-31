# shellcheck shell=bash
# Sourced by every script that calls AWS from the operator's computer or
# CloudShell. Settings come from the environment or deploy/aws/site.env (not
# committed). Set AWS_PROFILE in the shell, not there: the owner steps use
# another one.
AWS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
if [ -f "$AWS_DIR/site.env" ]; then . "$AWS_DIR/site.env"; fi
# The policies name us-east-1. AWS_REGION would override AWS_DEFAULT_REGION.
export AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1
export AWS_PAGER=""

die() {
    echo "$*" >&2
    exit 1
}

# For the scripts that decide about spend; datetime needs it to read AWS times.
require_python() {
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "this script needs Python 3.11 or newer as python3"
}

# Never taken from the environment.
ACCOUNT_CHECKED=""

require_account() {
    [ -z "${ACCOUNT_CHECKED:-}" ] || return 0
    [[ ${EXPECTED_ACCOUNT_ID:-} =~ ^[0-9]{12}$ ]] || die "set EXPECTED_ACCOUNT_ID, the 12 digit id of the account to change"
    local actual
    actual=$(command aws sts get-caller-identity --query Account --output text) || die "cannot tell which account this is"
    [ "$actual" = "$EXPECTED_ACCOUNT_ID" ] || die "these credentials are for account $actual, not the expected account"
    ACCOUNT_CHECKED=1
}

# The names of the deny policies on the instance role, one per breaker trip.
# Only the names the breaker makes: the old fixed one, or one with a request id.
deny_policies() {
    local names
    names=$(aws iam list-role-policies --role-name deerflow-instance --query PolicyNames --output text) || return 1
    tr '\t' '\n' <<<"$names" |
        { grep -E '^deerflow-breaker-deny(-[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})?$' || true; }
}

# {key: application profile ARN} of the profiles that models.json names and the
# account holds, written to the file $1. Its directory also gets $1.list.
profile_arns() {
    aws bedrock list-inference-profiles --type-equals APPLICATION \
        --query "inferenceProfileSummaries[].[inferenceProfileName,inferenceProfileArn]" --output json >"$1.list" || return 1
    python3 "$AWS_DIR/registry.py" arns "$1.list" >"$1"
}

# Every AWS call of these scripts passes here. A call that is not a plain read
# first proves the account.
aws() {
    case ${2:-} in
    describe-* | get-* | list-* | wait | filter-log-events) ;;
    *) require_account ;;
    esac
    command aws "$@"
}
