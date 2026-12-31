# shellcheck shell=bash
# Shared by the operator scripts. Source it; do not run it.
#
# Every lookup here tells "absent" from "failed": a failed AWS call stops the
# script, so that no script acts on a resource it has not seen.
# shellcheck source=deploy/aws/common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
STACK=${STACK:-deerflow}
DATA_SIZE_GB=${DATA_SIZE_GB:-100}

require_session_plugin() {
    command -v session-manager-plugin >/dev/null ||
        die "install session-manager-plugin, the Session Manager plugin of the AWS CLI, first"
}

# The settings a host setup needs. Scripts call this before they change anything.
require_ref() {
    : "${REPO_URL:?set REPO_URL, the git address the host clones}"
    [[ ${REF:-} =~ ^[0-9a-f]{40}$ ]] || die "set REF to the full commit id to deploy"
    python3 "$AWS_DIR/email_domain.py" "${ALLOWED_EMAIL_DOMAIN:-}" || exit 1
    # Optional. It becomes part of the host command, so only owner/name passes.
    [[ ${KNOWLEDGE_REPO:-} =~ ^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?$ ]] || die "set KNOWLEDGE_REPO as owner/name, or leave it empty"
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
    local output fifo
    output=$(mktemp)
    # session-manager-plugin ends the session when stdin reaches EOF, and the
    # remote command runs on without us. A FIFO open for reading and writing
    # never reaches EOF and needs no process to hold it.
    fifo=$(mktemp -u)
    mkfifo -m 600 "$fifo"
    exec 9<>"$fifo"
    rm -f "$fifo"
    aws ssm start-session --target "$1" --document-name AWS-StartNonInteractiveCommand \
        --parameters "$(remote_command "$2")" <&9 | tee "$output"
    exec 9>&-
    if ! tr -d '\r' <"$output" | grep -qx 'DEERFLOW_RC=0'; then
        rm -f "$output"
        die "the command failed on $1"
    fi
    rm -f "$output"
}

# Prints `absent` or the stack status. Stops if the lookup fails or if the stack
# is not ours, so nothing updates or deletes a stack this has not passed.
stack_state() { # stack
    local out state owner
    if ! out=$(aws cloudformation describe-stacks --stack-name "$1" \
        --query "Stacks[0].[StackStatus, Tags[?Key=='app']|[0].Value]" --output text 2>&1); then
        [[ $out == *"does not exist"* ]] || die "cannot look up stack $1: $out"
        echo absent
        return
    fi
    read -r state owner <<<"$out"
    [ "$owner" = deerflow ] || die "stack $1 is not tagged app=deerflow; not touching it"
    echo "$state"
}

stack_output() { # stack key
    local state
    state=$(stack_state "$1") || return 1
    [ "$state" != absent ] || die "there is no stack $1"
    aws cloudformation describe-stacks --stack-name "$1" \
        --query "Stacks[0].Outputs[?OutputKey=='$2'].OutputValue" --output text
}

# The one instance change that is accepted besides an in-place one. CloudFormation
# marks a new InstanceType `Conditional`: a stop and start, not a new instance,
# for an EBS-backed instance and a type of the same architecture (resize checks
# both). Every recreating detail must be InstanceType, so that a new image, or
# anything CloudFormation cannot tell yet, is refused.
REPLACEMENTS="Changes[?ResourceChange.ResourceType=='AWS::EC2::Instance' && ResourceChange.Replacement!='False'
 && !(ResourceChange.Replacement=='Conditional'
  && ResourceChange.Details[?Target.Name=='InstanceType']
  && !(ResourceChange.Details[?Target.RequiresRecreation!='Never' && Target.Name!='InstanceType']))
].ResourceChange.LogicalResourceId"

# The change set guard reads a plan, and CloudFormation can still decide at
# execution that a Conditional change replaces. This policy refuses that.
STACK_POLICY='{"Statement":[
{"Effect":"Allow","Action":"Update:*","Principal":"*","Resource":"*"},
{"Effect":"Deny","Action":["Update:Replace","Update:Delete"],"Principal":"*","Resource":"LogicalResourceId/Instance"}]}'

# Make a change set for an existing stack, without executing it. Sets PLAN to
# `none` or its name. Refuses to replace the instance.
plan_change() { # stack create-change-set-arguments...
    local status reason replaced
    PLAN="deerflow-$(date +%s)-$$"
    local change=(--stack-name "$1" --change-set-name "$PLAN")
    aws cloudformation set-stack-policy --stack-name "$1" --stack-policy-body "$STACK_POLICY" ||
        die "cannot set the stack policy that keeps the instance; not updating $1"
    shift
    aws cloudformation create-change-set "${change[@]}" "$@" >/dev/null
    # The waiter also fails when there is nothing to change.
    aws cloudformation wait change-set-create-complete "${change[@]}" 2>/dev/null || true
    status=$(aws cloudformation describe-change-set "${change[@]}" --query '[Status, StatusReason]' --output text)
    read -r status reason <<<"$status"
    if [ "$status" != CREATE_COMPLETE ]; then
        aws cloudformation delete-change-set "${change[@]}"
        case $reason in
        *"didn't contain changes"* | *"No updates are to be performed"*) PLAN=none ;;
        *) die "cannot plan the change: $status $reason" ;;
        esac
        return
    fi
    replaced=$(aws cloudformation describe-change-set "${change[@]}" --output text --query "$REPLACEMENTS")
    if [ -n "$replaced" ] && [ "$replaced" != None ]; then
        aws cloudformation delete-change-set "${change[@]}"
        die "this change would replace the instance ($replaced); not doing it"
    fi
}

# Decide how to bring the stack up to date, without changing it yet. Sets PLAN to
# `create`, `none` or a change set name. An existing instance keeps its image and
# its type; only `deploy.sh resize` changes the type.
plan_stack() { # stack
    local state vpc subnet image type
    require_session_plugin
    state=$(stack_state "$1")
    vpc=${VPC_ID:-$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text)}
    subnet=${SUBNET_ID:-$(aws ec2 describe-subnets --filters "Name=vpc-id,Values=$vpc" Name=default-for-az,Values=true \
        --query 'sort_by(Subnets,&AvailabilityZone)[0].SubnetId' --output text)}
    if [ "$state" = absent ]; then
        image="ParameterValue=$(aws ssm get-parameter --query Parameter.Value --output text \
            --name /aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id)"
        type="ParameterValue=${INSTANCE_TYPE:-c7g.2xlarge}"
    else
        image="UsePreviousValue=true"
        type="UsePreviousValue=true"
    fi
    STACK_ARGS=(--stack-name "$1" --template-body "file://$AWS_DIR/template.yaml" --tags 'Key=app,Value=deerflow'
        --parameters "ParameterKey=VpcId,ParameterValue=$vpc" "ParameterKey=SubnetId,ParameterValue=$subnet"
        "ParameterKey=AmiId,$image" "ParameterKey=InstanceType,$type")
    if [ "$state" = absent ]; then
        PLAN=create
        return
    fi
    plan_change "$1" "${STACK_ARGS[@]:2}"
}

apply_stack() { # stack, after plan_stack
    case $PLAN in
    none) ;;
    create)
        aws cloudformation create-stack "${STACK_ARGS[@]}" >/dev/null
        echo "stack $1" >>"${RUN_RECORD:-/dev/null}"
        aws cloudformation wait stack-create-complete --stack-name "$1"
        ;;
    *)
        aws cloudformation execute-change-set --stack-name "$1" --change-set-name "$PLAN"
        aws cloudformation wait stack-update-complete --stack-name "$1"
        ;;
    esac
}

delete_stack() { # stack
    local instance
    instance=$(stack_output "$1" InstanceId)
    if [[ $instance == i-* ]]; then
        aws ec2 modify-instance-attribute --instance-id "$instance" --no-disable-api-termination
    fi
    aws cloudformation delete-stack --stack-name "$1"
    aws cloudformation wait stack-delete-complete --stack-name "$1"
}

# The data volume of a stack, found by its tags. Prints nothing if there is none.
data_volume() { # stack
    local found
    found=$(aws ec2 describe-volumes --filters "Name=tag:deerflow-data,Values=$1" Name=tag:app,Values=deerflow \
        --query 'Volumes[].VolumeId' --output text) || return 1
    case $found in
    *[[:space:]]*) die "more than one data volume is tagged for $1: $found" ;;
    None) found="" ;;
    esac
    echo "$found"
}

volume_tag() { # volume-id key
    aws ec2 describe-volumes --volume-ids "$1" --query "Volumes[0].Tags[?Key=='$2']|[0].Value" --output text
}

# A volume made from nothing is tagged deerflow-blank=1, which lets the host
# format it. A volume made from a snapshot records that snapshot.
create_data_volume() { # stack instance-id [snapshot-id]
    local zone volume source mark
    zone=$(aws ec2 describe-instances --instance-ids "$2" \
        --query 'Reservations[0].Instances[0].Placement.AvailabilityZone' --output text) || return 1
    if [ -n "${3:-}" ]; then
        source=(--snapshot-id "$3")
        mark="Key=deerflow-source,Value=$3"
    else
        source=(--size "$DATA_SIZE_GB" --encrypted)
        mark="Key=deerflow-blank,Value=1"
    fi
    volume=$(aws ec2 create-volume --availability-zone "$zone" --volume-type gp3 "${source[@]}" \
        --tag-specifications "ResourceType=volume,Tags=[{Key=app,Value=deerflow},{Key=deerflow-data,Value=$1},{$mark}]" \
        --query VolumeId --output text) || return 1
    echo "volume $volume" >>"${RUN_RECORD:-/dev/null}"
    aws ec2 wait volume-available --volume-ids "$volume" || return 1
    echo "$volume"
}

# Attach the stack's data volume, creating it if needed. Prints its id.
ensure_data_volume() { # stack instance-id [snapshot-id]
    local volume attached
    volume=$(data_volume "$1") || return 1
    if [ -z "$volume" ]; then volume=$(create_data_volume "$@") || return 1; fi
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

# The only way a volume is deleted. It needs a completed snapshot of that exact
# volume, unless this run created it (RUN_RECORD).
delete_volume() { # volume-id [snapshot-id]
    if ! grep -qx "volume $1" "${RUN_RECORD:-/dev/null}"; then
        local proof
        [ -n "${2:-}" ] || die "not deleting $1 without a snapshot of it"
        proof=$(aws ec2 describe-snapshots --snapshot-ids "$2" --query 'Snapshots[0].[VolumeId,State]' --output text) || return 1
        [ "$proof" = "$1"$'\t'completed ] || die "snapshot $2 is not a completed snapshot of $1; keeping the volume"
    fi
    aws ec2 wait volume-available --volume-ids "$1"
    aws ec2 delete-volume --volume-id "$1"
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
    local blank initialize=""
    require_ref
    blank=$(volume_tag "$2" deerflow-blank)
    [ "$blank" != 1 ] || initialize=initialize
    run_on_host "$1" "set -euo pipefail
cloud-init status --wait >/dev/null || true
command -v git >/dev/null || { apt-get update -qq && apt-get install -y -qq git; }
[ -d /opt/deer-flow/.git ] || git clone -q $(printf '%q' "$REPO_URL") /opt/deer-flow
git -C /opt/deer-flow fetch -q origin
git -C /opt/deer-flow checkout -q --detach $REF
ALLOWED_EMAIL_DOMAIN=$ALLOWED_EMAIL_DOMAIN KNOWLEDGE_REPO=${KNOWLEDGE_REPO:-} bash /opt/deer-flow/deploy/aws/host/setup.sh $2 $initialize"
    # The volume now holds a filesystem, so it is never formatted again.
    [ -z "$initialize" ] || aws ec2 create-tags --resources "$2" --tags Key=deerflow-blank,Value=0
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
