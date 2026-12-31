# shellcheck shell=bash
# Shared by the operator scripts. Source it; do not run it.
# Settings come from the environment or deploy/aws/site.env (not committed).
# Set AWS_PROFILE in the shell, not there: the owner steps use another one.
AWS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
if [ -f "$AWS_DIR/site.env" ]; then . "$AWS_DIR/site.env"; fi
# The policies name us-east-1. AWS_REGION would override AWS_DEFAULT_REGION.
export AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1
export AWS_PAGER=""
STACK=${STACK:-deerflow}
DATA_SIZE_GB=${DATA_SIZE_GB:-100}

die() {
    echo "$*" >&2
    exit 1
}

# The command line that runs a script as root on the host. Session Manager does
# not report the exit code, so the command prints it.
remote_command() { # script
    local encoded
    encoded=$(printf '%s' "$1" | base64 | tr -d '\n')
    # The script runs from a file with no stdin, so that no command in it can
    # read the rest of the script.
    # shellcheck disable=SC2016 # expands on the host
    printf '{"command":["bash -c '\''f=$(mktemp); echo %s | base64 -d >$f; sudo bash $f </dev/null; rc=$?; rm -f $f; echo DEERFLOW_RC=$rc'\''"]}' "$encoded"
}

run_on_host() { # instance-id script
    local output
    output=$(mktemp)
    aws ssm start-session --target "$1" --document-name AWS-StartNonInteractiveCommand \
        --parameters "$(remote_command "$2")" | tee "$output"
    if ! tr -d '\r' <"$output" | grep -qx 'DEERFLOW_RC=0'; then
        rm -f "$output"
        die "the command failed on $1"
    fi
    rm -f "$output"
}

stack_output() { # stack key
    aws cloudformation describe-stacks --stack-name "$1" \
        --query "Stacks[0].Outputs[?OutputKey=='$2'].OutputValue" --output text
}

stack_exists() { # stack
    aws cloudformation describe-stacks --stack-name "$1" >/dev/null 2>&1
}

create_or_update_stack() { # stack
    local vpc subnet ami
    vpc=${VPC_ID:-$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text)}
    subnet=${SUBNET_ID:-$(aws ec2 describe-subnets --filters "Name=vpc-id,Values=$vpc" Name=default-for-az,Values=true \
        --query 'sort_by(Subnets,&AvailabilityZone)[0].SubnetId' --output text)}
    if stack_exists "$1"; then
        # Keep the image the instance was built from, or the update replaces it.
        ami=$(aws cloudformation describe-stacks --stack-name "$1" \
            --query "Stacks[0].Parameters[?ParameterKey=='AmiId'].ParameterValue" --output text)
    else
        ami=$(aws ssm get-parameter --query Parameter.Value --output text \
            --name /aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id)
    fi
    local args=(--stack-name "$1" --template-body "file://$AWS_DIR/template.yaml" --tags 'Key=app,Value=deerflow'
        --parameters "ParameterKey=VpcId,ParameterValue=$vpc" "ParameterKey=SubnetId,ParameterValue=$subnet"
        "ParameterKey=AmiId,ParameterValue=$ami" "ParameterKey=InstanceType,ParameterValue=${INSTANCE_TYPE:-c7g.2xlarge}")
    if ! stack_exists "$1"; then
        aws cloudformation create-stack "${args[@]}" >/dev/null
        aws cloudformation wait stack-create-complete --stack-name "$1"
        return
    fi
    local error
    if error=$(aws cloudformation update-stack "${args[@]}" 2>&1 >/dev/null); then
        aws cloudformation wait stack-update-complete --stack-name "$1"
    else
        case $error in
        *"No updates are to be performed"*) ;;
        *) die "$error" ;;
        esac
    fi
}

# The data volume of a stack, found by tag. Prints nothing if there is none.
data_volume() { # stack
    aws ec2 describe-volumes --filters "Name=tag:deerflow-data,Values=$1" \
        --query 'Volumes[].VolumeId' --output text
}

create_data_volume() { # stack instance-id [snapshot-id]
    local zone volume source
    zone=$(aws ec2 describe-instances --instance-ids "$2" \
        --query 'Reservations[0].Instances[0].Placement.AvailabilityZone' --output text) || return 1
    if [ -n "${3:-}" ]; then source=(--snapshot-id "$3"); else source=(--size "$DATA_SIZE_GB" --encrypted); fi
    volume=$(aws ec2 create-volume --availability-zone "$zone" --volume-type gp3 "${source[@]}" \
        --tag-specifications "ResourceType=volume,Tags=[{Key=app,Value=deerflow},{Key=deerflow-data,Value=$1}]" \
        --query VolumeId --output text) || return 1
    aws ec2 wait volume-available --volume-ids "$volume" || return 1
    echo "$volume"
}

# Attach the stack's data volume, creating it if needed. Prints its id.
ensure_data_volume() { # stack instance-id [snapshot-id]
    local volume attached
    volume=$(data_volume "$1") || return 1
    case $volume in
    *[[:space:]]*) die "more than one data volume is tagged for $1: $volume" ;;
    "") volume=$(create_data_volume "$@") || return 1 ;;
    esac
    attached=$(aws ec2 describe-volumes --volume-ids "$volume" \
        --query 'Volumes[0].Attachments[0].InstanceId' --output text) || return 1
    if [ "$attached" = "None" ]; then
        aws ec2 attach-volume --volume-id "$volume" --instance-id "$2" --device /dev/sdf >/dev/null || return 1
        aws ec2 wait volume-in-use --volume-ids "$volume" || return 1
    elif [ "$attached" != "$2" ]; then
        die "volume $volume is attached to $attached, not $2"
    fi
    echo "$volume"
}

wait_for_ssm() { # instance-id
    local state
    for _ in $(seq 60); do
        state=$(aws ssm describe-instance-information --filters "Key=InstanceIds,Values=$1" \
            --query 'InstanceInformationList[0].PingStatus' --output text)
        [ "$state" = "Online" ] && return
        sleep 5
    done
    die "instance $1 did not register with SSM"
}

# Check out the pinned commit on the host and run its setup script.
setup_host() { # instance-id volume-id
    : "${REPO_URL:?set REPO_URL, the git address the host clones}"
    : "${REF:?set REF, the full commit id to deploy}"
    [[ $REF =~ ^[0-9a-f]{40}$ ]] || die "REF must be a full commit id"
    run_on_host "$1" "set -euo pipefail
cloud-init status --wait >/dev/null || true
command -v git >/dev/null || { apt-get update -qq && apt-get install -y -qq git; }
[ -d /opt/deer-flow/.git ] || git clone -q $(printf '%q' "$REPO_URL") /opt/deer-flow
git -C /opt/deer-flow fetch -q origin
git -C /opt/deer-flow checkout -q --detach $REF
bash /opt/deer-flow/deploy/aws/host/setup.sh $2"
}

snapshot_data_volume() { # volume-id description
    local snapshot
    snapshot=$(aws ec2 create-snapshot --volume-id "$1" --description "$2" \
        --tag-specifications 'ResourceType=snapshot,Tags=[{Key=app,Value=deerflow}]' --query SnapshotId --output text) || return 1
    # A large first snapshot can outlast one waiter.
    for _ in 1 2 3 4 5 6; do
        aws ec2 wait snapshot-completed --snapshot-ids "$snapshot" && break
    done
    [ "$(aws ec2 describe-snapshots --snapshot-ids "$snapshot" --query 'Snapshots[0].State' --output text)" = "completed" ] ||
        die "snapshot $snapshot did not complete"
    echo "$snapshot"
}
